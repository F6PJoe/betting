"""
nba_audit.py — Pipeline Health for the NBA props model.

Every failure in these pipelines is SILENT: a run that finds nothing to do and a
run that silently did nothing look identical from a green workflow. So anything
that can quietly contribute nothing gets a check with a threshold here, and the
tab says NEEDS ATTENTION when one trips. Verify with this tab, never with
workflow colours.

    python nba_audit.py
"""

import sys
from datetime import datetime, timedelta

import nba_archive as ar
import nba_common as c
import nba_schedule as s
import nba_tracking as t

HEALTH_TAB = "Pipeline Health"
HEALTH_HEADER = ["Check", "Status", "Value", "Threshold", "Detail"]
MONTHLY_PLAN = 20000
PROJECTED_ALARM = 17000


def _rows(gc, tab, header):
    h, r = c.read_rows(c.open_tab(gc, tab, header))
    return {k: i for i, k in enumerate(h)}, r


def _run_age_h(r, rix, local) -> float | None:
    """Hours since a Runs row (its Time (ET)), or None if unreadable."""
    try:
        then = datetime.strptime(str(r[rix["Time (ET)"]]), "%Y-%m-%d %I:%M %p").replace(tzinfo=c.ET)
    except ValueError:
        return None
    return (local - then).total_seconds() / 3600


def run_audit(gc, api_key: str) -> list[list]:
    out = []
    now = c.now_utc()
    local = now.astimezone(c.ET)

    def add(check, ok, value, threshold, detail="", warn_only=False):
        status = "OK" if ok else ("WARN" if warn_only else "FAIL")
        out.append([check, status, value, threshold, detail])

    bix, bh = _rows(gc, t.BET_HISTORY_TAB, t.BET_HISTORY_HEADER)
    rix, runs = _rows(gc, t.RUNS_TAB, t.RUNS_HEADER)

    # 1. Credits — shared plan, read via the FREE events call.
    try:
        games, hdr = s.slate(api_key)
        used, remaining = c.num(hdr.get("x-requests-used"), 0), c.num(hdr.get("x-requests-remaining"), 0)
        first = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        nxt = (first + timedelta(days=32)).replace(day=1)
        frac = max((local - first) / (nxt - first), 1 / 31)
        projected = used / frac
        nba_mtd = sum(c.num(r[rix["Credits This Call"]], 0) or 0 for r in runs
                      if str(r[rix["Time (ET)"]])[:7] == local.strftime("%Y-%m"))
        add("Credits: projected month-end (both sports)", projected < PROJECTED_ALARM,
            round(projected), f"< {PROJECTED_ALARM:,}",
            f"used {used:.0f}, remaining {remaining:.0f}, NBA month-to-date {nba_mtd:.0f}",
            warn_only=remaining >= 2000)
    except Exception as e:                               # noqa: BLE001
        games = []
        add("Credits: projected month-end (both sports)", False, "error", "", f"{type(e).__name__}: {e}")

    # 2. Joe's sheet: fresh, known team codes.
    try:
        joe = c.read_joe(gc)
        upd = datetime.strptime(joe["updated"], "%Y-%m-%d %I:%M %p").replace(tzinfo=c.ET)
        age = (now - upd).total_seconds() / 60
        today_tips = [g["tip_utc"] for g in games if g["tip_utc"].astimezone(c.ET).date() == local.date()]
        if today_tips and min(today_tips) - timedelta(hours=4) <= now <= max(today_tips):
            limit, why = 35, "every 15 min from 4h before the first tip"
        elif today_tips and local.hour >= 10 and now <= max(today_tips):
            limit, why = 90, "hourly from ~9:10 AM on game days"
        else:
            limit, why = 10 ** 9, "not expected to run now"
        add("Joe's sheet refreshed on schedule", age <= limit, f"{age:.0f} min old",
            "n/a" if limit > 10 ** 8 else f"<= {limit} min", f"last update {joe['updated']} ({why})",
            warn_only=True)
        add("Joe's team codes all recognised", not joe["unknown_teams"],
            len(joe["unknown_teams"]), "0", ", ".join(sorted(joe["unknown_teams"])))
    except Exception as e:                               # noqa: BLE001
        add("Joe's sheet readable", False, "error", "", f"{type(e).__name__}: {e}")

    # 3. Model-only tab still independent of the props (median |model - market|).
    pix, proj = {}, []
    try:
        pws = c.open_tab(gc, t.PROJECTION_LOG_TAB, t.PROJECTION_LOG_HEADER)
        n = pws.row_count
        proj = pws.get(f"A{max(2, n - 6000)}:{t.PROJECTION_LOG_LAST_COL}{n}",
                       value_render_option="UNFORMATTED_VALUE")
        pix = {k: i for i, k in enumerate(t.PROJECTION_LOG_HEADER)}
        proj = [list(r) + [""] * (len(pix) - len(r)) for r in proj]
        cutoff = (local - timedelta(days=3)).strftime("%Y-%m-%d")
        pts = [abs(c.num(r[pix["Model Mean"]]) - c.num(r[pix["Market Mean"]])) for r in proj
               if r[pix["Pass"]] == "entry" and str(r[pix["Date"]]) >= cutoff
               and r[pix["Bet Type"]] == "Points" and c.num(r[pix["Model Mean"]]) is not None
               and c.num(r[pix["Market Mean"]]) is not None]
        if pts:
            med = sorted(pts)[len(pts) // 2]
            add("Joe's model-only tab is independent of the props", med >= 0.3, round(med, 2),
                ">= 0.30 pts (median gap to market)",
                f"{len(pts)} points markets, last 3 days. Near zero = props blended back in.")
        else:
            add("Joe's model-only tab is independent of the props", True, "no data", "", "no entry passes yet",
                warn_only=True)
    except Exception as e:                               # noqa: BLE001
        add("Projection Log readable", False, "error", "", f"{type(e).__name__}: {e}")

    # 4. Coverage: every game that tipped in the last 36h had an entry and a
    # close pass. The list of games comes from the OFFICIAL SCHEDULE, not from
    # our own logs: a game the pipeline never touched is absent from every log
    # we write, so checking only logged games could never catch it (found
    # 2 Dec — three games on 1 Dec were never priced and nothing flagged them).
    done = set()
    for r in runs:
        pname = str(r[rix["Pass"]])
        if pname not in t.PASS_NAMES or " @ " not in str(r[rix["Game"]]):
            continue
        away_name, home_name = str(r[rix["Game"]]).split(" @ ", 1)
        done.add((pname, c.team_code(home_name), c.team_code(away_name), str(r[rix["Tip (ET)"]])[:10]))
    tipped, slot_expected = {}, []
    try:
        trial_start = datetime(2026, 12, 1, 18, 30, tzinfo=c.ET)        # first live pass
        for gm in s.games_for([local.date() - timedelta(days=1), local.date()]):
            tip = gm["tip_utc"]
            if max(now - timedelta(hours=36), trial_start) <= tip <= now:
                d = c.fmt_et(tip)[:10]
                tipped[(gm["home"], gm["away"], d)] = f"{gm['away']} @ {gm['home']} ({c.fmt_et(tip)})"
                for name in t.pass_windows(tip):         # clock-time updates, 5 Dec on
                    if name.startswith("update "):
                        slot_expected.append((name, (gm["home"], gm["away"], d)))
    except Exception as e:                               # noqa: BLE001
        add("Official schedule readable", False, "error", "", f"{type(e).__name__}: {e}")
    no_entry = [g for k, g in tipped.items() if ("entry", *k) not in done]
    no_close = [g for k, g in tipped.items() if ("close", *k) not in done]
    add("Every tipped game had an entry pass (36h)", not no_entry, len(no_entry), "0",
        "; ".join(no_entry[:6]))
    add("Every tipped game had a close pass (36h)", not no_close, len(no_close), "0",
        "; ".join(no_close[:6]))
    # The two record-only passes (added 2 Dec) feed the timing study. Missing one
    # loses a data point, not a bet, so it warns rather than fails. Only games
    # that tipped after the passes went live are expected to have them.
    looks_live = datetime(2026, 12, 3, 9, 0, tzinfo=c.ET)
    for look in ("look-4h", "look-30"):
        gaps = [g for k, g in tipped.items() if (look, *k) not in done
                and datetime.strptime(g.rsplit("(", 1)[1].rstrip(")"), "%Y-%m-%d %I:%M %p")
                .replace(tzinfo=c.ET) >= looks_live]
        add(f"Every tipped game had its {look} price check (36h)", not gaps, len(gaps), "0",
            "; ".join(gaps[:6]), warn_only=True)
    # Public-style running (4 Dec): the clock-time updates that post bets and
    # keep the sheet fresh. A missed one means a stale sheet, not a lost bet
    # (the next pass posts it), so it warns. Credit pacing skips show here too.
    gaps = [f"{name[7:]} {tipped[k]}" for name, k in slot_expected if (name, *k) not in done]
    add("Every game had its clock-time updates (36h)", not gaps, len(gaps), "0",
        "; ".join(gaps[:6]), warn_only=True)
    day_ago = local - timedelta(hours=24)

    def _recent(r):
        try:
            return datetime.strptime(str(r[rix["Time (ET)"]]), "%Y-%m-%d %I:%M %p").replace(
                tzinfo=c.ET) >= day_ago
        except ValueError:
            return False
    # A pass held for a stale Joe sheet retries until his sheet is fresh; an
    # early weekend game's 4-hour pass (before his ~9:10 AM start) is expected.
    stale = [r for r in runs if _recent(r) and (str(r[rix["Pass"]]) == "held"
                                                 or "Joe's sheet stale" in str(r[rix["Note"]]))]
    add("Passes held for a stale Joe sheet (24h)", not stale, len(stale), "0",
        "his sheet was over 2 hours old (the pass retried until it was fresh) — "
        + "; ".join(f"{str(r[rix['Note']]).split(' held')[0]} {r[rix['Game']]}" for r in stale[:4])
        if stale else "", warn_only=True)
    paced = [r for r in runs if _recent(r) and str(r[rix["Pass"]]) == "skipped"
             and "pacing" in str(r[rix["Note"]])]
    add("Updates skipped to save credits (24h)", not paced, len(paced), "0",
        str(paced[0][rix["Note"]]) if paced else "credit pacing never had to drop a refresh",
        warn_only=True)

    # Google Sheets caps a spreadsheet at 10 million cells. The logs grow every
    # pass (4 props passes a game since 2 Dec), so warn well before the wall.
    try:
        meta = c.spreadsheet(gc, c.NBA_SHEET_ID).fetch_sheet_metadata()
        cells = sum(sh["properties"]["gridProperties"]["rowCount"] * sh["properties"]["gridProperties"]["columnCount"]
                    for sh in meta.get("sheets", []))
        add("Sheet size (Google's limit is 10,000,000 cells)", cells < 7_000_000, f"{cells:,}",
            "< 7,000,000", "the morning archive keeps this low; if it climbs, see 'Log archive' below",
            warn_only=cells < 9_000_000)
    except Exception as e:                               # noqa: BLE001
        add("Sheet size readable", False, "error", "", f"{type(e).__name__}: {e}", warn_only=True)

    # Log archive (nba_archive): rows of games more than RETAIN_DAYS days old
    # leave the main sheet every morning, 3-7 AM ET. Warn-only: the sheet-size
    # check above is the hard alarm.
    try:
        st_ = ar.status(gc, local.date())
        keeps = f"keeps {ar.RETAIN_DAYS} days"
        failed = [r for r in runs if str(r[rix["Pass"]]) == ar.RUNS_PASS
                  and str(r[rix["Note"]]).startswith("archive FAILED")
                  and (_run_age_h(r, rix, local) if _run_age_h(r, rix, local) is not None else 99) <= 36]
        if failed:
            add("Log archive (old rows leave the main sheet)", False, "failed", keeps,
                str(failed[0][rix["Note"]])[:300], warn_only=True)
        elif not st_["configured"]:
            add("Log archive (old rows leave the main sheet)", st_["days_waiting"] == 0, "not set up yet", keeps,
                f"{st_['days_waiting']} day(s) of old rows waiting — the owner shares an archive sheet first"
                if st_["days_waiting"] else
                f"nothing is old enough to move until {st_['first_move']}; needs an archive sheet by then",
                warn_only=True)
        else:
            full = st_["archive_cells"] >= ar.ARCHIVE_FULL_AT
            add("Log archive (old rows leave the main sheet)", st_["days_waiting"] <= 2 and not full,
                f"oldest game {st_['oldest'] or '-'}", keeps,
                (f"archive sheet {st_['archive_cells']:,} cells — nearly full, make a second one" if full else
                 f"{st_['days_waiting']} days behind — the 3-7 AM archive has not been running"
                 if st_["days_waiting"] > 2 else
                 f"archive sheet {st_['archive_cells']:,} cells; next rows move on {st_['first_move']} (3-7 AM)"),
                warn_only=True)
    except Exception as e:                               # noqa: BLE001
        add("Log archive readable", False, "error", "", f"{type(e).__name__}: {e}", warn_only=True)

    # 5. Name matching to Joe's sheet (today's passes).
    today = local.strftime("%Y-%m-%d")
    pm = sum(c.num(r[rix["Player Markets"]], 0) or 0 for r in runs if str(r[rix["Time (ET)"]])[:10] == today)
    mt = sum(c.num(r[rix["Matched To Joe"]], 0) or 0 for r in runs if str(r[rix["Time (ET)"]])[:10] == today)
    if pm:
        add("Player markets matched to Joe's sheet (today)", mt / pm >= 0.85, f"{mt / pm:.0%}", ">= 85%",
            f"{mt:.0f} of {pm:.0f}; the rest are mostly players ruled out (not in his sheet)")

    # 6. Bet History integrity.
    keys = [str(r[bix["Bet Key"]]) for r in bh if str(r[bix["Bet Key"]]).strip()]
    dups = len(keys) - len(set(keys))
    add("Bet History: no duplicate bet keys", dups == 0, dups, "0")
    prev_hw = 0
    try:
        hh, hr = c.read_rows(c.open_tab(gc, HEALTH_TAB, HEALTH_HEADER))
        for r in hr:
            if str(r[0]).startswith("Bet History never shrinks"):
                prev_hw = int(c.num(str(r[3]).split()[-1], 0) or 0)
    except Exception:                                    # noqa: BLE001
        pass
    add("Bet History never shrinks", len(keys) >= prev_hw, len(keys), f">= {max(prev_hw, len(keys))}",
        "high-water mark carried in this tab")
    late_close = [r for r in bh if not str(r[bix["Closing Captured"]]).strip()
                  and (c.parse_utc(r[bix["Tip UTC"]]) or now) <= now - timedelta(hours=1)]
    add("Closing line captured (tipped > 1h ago)", not late_close, len(late_close), "0",
        "no snapshot before tip -> no CLV for these", warn_only=True)
    # Public-style running: a posted bet's status is refreshed on every pass,
    # so its last check should be the close (~7 min before tip). Older than
    # 30 minutes before tip = the refresh is not reaching it.
    if "Last Check (ET)" in bix:
        unchecked = []
        for r in bh:
            tip = c.parse_utc(r[bix["Tip UTC"]])
            if tip is None or not t.public_mode(tip) or not now - timedelta(hours=36) <= tip <= now:
                continue
            try:
                last = datetime.strptime(str(r[bix["Last Check (ET)"]]), "%Y-%m-%d %I:%M %p").replace(tzinfo=c.ET)
            except ValueError:
                last = None
            if last is None or last < tip - timedelta(minutes=30):
                unchecked.append(f"{r[bix['Bet On']]} ({r[bix['Last Check (ET)']] or 'never'})")
        add("Posted bets re-checked at the close (36h)", not unchecked, len(unchecked), "0",
            "; ".join(unchecked[:4]), warn_only=True)
    ungraded = [r for r in bh if not str(r[bix["Graded"]]).strip()
                and (c.parse_utc(r[bix["Tip UTC"]]) or now) <= now - timedelta(hours=30)]
    add("Graded within 30h of tip", not ungraded, len(ungraded), "0")
    # Owner (2 Dec): graded "well after the last game ends but well before 7 AM",
    # ready first thing in the morning. From 4 AM Eastern, nothing from the
    # previous day may still be ungraded.
    yday = (local - timedelta(days=1)).strftime("%Y-%m-%d")
    late = [r for r in bh if not str(r[bix["Graded"]]).strip()
            and c.fmt_et(c.parse_utc(r[bix["Tip UTC"]]))[:10] == yday]
    if local.hour >= 4 and local.hour < 12:
        add("Last night fully graded (by 4 AM)", not late, len(late), "0 ungraded",
            f"bets on {yday}'s games still ungraded" if late else f"all of {yday} graded")
    # Heartbeat: the loop refreshes Bet History's "Last Run (ET)" every 30 min.
    if "Last Run (ET)" in bix and bh:
        try:
            last = datetime.strptime(str(bh[0][bix["Last Run (ET)"]]), "%Y-%m-%d %I:%M %p").replace(tzinfo=c.ET)
            age = (now - last).total_seconds() / 60
            add("Pipeline alive (Bet History 'Last Run')", age <= 45, f"{age:.0f} min ago", "<= 45 min",
                f"last run {bh[0][bix['Last Run (ET)']]} ET")
        except ValueError:
            add("Pipeline alive (Bet History 'Last Run')", False, "never", "<= 45 min",
                "no run since the column was added", warn_only=True)

    # 7. One-sided board: Over share of bets in the last 7 days.
    wk = (local - timedelta(days=7)).strftime("%Y-%m-%d")
    last7 = [r for r in bh if str(r[bix["Entry Date"]]) >= wk and r[bix["Model"]] == c.MODEL_COHORT]
    if len(last7) >= 20:
        overs = sum(1 for r in last7 if str(r[bix["Side"]]).endswith(" Over")) / len(last7)
        add("Board not one-sided (Over share, 7 days)", 0.25 <= overs <= 0.75, f"{overs:.0%}",
            "25%-75%", f"{len(last7)} bets", warn_only=True)

    # 8. Totals tracker: checks happening, closes fresh, games graded.
    # by TIME, not position: the Runs tab is newest-first now (owner, 2 Dec)
    last_t = t.latest_run(runs, rix, "totals")
    tchecks = [last_t] if last_t else []
    try:
        import nba_totals as tt
        if tt.in_window(local) and games:          # no games today/tomorrow = idle by design
            last = None
            if tchecks:
                try:
                    last = datetime.strptime(str(tchecks[-1][rix["Time (ET)"]]),
                                             "%Y-%m-%d %I:%M %p").replace(tzinfo=c.ET)
                except ValueError:
                    last = None
            age = (now - last).total_seconds() / 60 if last else None
            add("Totals checks running (every 15 min, 9 AM-1 AM)", age is not None and age <= 35,
                "never" if age is None else f"{age:.0f} min ago", "<= 35 min",
                "GitHub may not have delivered a firing", warn_only=True)
        if tchecks:
            note = str(tchecks[-1][rix["Note"]])
            add("Totals model data current", "model through" in note and "None" not in note,
                note.split("model through")[-1].strip() if "model through" in note else "unknown",
                "games through yesterday", "box scores refresh ~7:20 AM ET", warn_only=True)
        th, trows = c.read_rows(c.open_tab(gc, tt.TRACKER_TAB, tt.TRACKER_HEADER))
        ti = {k: i for i, k in enumerate(th)}
        recent_t = [r for r in trows if now - timedelta(hours=36) <= (c.parse_utc(r[ti["Tip UTC"]]) or now)
                    <= now - timedelta(hours=1)]
        stale = [r[ti["Game"]] for r in recent_t if str(r[ti["Close Fresh"]]) != "TRUE"]
        add("Totals: closing line from the last 20 min before tip (36h)", not stale, len(stale), "0",
            "; ".join(stale[:5]), warn_only=True)
        ungraded_t = [r for r in trows if not str(r[ti["Graded"]]).strip()
                      and (c.parse_utc(r[ti["Tip UTC"]]) or now) <= now - timedelta(hours=30)]
        add("Totals graded within 30h of tip", not ungraded_t, len(ungraded_t), "0")
    except Exception as e:                               # noqa: BLE001
        add("Totals tracker readable", False, "error", "", f"{type(e).__name__}: {e}", warn_only=True)

    # 9. Level factors from the latest pass.
    last_e = t.latest_run(runs, rix, "entry")
    lf = [last_e] if last_e else []
    if lf:
        txt = str(lf[-1][rix["Level Factors"]])
        vals = [c.num(p.split("=")[1].split("(")[0]) for p in txt.split() if "=" in p]
        bad = [v for v in vals if v is not None and not 0.85 <= v <= 1.15]
        add("Level factors inside 0.85-1.15", not bad, txt, "0.85-1.15", "latest entry pass",
            warn_only=True)
    return out


def write_health(gc, checks: list[list]) -> str:
    worst = "FAIL" if any(r[1] == "FAIL" for r in checks) else (
        "WARN" if any(r[1] == "WARN" for r in checks) else "OK")
    verdict = {"OK": "ALL CLEAR", "WARN": "OK WITH WARNINGS", "FAIL": "NEEDS ATTENTION"}[worst]
    grid = [HEALTH_HEADER, [f"NBA pipeline: {verdict}", worst,
                            c.fmt_et(c.now_utc()), "", "checked at (ET)"]] + checks
    c.safe_rewrite(c.open_tab(gc, HEALTH_TAB, HEALTH_HEADER), grid)
    return verdict


def main() -> int:
    gc = c.get_client()
    checks = run_audit(gc, c.odds_api_key())
    verdict = write_health(gc, checks)
    for r in checks:
        print(f"  [{r[1]:<4}] {r[0]}: {r[2]} ({r[3]}) {r[4]}")
    print(f"NBA pipeline: {verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
