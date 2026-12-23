"""
nfl_pipeline_audit.py — Health check for the NFL pipeline, written to the SHEET.

WHY THE SHEET AND NOT LOGS: the owner does not and cannot log into GitHub, so
anything meant to alert them has to land somewhere they already look. A failure
that only exists in an Actions log is a failure nobody sees.

Two design rules carried over from the MLB audit:

  * A status that always says NEEDS ATTENTION is one nobody reads. Known-benign
    conditions go in ACCEPTED and are reported as notes, not problems.

  * STALE TIMESTAMPS ARE THE MOST IMPORTANT CHECK. If "last checked" is not
    today, the run did not finish — and a pipeline that silently stops looks
    exactly like a pipeline with nothing to report.
"""

import os
import re
import statistics
from datetime import datetime, timezone, timedelta

import requests
from dotenv import load_dotenv

import nfl_analyze_edges as edges
import nfl_bet_tracking as tracking

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

HEALTH_TAB = "Pipeline Health"
HEALTH_HEADER = ["Checked", "Status", "Check", "Finding", "Detail"]

# Projection Log 'Bet Type' values that carry a player prop line. Anytime TD is
# excluded on purpose: its "line" is a probability, not a yardage number, so it
# does not belong in a projection/line ratio.
PROP_TYPES = {"Pass Yds", "Pass TDs", "Rush Yds", "Rec Yds", "Receptions"}

# Conditions that are expected right now and must NOT turn the status red.
# Each entry is (check_name, reason_it_is_fine). Prune as the season starts.
ACCEPTED = {
    "Games awaiting kickoff": "normal before a slate is played",
    "Bets awaiting final score": "normal before a slate is played",
    "No team totals": "books post team totals close to kickoff, not weeks out",
    "No weather yet": "NWS only forecasts ~7 days out",
    # "WR-CB matchup PDF" is gone entirely as of 2026-11-28 — the owner retired
    # the weekly sheet, so there is no longer anything to check. It is not
    # listed as accepted, because an accepted check still runs and still has to
    # be read past every time.
    "Projection skill (beta)":
        "no market has cleared the bar since 2026-12-02 - this is a model "
        "finding tracked weekly, not a pipeline fault",
    # "Prop tracking gate" was accepted while props were deliberately gated off.
    # They have been tracking since 2026-08-30, so the gate being CLOSED is now
    # a real problem, not an expected state — accepting it would mask exactly
    # the failure the check exists to catch.
}


def _check(results, name, ok, finding, detail=""):
    status = "OK" if ok else ("NOTE" if name in ACCEPTED else "PROBLEM")
    if not ok and name in ACCEPTED:
        detail = f"{detail} [accepted: {ACCEPTED[name]}]".strip()
    results.append([status, name, finding, detail])


def audit(gc) -> list:
    results = []
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    now_utc = datetime.now(timezone.utc)
    sh = gc.open_by_key(edges.NFL_SHEET_ID)

    # ── Line Log, read ONCE and narrowed ─────────────────────────────────────
    # Two checks below need this tab, and it is by far the largest in the sheet
    # (>700,000 rows). It used to be fetched twice and in full. This audit now
    # runs on every hourly grading pass, so read it once and only the columns
    # actually used: A Snapshot, B Game ID, C Game, E Kickoff UTC. Columns F-K
    # (bet type, side, line, price, book, books) are not needed here and are
    # over half the payload.
    log, log_err = [], None
    try:
        ws_log = sh.worksheet(tracking.LINE_LOG_TAB)
        vals = ws_log.get_values("A:E")
        if len(vals) > 1:
            head = vals[0]
            log = [dict(zip(head, r)) for r in vals[1:]]
    except Exception as e:                      # noqa: BLE001
        log_err = str(e)

    # ── Freshness: did today's run actually finish? ───────────────────────────
    if log_err:
        _check(results, "Pipeline freshness", False, "could not read Line Log", log_err)
    else:
        stamps = [tracking._parse_utc(r.get("Snapshot")) for r in log]
        stamps = [s for s in stamps if s]
        last = max(stamps) if stamps else None
        if last is None:
            _check(results, "Pipeline freshness", False, "no snapshot ever recorded")
        else:
            age_h = (now_utc - last).total_seconds() / 3600
            _check(results, "Pipeline freshness", age_h < 26,
                   f"last snapshot {age_h:.1f}h ago",
                   last.strftime("%Y-%m-%d %H:%M UTC"))

    # ── Did a snapshot actually land in the hour before each kickoff? ─────────
    # "Pipeline freshness" above only proves SOMETHING ran recently. It cannot
    # see a game that got no snapshot near its own kickoff, and that is exactly
    # what went wrong for four weeks: the aimed cron grid had structural dead
    # windows (every Wednesday UTC, and Mon 08:30Z -> Tue 04:00Z, i.e. Monday
    # Night Football), so 9 of 60 games played after 1 Nov had their last
    # recorded line 133 minutes to 21 hours before kickoff. 130 bets and 66.3
    # units got a Closing Line written from hours earlier, so CLV was WRONG
    # rather than missing — nothing errored and nothing looked stale.
    #
    # The closing line has to be after the T-90 inactive report to mean
    # anything, so 60 minutes is the bar. Lines-only runs are cheap and the
    # uniform grid puts 4 firings in that band; needing one is not demanding.
    try:
        if log_err:
            raise RuntimeError(f"Line Log unreadable: {log_err}")
        latest = {}
        for r in log:
            gid = r.get("Game ID")
            ko = tracking._parse_utc(r.get("Kickoff UTC"))
            sn = tracking._parse_utc(r.get("Snapshot"))
            if not gid or ko is None or sn is None or sn >= ko:
                continue
            if gid not in latest or sn > latest[gid][1]:
                latest[gid] = (ko, sn, r.get("Game"))

        recent = {g: v for g, v in latest.items()
                  if 0 <= (now_utc - v[0]).total_seconds() <= 10 * 86400}
        missed = {g: v for g, v in recent.items()
                  if (v[0] - v[1]).total_seconds() / 60 > 60}
        if not recent:
            _check(results, "Closing snapshot near kickoff", True,
                   "no games kicked off in the last 10 days")
        else:
            worst = max(missed.values(),
                        key=lambda v: (v[0] - v[1]).total_seconds(),
                        default=None)
            detail = ""
            if worst is not None:
                detail = (f"worst: {worst[2]} last line "
                          f"T-{(worst[0]-worst[1]).total_seconds()/60:.0f}m")
            _check(results, "Closing snapshot near kickoff", not missed,
                   f"{len(recent)-len(missed)}/{len(recent)} games in the last "
                   f"10 days have a line inside the final hour", detail)
    except Exception as e:
        _check(results, "Closing snapshot near kickoff", False,
               "could not measure", str(e))

    # ── Is the morning run actually landing in the morning? ──────────────────
    # The whole point of the dense cron + nfl_daily_gate.py (2026-11-28) is
    # punctuality, and punctuality is not self-evident from a green workflow.
    # Measured before the change, the single '0 12 * * *' cron ran a median of
    # 489 minutes late and the product run was landing 2-6 PM ET — on 23 Nov at
    # 5:58 PM, after the 1 PM games had kicked off. Nothing reported that,
    # because the run succeeded; it just succeeded far too late.
    #
    # The Projection Log already stamps each full analysis with the local date
    # and HH:MM, so the earliest "Run" on the most recent logged day IS the
    # delivery time. Only columns A:B are read — the tab holds 66,000+ rows.
    #
    # Threshold 09:30 local: the run is aimed at 7:00, and the gate's firings
    # are 15 minutes apart, so anything before 9:30 means a firing was picked up
    # reasonably promptly. Later than that and the dense schedule is not buying
    # what it was supposed to.
    try:
        ws_pl = sh.worksheet(tracking.PROJECTION_LOG_TAB)
        pl = ws_pl.get_values("A:B")
        byday = {}
        for r in pl[1:]:
            if len(r) < 2 or not str(r[0]).strip():
                continue
            d, t = str(r[0]).strip(), str(r[1]).strip()
            if len(t) == 5 and t[2] == ":":
                byday.setdefault(d, []).append(t)
        if not byday:
            _check(results, "Morning run punctuality", True, "nothing logged yet")
        else:
            day = max(byday)
            first = min(byday[day])
            _check(results, "Morning run punctuality", first < "09:30",
                   f"{day} first analysis ran {first} local",
                   "" if first < "09:30" else
                   "aimed at 07:00 — GitHub's scheduler is deferring every "
                   "firing; see the schedule note in nfl_morning_routine.yml")
    except Exception as e:                      # noqa: BLE001
        _check(results, "Morning run punctuality", False, "could not measure", str(e))

    # ── Odds tab: present, one week, not stale ───────────────────────────────
    try:
        odds = edges.sheet_to_dicts(sh.worksheet("NFL Odds"))
        games = {(r["away_team"], r["home_team"]) for r in odds if r.get("home_team")}
        kicks = [tracking._parse_utc(r.get("commence_time")) for r in odds]
        kicks = [k for k in kicks if k]
        future = [k for k in kicks if k > now_utc]
        _check(results, "Odds loaded", bool(games), f"{len(games)} game(s) on the board")
        _check(results, "Odds are for upcoming games", bool(future),
               f"{len(future)}/{len(kicks)} quotes are for future kickoffs",
               "if 0, the fetch is holding a finished week")
        tt = [r for r in odds if r.get("market_key") == "team_totals"]
        _check(results, "No team totals", bool(tt), f"{len(tt)} team-total quote(s)")
    except Exception as e:
        _check(results, "Odds loaded", False, "could not read NFL Odds", str(e))

    # ── Bet History integrity ────────────────────────────────────────────────
    try:
        bh = edges.sheet_to_dicts(sh.worksheet(tracking.BET_HISTORY_TAB))
        _check(results, "Bets tracked", bool(bh), f"{len(bh)} tracked bet(s)")

        # ── Bet History must never shrink ───────────────────────────────────
        # WHY (2026-09-11): a crash mid-rewrite left Bet History EMPTY. This
        # audit did flag "0 tracked bets" that morning — but the next day's
        # run re-entered the current board, the count looked healthy again,
        # and the alarm went green having been up for one day. 294 bets were
        # gone and nothing still said so.
        #
        # Rows are never deleted by design (they persist through grading), so
        # ANY drop in the count is data loss. Compare against a HIGH-WATER
        # mark, not last run's count: a last-run comparison fires once and
        # then accepts the damaged count as the new normal, which is exactly
        # the self-silencing that hid this. The mark only rises, so the check
        # stays red on every run until the rows come back or someone clears
        # the mark on purpose (e.g. after an owner-requested reset).
        prev_hw = 0
        try:
            for hrow in sh.worksheet(HEALTH_TAB).get_all_values():
                if len(hrow) >= 5 and hrow[2] == "Bet History never shrinks":
                    m = re.search(r"high-water (\d+)", hrow[4])
                    prev_hw = int(m.group(1)) if m else 0
        except Exception:
            pass
        hw = max(prev_hw, len(bh))
        _check(results, "Bet History never shrinks", len(bh) >= prev_hw,
               f"{len(bh)} rows" if len(bh) >= prev_hw
               else f"{len(bh)} rows — DOWN from {prev_hw}: tracked bets were lost",
               f"high-water {hw}. Rows are never deleted by design, so a drop is "
               f"data loss. If rows were removed ON PURPOSE, clear this cell to reset.")

        keys = [r.get("Bet Key") for r in bh]
        dupes = len(keys) - len(set(keys))
        _check(results, "No duplicate bets", dupes == 0,
               "no duplicates" if dupes == 0 else f"{dupes} duplicate Bet Key(s)",
               "the upsert should make duplicates impossible")

        missing_kick = [r for r in bh if not str(r.get("Kickoff UTC", "")).strip()]
        _check(results, "Kickoff timestamps present", not missing_kick,
               f"{len(missing_kick)} row(s) missing Kickoff UTC",
               "without it a bet can never be captured for CLV")

        past = [r for r in bh
                if (k := tracking._parse_utc(r.get("Kickoff UTC"))) and k < now_utc]
        uncaptured = [r for r in past if not str(r.get("Closing Captured", "")).strip()]
        _check(results, "Closing lines captured", not uncaptured,
               f"{len(uncaptured)} played game(s) with no closing line",
               "CLV cannot be computed for these")

        ungraded = [r for r in past if not str(r.get("Result", "")).strip()]
        _check(results, "Bets awaiting final score", not ungraded,
               f"{len(ungraded)} played bet(s) ungraded")

        awaiting = [r for r in bh
                    if (k := tracking._parse_utc(r.get("Kickoff UTC"))) and k >= now_utc]
        _check(results, "Games awaiting kickoff", not awaiting,
               f"{len(awaiting)} bet(s) on games not yet played")
    except Exception as e:
        _check(results, "Bets tracked", False, "could not read Bet History", str(e))

    # ── Credits ──────────────────────────────────────────────────────────────
    try:
        key = os.environ.get("ODDS_API_KEY") or os.environ.get("ODDS_API_KEY_NFL")
        r = requests.get("https://api.the-odds-api.com/v4/sports/americanfootball_nfl/events",
                         params={"apiKey": key, "dateFormat": "iso"}, timeout=20)
        used = r.headers.get("x-requests-used")
        remain = r.headers.get("x-requests-remaining")
        # /events is free, so this check costs nothing to run.
        ok = remain is not None and int(remain) > 1500
        _check(results, "API credits", ok, f"{remain} remaining ({used} used)",
               "NFL needs ~19/run lines-only, ~115 with props")
    except Exception as e:
        _check(results, "API credits", False, "could not read credit headers", str(e))

    # ── Props readiness (not yet enabled, so informational) ──────────────────
    import nfl_props_data as props_data
    # The "WR-CB matchup PDF" check lived here until 2026-11-28. The owner
    # retired that weekly sheet, so there is nothing left to verify: there is
    # no manual upload to go stale, and pass-catcher projections now run on the
    # position-group matchup and game script alone.
    #
    # Keeping the lesson, because it generalises to any hand-supplied input:
    # the original check only asked whether the file EXISTED, and reported
    # "OK — present" through all of Week 1 and into Week 2 while the file on
    # disk was still the July Super Bowl sample (6 rows, NE and SEA only). File
    # age was no help either — in GitHub Actions every file's timestamp is the
    # checkout time. The check only became useful once it tested CONTENT
    # against the current schedule. If a manual input ever returns, check what
    # it says, not that it is there.

    # Props were approved by the owner 2026-08-30, so ENABLED is now the
    # expected state — flagging it as a problem would be crying wolf, and a
    # status that is always red is one nobody reads.
    import nfl_fetch_odds as fetch
    import nfl_props_model as props_model
    _check(results, "Player props fetch", fetch.FETCH_PLAYER_PROPS,
           "enabled (expected)" if fetch.FETCH_PLAYER_PROPS else "DISABLED",
           "FETCH_PLAYER_PROPS in nfl_fetch_odds.py")
    _check(results, "Prop tracking gate", props_model.PROPS_TRACKING_ENABLED,
           "props write to Bet History" if props_model.PROPS_TRACKING_ENABLED
           else "GATED — props analysed but not tracked",
           "pending per-stat divisor recalibration off all 16 games' prop menus")

    # ── Prop level bias, measured independently of the model ─────────────────
    # calibrate_to_market() re-levels props at runtime, but a run that silently
    # fell back to the constants would leave the board skewed with nothing to
    # show for it. So this re-measures from the Projection Log — which records
    # every priced market, qualifying or not — rather than trusting a value the
    # model handed over. An independent check is the only kind worth having.
    #
    # WHY 0.04: the level correction is applied to the MEDIAN, so a healthy run
    # lands within rounding of 1.000. On 09-08 the stale constants put it at
    # 0.912 and the board went 94% Unders, so anything past ~4% is already
    # skewing which side we bet, well before it is large enough to notice by eye.
    try:
        plog = [r for r in edges.sheet_to_dicts(
            gc.open_by_key(edges.NFL_SHEET_ID).worksheet("Projection Log"))]
        # Scope to the most recent RUN, not merely the most recent date. The log
        # appends a fresh set of rows every run, so a day with two runs would
        # otherwise pool them — and the whole point of this check is to see the
        # level the model is at NOW, which pooling would average away.
        latest = max(((str(r.get("Date"))[:10], str(r.get("Run"))) for r in plog),
                     default=None)
        ratios = []
        for r in plog:
            if (str(r.get("Date"))[:10], str(r.get("Run"))) != latest:
                continue
            if r.get("Bet Type") not in PROP_TYPES:
                continue
            try:
                proj = float(r.get("Our Projection"))
                line = float(r.get("Consensus Line"))
            except (TypeError, ValueError):
                continue
            if line > 0:
                ratios.append(proj / line)
        if len(ratios) < 20:
            _check(results, "Prop level bias", True,
                   f"only {len(ratios)} market(s) logged — not enough to measure",
                   "informational until a full menu is posted")
        else:
            med = statistics.median(ratios)
            under = sum(1 for x in ratios if x < 1.0) / len(ratios)
            _check(results, "Prop level bias", abs(med - 1.0) <= 0.04,
                   f"median projection/line {med:.3f} on n={len(ratios)} "
                   f"({under:.0%} below line)",
                   "runtime calibration may have fallen back — check the "
                   "organic sheet's Update Date tab for a refresh")
    except Exception as e:
        _check(results, "Prop level bias", False, "could not measure", str(e))

    # SHEET SIZE. This is the alarm that did not exist on 2026-12-23, when the
    # whole pipeline had been dead for four days and nothing said so.
    #
    # WHAT HAPPENED: the spreadsheet hit 19,999,932 cells against a hard
    # ceiling of 20,000,000 and no tab could grow, so every append and every
    # grid-growing rewrite failed. Symptoms were baffling without this check -
    # "Analyze edges" failed while grading passed (grading rewrites in place
    # and does not grow the grid), and the crash crept earlier each day as the
    # last few thousand free cells were used up. Nine of ten morning runs
    # failed before anyone noticed.
    #
    # The Line Log was 90% of it: 894,863 rows, and it had been provisioned at
    # 20 columns while its header is 11, so 8.05M cells were empty padding.
    # Trimming the padding bought 8.5M cells back without deleting a row.
    #
    # Threshold 15M, not something tighter: the Line Log grows roughly 89k
    # cells a day in season, so 15M leaves about seven weeks to act - enough
    # warning to archive deliberately rather than in a panic mid-slate.
    try:
        meta = gc.open_by_key(edges.NFL_SHEET_ID).fetch_sheet_metadata()
        per_tab = []
        cells = 0
        for sh_ in meta.get("sheets", []):
            gp = sh_["properties"]["gridProperties"]
            n = gp["rowCount"] * gp["columnCount"]
            cells += n
            per_tab.append((n, sh_["properties"]["title"]))
        per_tab.sort(reverse=True)
        biggest = ", ".join(f"{t} {n:,}" for n, t in per_tab[:3])
        _check(results, "Sheet size", cells < 15_000_000,
               f"{cells:,} cells ({cells / 20_000_000:.0%} of the 20,000,000 limit)",
               f"largest: {biggest}. Over 15M, archive old Line Log rows off "
               f"this spreadsheet - at 20M every write fails at once.")
    except Exception as e:
        _check(results, "Sheet size", False, "could not read sheet metadata", str(e))

    # LOG ARCHIVE. The sheet-size check above says the room is running out; this
    # one says whether the thing that makes room is actually running. The 19-23
    # Dec outage happened because nothing watched either.
    try:
        import nfl_archive as archive
        try:
            arch_sh = gc.open_by_key(archive.ARCHIVE_SHEET_ID)
            reachable, why = True, f"'{arch_sh.title}'"
        except Exception as ex:
            reachable, why = False, f"{type(ex).__name__}: {ex}"
        _check(results, "Log archive reachable", reachable, why,
               "the owner must share the archive sheet with the service "
               "account as Editor - it cannot create Google files itself")

        if reachable:
            cutoff = (now.date() - timedelta(days=archive.RETAIN_DAYS)
                      ).strftime("%Y-%m-%d")
            backlog = 0
            for tab, header, order_col, _keys in archive.LOGS:
                col = sh.worksheet(tab).col_values(
                    header.index(order_col) + 1)[1:]
                backlog += archive.old_prefix(col, cutoff)
            # one morning run clears MAX_CHUNKS * CHUNK_ROWS rows per log, so a
            # backlog over a few runs' worth means archiving has stalled
            ceiling = archive.MAX_CHUNKS * archive.CHUNK_ROWS * 4
            _check(results, "Log archive backlog", backlog <= ceiling,
                   f"{backlog:,} row(s) older than {cutoff} still in the main sheet",
                   f"over {ceiling:,} means the archive step is not keeping up - "
                   f"check the 'Archive old log rows' step in the morning run")
    except Exception as e:
        _check(results, "Log archive reachable", False,
               "could not check the archive", str(e))

    # PROJECTION SKILL. The only check that asks whether the model knows
    # anything, as opposed to whether the plumbing ran. It READS the tab that
    # nfl_beta_audit.py writes weekly and deliberately does not refit here: a
    # refit loads a season of play-by-play, and the daily audit has to stay
    # cheap enough to run on every morning firing.
    try:
        import nfl_beta_audit as beta_audit
        measured, brows = beta_audit.latest_measured(gc)

        def _bnum(r, i):
            try:
                return float(str(r[i]).strip())
            except (ValueError, IndexError, TypeError):
                return None

        if not measured:
            _check(results, "Beta audit freshness", True, "not measured yet",
                   "first run: python nfl_beta_audit.py")
        else:
            age = (now.date() - datetime.strptime(measured[:10],
                                                  "%Y-%m-%d").date()).days
            # CONTROL ROWS FIRST. The control regresses the market line on the
            # actual result. If it collapses, the join or the actuals are
            # broken and every beta on the tab is garbage. Without this check,
            # "we have no edge" and "the script is wrong" look identical - and
            # the 09-11 wipe was exactly that, NaN play-by-play yards grading
            # as zeros.
            #
            # THE BAND IS DELIBERATELY WIDE, not sloppy. Discrete low-count
            # markets attenuate: Pass TDs measured +0.593 on 2026-12-13 with
            # t +2.64 because actual TDs are 0-4 against lines that barely
            # leave 1.5-2.5, so there is almost no variance in x to fit. A band
            # tight enough to call that broken would false-alarm every week,
            # and a check that cries wolf stops being read. The failure this
            # must catch is a collapse toward zero, so it tests magnitude
            # against a floor AND significance.
            bad = []
            for r in brows:
                if str(r[2]) != "control":
                    continue
                b, t = _bnum(r, 3), _bnum(r, 5)
                if b is None or t is None or not (0.45 <= abs(b) <= 2.0) \
                        or abs(t) < 2.0:
                    bad.append(r[1])
            if bad:
                _check(results, "Beta audit freshness", False,
                       f"CONTROL out of range for {', '.join(sorted(set(bad)))}",
                       "the fit itself is broken - ignore every beta on the "
                       f"'{beta_audit.BETA_TAB}' tab until this is fixed")
            else:
                _check(results, "Beta audit freshness", age <= 8,
                       f"last measured {age}d ago ({measured[:10]}), "
                       f"{len(brows)} row(s)",
                       "the weekly refit has stopped - the morning routine "
                       "runs nfl_beta_audit.py --if-stale 7")

            skilled = sorted({r[1] for r in brows if str(r[2]) == "ours"
                              and str(r[8]).strip().upper() == "YES"})
            _check(results, "Projection skill (beta)", bool(skilled),
                   (f"{', '.join(skilled)} clear t>={beta_audit.MIN_BETA_T}"
                    if skilled else
                    f"no market clears t>={beta_audit.MIN_BETA_T}"),
                   f"fit on the UNSELECTED Projection Log; see the "
                   f"'{beta_audit.BETA_TAB}' tab. CALIBRATION is only changed "
                   f"on the owner's say-so.")
    except Exception as e:
        _check(results, "Beta audit freshness", False,
               "could not read the beta audit", str(e))

    return [[today + " " + now.strftime("%H:%M")] + row for row in results]


def write_health(gc, rows) -> str:
    problems = [r for r in rows if r[1] == "PROBLEM"]
    status = "NEEDS ATTENTION" if problems else "OK"
    banner = [rows[0][0] if rows else "", status,
              "OVERALL", f"{len(problems)} problem(s), {len(rows)} check(s)",
              "; ".join(r[2] for r in problems) if problems else "all clear"]
    w = tracking._tab(gc, HEALTH_TAB, HEALTH_HEADER)
    # Never clear-then-write: an empty Health tab would also erase the Bet
    # History high-water mark and silently reset that alarm.
    tracking.safe_rewrite(w, [HEALTH_HEADER, banner] + rows)
    return status


def main():
    print("=" * 60)
    print("nfl_pipeline_audit.py — NFL Pipeline Health")
    print("=" * 60)
    gc = edges.get_client()
    rows = audit(gc)
    status = write_health(gc, rows)
    print()
    for r in rows:
        mark = {"OK": "  ok  ", "NOTE": " note ", "PROBLEM": " PROB "}[r[1]]
        print(f"[{mark}] {r[2]:<32} {r[3]}")
    print()
    print(f"OVERALL: {status}  (written to '{HEALTH_TAB}' tab)")


if __name__ == "__main__":
    main()
