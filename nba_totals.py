"""
nba_totals.py — the opening-totals tracker (SHADOW test, approved 2026-12-01).

WHY IT EXISTS
-------------
The zero-credit backtest (nba_totals_backtest.py, 1,523 games) found that our
own team model never beats the CLOSING total, but the OPENING total moves
toward it: the market closes about a sixth (2025-26) to a third (2026-27, out
of sample) of the gap by tip. Bets at the opener with a 4+ point gap went
53.5% and 55.3% — a thin edge that only exists if the opener is caught.

WHY EVERY 15 MINUTES (owner's call 2026-12-01: once a day "is a huge mistake")
The edge decays as the line moves toward us, so a once-a-day look would land
hours after the open and undercount it — and could never measure how long a
subscriber has to act. A totals-only pull covers every NBA game at once for
1 credit (measured), so checking every 15 minutes from 9 AM to 1 AM Eastern is
~64 credits a day, ~2,000 a month.

WHAT IT RECORDS (nothing is published)
  Totals Log      every game's line whenever it changes (first sighting = our
                  opener), never in-play: games are dropped at the OFFICIAL tip
  Totals Tracker  one row per game: opener, our number, the gap, the current
                  line, and a SHADOW BET the first time the gap reaches 4
                  points (best line and price at that moment), then its
                  closing line, CLV and result
  Totals Performance  the record, laid out the owner's way
"""

import statistics as st
from datetime import timedelta

import requests

import nba_common as c
import nba_schedule as s
import nba_tracking as t

TOTALS_LOG_TAB = "Totals Log"
TRACKER_TAB = "Totals Tracker"
PERF_TAB = "Totals Performance"

SHADOW_GAP = 4.0          # the backtest's best region (|model - line| >= 4)
CLOSE_FRESH_MIN = 20      # a close counts only if we were checking up to tip
CHECK_EVERY_MIN = 15
WINDOW_START_HOUR = 9     # 9 AM ...
WINDOW_END_HOUR = 1       # ... to 1 AM Eastern

# "Model" / "Model Total" are the RE-LEVELLED number (see nba_team_model.LEVEL
# notes); "Level Offset" is what was subtracted from the raw model that day.
LOG_HEADER = ["Snapshot", "Event ID", "Game", "Tip (ET)", "Books", "Consensus", "Low", "High",
              "Best Over Line", "Best Over Price", "Best Over Book",
              "Best Under Line", "Best Under Price", "Best Under Book", "Model", "Level Offset",
              "Gap", "Change"]

TRACKER_HEADER = [
    "Event ID", "ESPN ID", "Game", "Tip (ET)", "Tip UTC", "Home", "Away",
    "First Seen (ET)", "First Seen UTC", "Opening Total", "Opening Books", "Model Total",
    "Level Offset", "Opening Gap", "Current Total", "Last Checked (ET)", "Last Checked UTC",
    "Shadow Side", "Shadow Line", "Shadow Price", "Shadow Book", "Shadow At (ET)",
    "Shadow Gap", "Mins After Open",
    "Closing Total", "Close Snapshot (ET)", "Close Fresh", "CLV (pts)",
    "Actual Total", "Result", "Units", "Graded", "Log Sig",
]
# column -> display pattern (see nba_common.FMT_*). Display only: reads are unformatted.
TRACKER_NUMBERS = {
    "Opening Total": c.FMT_DEC, "Opening Books": c.FMT_INT, "Model Total": c.FMT_TWO,
    "Level Offset": c.FMT_SIGNED, "Opening Gap": c.FMT_SIGNED, "Current Total": c.FMT_DEC,
    "Shadow Line": c.FMT_DEC, "Shadow Price": c.FMT_PRICE, "Shadow Gap": c.FMT_SIGNED,
    "Mins After Open": c.FMT_INT, "Closing Total": c.FMT_DEC,
    "CLV (pts)": c.FMT_SIGNED_LINE, "Actual Total": c.FMT_INT, "Units": c.FMT_SIGNED,
}

PERF_HEADER = ["Scope", "Group", "Bets", "Wins", "Losses", "Pushes", "Win %", "Units",
               "ROI %", "Avg CLV (pts)"]


def in_window(now_et) -> bool:
    return now_et.hour >= WINDOW_START_HOUR or now_et.hour < WINDOW_END_HOUR


def _summary(books: dict) -> dict:
    """books: {book: (line, over_price, under_price)} -> consensus and best offers."""
    lines = [b[0] for b in books.values()]
    over = min(books.items(), key=lambda kv: (kv[1][0], -kv[1][1]))
    under = max(books.items(), key=lambda kv: (kv[1][0], kv[1][2]))
    return {"books": len(books), "consensus": st.median(lines), "low": min(lines), "high": max(lines),
            "over": (over[1][0], over[1][1], over[0]), "under": (under[1][0], under[1][2], under[0])}


def _sig(sm: dict) -> str:
    return f"{sm['consensus']:g}|o{sm['over'][0]:g}@{sm['over'][1]:g}|u{sm['under'][0]:g}@{sm['under'][1]:g}"


def fetch_totals(api_key: str):
    r = requests.get(f"{c.ODDS_BASE}/sports/{c.SPORT}/odds",
                     params={"apiKey": api_key, "markets": "totals", "bookmakers": c.BOOKS,
                             "oddsFormat": "american", "dateFormat": "iso"}, timeout=30)
    hdr = {k: r.headers.get(k) for k in ("x-requests-used", "x-requests-remaining", "x-requests-last")}
    r.raise_for_status()
    return r.json(), hdr


def check(gc, api_key: str, model) -> dict:
    """One totals check across every posted game (1 credit)."""
    now = c.now_utc()
    local = now.astimezone(c.ET)
    spent = _nba_credits_this_month(gc)
    if spent + 1 > _cap():
        print(f"  [credits] NBA month-to-date {spent} at the cap — skipping the totals check")
        return {"skipped": True}
    data, hdr = fetch_totals(api_key)
    remaining = c.num(hdr.get("x-requests-remaining"))

    # Official tips (and ESPN ids) for every date the board covers.
    dates = sorted({c.parse_utc(e["commence_time"]).astimezone(c.ET).date() for e in data
                    if c.parse_utc(e.get("commence_time"))})
    sched = s.games_for([d for d in dates if (d - local.date()).days <= 4]) if dates else []
    by_pair = {}
    for g in sched:
        by_pair.setdefault((g["home"], g["away"]), []).append(g)
    upcoming_played = {(g["home"], g["tip_utc"].astimezone(c.ET).date()) for g in sched} | \
                      {(g["away"], g["tip_utc"].astimezone(c.ET).date()) for g in sched}

    ws = c.open_tab(gc, TRACKER_TAB, TRACKER_HEADER)
    header, rows = c.read_rows(ws)
    ix = {h: i for i, h in enumerate(header)}
    by_id = {str(r[ix["Event ID"]]): r for r in rows}
    log_rows, new_games, new_bets, seen = [], 0, 0, 0

    for e in data:
        commence = c.parse_utc(e.get("commence_time"))
        home, away = c.team_code(e.get("home_team")), c.team_code(e.get("away_team"))
        if commence is None or not home or not away:
            continue
        cands = [g for g in by_pair.get((home, away), [])
                 if abs((g["tip_utc"] - commence).total_seconds()) <= 6 * 3600]
        g = min(cands, key=lambda g: abs((g["tip_utc"] - commence).total_seconds())) if cands else None
        tip = g["tip_utc"] if g else commence - timedelta(minutes=c.COMMENCE_OFFSET_MIN)
        if tip <= now:
            continue                      # NEVER log in-play lines: official tip has passed
        books = {}
        for b in e.get("bookmakers", []):
            for m in b.get("markets", []):
                if m.get("key") != "totals":
                    continue
                pts = {o["name"]: (c.num(o.get("point")), c.num(o.get("price"))) for o in m.get("outcomes", [])}
                if "Over" in pts and "Under" in pts and pts["Over"][0] is not None \
                        and pts["Over"][0] == pts["Under"][0] and None not in (pts["Over"][1], pts["Under"][1]):
                    books[b["key"]] = (pts["Over"][0], pts["Over"][1], pts["Under"][1])
        if not books:
            continue
        seen += 1
        sm = _summary(books)
        pred = model.predict(home, away, tip.astimezone(c.ET).date(), upcoming_played) if model else None
        level = round(getattr(model, "level", 0.0) or 0.0, 2)
        mtotal = round(pred[0] - level, 2) if pred else None     # RE-LEVELLED number
        gap = round(mtotal - sm["consensus"], 2) if mtotal is not None else None
        eid = e["id"]
        r = by_id.get(eid)
        change = ""
        if r is None:
            r = [""] * len(header)
            for col, val in (("Event ID", eid), ("ESPN ID", g["espn_id"] if g else ""),
                             ("Game", f"{e.get('away_team')} @ {e.get('home_team')}"),
                             ("Home", home), ("Away", away), ("First Seen (ET)", c.fmt_et(now)),
                             ("First Seen UTC", c.iso_utc(now)), ("Opening Total", sm["consensus"]),
                             ("Opening Books", sm["books"]),
                             ("Opening Gap", "" if gap is None else gap)):
                r[ix[col]] = val
            rows.append(r)
            by_id[eid] = r
            new_games += 1
            change = "first seen"
        r[ix["Tip (ET)"]] = c.fmt_et(tip)
        r[ix["Tip UTC"]] = c.iso_utc(tip)
        if g and not str(r[ix["ESPN ID"]]).strip():
            r[ix["ESPN ID"]] = g["espn_id"]
        r[ix["Model Total"]] = "" if mtotal is None else mtotal
        r[ix["Level Offset"]] = level if mtotal is not None else ""
        if str(r[ix["Opening Gap"]]).strip() == "" and gap is not None and change:
            r[ix["Opening Gap"]] = gap
        r[ix["Current Total"]] = sm["consensus"]
        r[ix["Last Checked (ET)"]] = c.fmt_et(now)
        r[ix["Last Checked UTC"]] = c.iso_utc(now)
        sig = _sig(sm)
        if sig != str(r[ix["Log Sig"]]):
            change = change or "moved"
            r[ix["Log Sig"]] = sig
        if change:
            log_rows.append([c.iso_utc(now), eid, r[ix["Game"]], c.fmt_et(tip), sm["books"],
                             sm["consensus"], sm["low"], sm["high"], *sm["over"], *sm["under"],
                             "" if mtotal is None else mtotal, level if mtotal is not None else "",
                             "" if gap is None else gap, change])
        # SHADOW BET: the first time the gap reaches the bar, at the best line
        # for our side right now. Frozen once recorded.
        if gap is not None and abs(gap) >= SHADOW_GAP and not str(r[ix["Shadow Side"]]).strip():
            side = "Over" if gap > 0 else "Under"
            line, price, book = sm["over"] if side == "Over" else sm["under"]
            first = c.parse_utc(r[ix["First Seen UTC"]]) or now
            for col, val in (("Shadow Side", side), ("Shadow Line", line), ("Shadow Price", price),
                             ("Shadow Book", c.book_name(book)), ("Shadow At (ET)", c.fmt_et(now)),
                             ("Shadow Gap", abs(gap)),
                             ("Mins After Open", round((now - first).total_seconds() / 60))):
                r[ix[col]] = val
            new_bets += 1

    rows.sort(key=lambda r: str(r[ix["Tip UTC"]]), reverse=True)
    if log_rows:
        c.open_tab(gc, TOTALS_LOG_TAB, LOG_HEADER).append_rows(log_rows, value_input_option="RAW")
    c.safe_rewrite(ws, [header] + rows)
    c.pin_formats(ws, header, TRACKER_NUMBERS)
    t.append_runs(gc, [[c.fmt_et(now), "totals", "", "all posted games", "",
                        int(c.num(hdr.get("x-requests-last"), 0) or 0), hdr.get("x-requests-used", ""),
                        hdr.get("x-requests-remaining", ""), seen, seen if model else 0, seen,
                        new_bets, "", "",
                        f"totals check; level {getattr(model, 'level', 0.0):+.2f} "
                        f"(n{getattr(model, 'level_n', 0)}); model through {getattr(model, 'last_game', '')}"]])
    if remaining is not None and remaining < 2000:
        print(f"  [credits] shared plan down to {remaining:.0f}")
    print(f"  totals: {seen} game(s) on the board, {new_games} first seen, {len(log_rows)} line "
          f"change(s), {new_bets} new shadow bet(s), {hdr.get('x-requests-last')} credit")
    return {"games": seen, "new": new_games, "changes": len(log_rows), "bets": new_bets}


def _cap() -> int:
    import nba_props as p
    return p.NBA_MONTHLY_CAP


def _nba_credits_this_month(gc) -> int:
    import nba_props as p
    return p.nba_credits_this_month(gc)


# ── Closing lines, grading, performance ───────────────────────────────────────
def _finals(day) -> dict:
    """{(home, away): (total, completed)} from the ESPN scoreboard (free)."""
    r = requests.get(s.ESPN_SCOREBOARD, params={"dates": day.strftime("%Y%m%d")}, headers=s.UA, timeout=20)
    r.raise_for_status()
    out = {}
    for ev in r.json().get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        sides, total = {}, 0.0
        for x in comp.get("competitors", []):
            sides[x.get("homeAway")] = c.team_code(x.get("team", {}).get("displayName"))
            total += c.num(x.get("score"), 0) or 0
        done = bool(((ev.get("status") or {}).get("type") or {}).get("completed"))
        if sides.get("home") and sides.get("away"):
            out[(sides["home"], sides["away"])] = (total, done)
    return out


def capture_and_grade(gc, force: bool = False) -> dict:
    """Closing totals for tipped games (from the Totals Log) and final scores
    (ESPN). Full lookback, idempotent: every unfinished row, every run. The
    Performance tab is rebuilt only when something changed (or force=True),
    because this now runs every 30 minutes."""
    ws = c.open_tab(gc, TRACKER_TAB, TRACKER_HEADER)
    header, rows = c.read_rows(ws)
    if not rows:
        return {"closed": 0, "graded": 0}
    ix = {h: i for i, h in enumerate(header)}
    now = c.now_utc()
    need_close = [r for r in rows if not str(r[ix["Closing Total"]]).strip()
                  and (c.parse_utc(r[ix["Tip UTC"]]) or now) <= now]
    closed = graded = 0
    if need_close:
        lh, lrows = c.read_rows(c.open_tab(gc, TOTALS_LOG_TAB, LOG_HEADER))
        li = {h: i for i, h in enumerate(lh)}
        hist = {}
        for q in lrows:
            ts = c.parse_utc(q[li["Snapshot"]])
            if ts:
                hist.setdefault(str(q[li["Event ID"]]), []).append((ts, c.num(q[li["Consensus"]])))
        for r in need_close:
            tip = c.parse_utc(r[ix["Tip UTC"]])
            pre = [x for x in hist.get(str(r[ix["Event ID"]]), []) if tip and x[0] < tip and x[1] is not None]
            if not pre:
                continue
            ts, close = max(pre)
            last_checked = c.parse_utc(r[ix["Last Checked UTC"]])
            fresh = bool(last_checked and tip and last_checked >= tip - timedelta(minutes=CLOSE_FRESH_MIN))
            r[ix["Closing Total"]] = close
            r[ix["Close Snapshot (ET)"]] = c.fmt_et(ts)
            r[ix["Close Fresh"]] = "TRUE" if fresh else "FALSE"
            line = c.num(r[ix["Shadow Line"]])
            if line is not None:
                r[ix["CLV (pts)"]] = round(close - line, 2) if r[ix["Shadow Side"]] == "Over" else round(line - close, 2)
            closed += 1
    todo = [r for r in rows if not str(r[ix["Graded"]]).strip()
            and (c.parse_utc(r[ix["Tip UTC"]]) or now) + timedelta(hours=3) <= now]
    finals = {}
    for r in todo:
        tip = c.parse_utc(r[ix["Tip UTC"]])
        day = tip.astimezone(c.ET).date()
        if day not in finals:
            try:
                finals[day] = _finals(day)
            except Exception as e:                       # noqa: BLE001
                print(f"  [totals] ESPN scoreboard {day}: {e}")
                finals[day] = {}
        res = finals[day].get((str(r[ix["Home"]]), str(r[ix["Away"]])))
        if not res or not res[1]:
            continue
        actual = res[0]
        r[ix["Actual Total"]] = actual
        line, side = c.num(r[ix["Shadow Line"]]), str(r[ix["Shadow Side"]])
        if line is None:
            r[ix["Result"]], r[ix["Units"]] = "no bet", ""
        elif actual == line:
            r[ix["Result"]], r[ix["Units"]] = "Push", 0
        elif (actual > line) == (side == "Over"):
            r[ix["Result"]], r[ix["Units"]] = "Win", round(c.profit_per_unit(r[ix["Shadow Price"]]) or 0, 4)
        else:
            r[ix["Result"]], r[ix["Units"]] = "Loss", -1
        r[ix["Graded"]] = c.iso_utc(now)
        graded += 1
    if closed or graded:
        c.safe_rewrite(ws, [header] + rows)
        c.pin_formats(ws, header, TRACKER_NUMBERS)
    if force or closed or graded:
        rebuild_performance(gc, header, rows)
    return {"closed": closed, "graded": graded}


def _agg(rs, ix) -> list:
    w = sum(1 for r in rs if r[ix["Result"]] == "Win")
    l_ = sum(1 for r in rs if r[ix["Result"]] == "Loss")
    p = sum(1 for r in rs if r[ix["Result"]] == "Push")
    units = sum(c.num(r[ix["Units"]], 0) or 0 for r in rs)
    clv = [v for v in (c.num(r[ix["CLV (pts)"]]) for r in rs) if v is not None]
    return [w + l_ + p, w, l_, p, round(w / (w + l_), 4) if w + l_ else "", round(units, 2),
            round(units / (w + l_), 4) if w + l_ else "", round(sum(clv) / len(clv), 2) if clv else ""]


def rebuild_performance(gc, header=None, rows=None) -> None:
    """Simple total on top, then cuts, then day by day (newest first) — the
    owner's layout. Plus the evidence line: does the market move toward us?"""
    if header is None:
        header, rows = c.read_rows(c.open_tab(gc, TRACKER_TAB, TRACKER_HEADER))
    ix = {h: i for i, h in enumerate(header)}
    bets = [r for r in rows if r[ix["Result"]] in ("Win", "Loss", "Push")]
    pad = [""] * (len(PERF_HEADER) - 2)

    # Market moves toward us? slope of (close - open) on (model - open), all games.
    pairs = [(c.num(r[ix["Opening Gap"]]), c.num(r[ix["Closing Total"]]) - c.num(r[ix["Opening Total"]]))
             for r in rows if c.num(r[ix["Opening Gap"]]) is not None
             and c.num(r[ix["Closing Total"]]) is not None and c.num(r[ix["Opening Total"]]) is not None]
    if len(pairs) >= 10:
        xs, ys = [p[0] for p in pairs], [p[1] for p in pairs]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
        resid = [y - my - b * (x - mx) for x, y in zip(xs, ys)]
        se = (sum(e * e for e in resid) / max(len(xs) - 2, 1) / sxx) ** 0.5 if sxx else 0.0
        evidence = (f"Does the line move toward our number? slope {b:+.2f} ± {se:.2f} over {len(pairs)} "
                    f"games (backtest: +0.16 last season, +0.33 this season). 0 = no.")
    else:
        evidence = f"Does the line move toward our number? needs 10+ closed games ({len(pairs)} so far)."

    grid = [PERF_HEADER, ["TOTAL", "all shadow bets"] + _agg(bets, ix),
            ["", "SHADOW TEST — nothing published. A bet is logged the first time our number and the "
                 "market total are 4+ points apart, at the best line then."] + pad,
            ["", evidence] + pad,
            ["", "BY SIDE"] + pad]
    for sd in ("Over", "Under"):
        grid.append(["Side", sd] + _agg([r for r in bets if r[ix["Shadow Side"]] == sd], ix))
    grid.append(["", "BY GAP AT THE BET"] + pad)
    for lo, hi, label in ((4, 6, "4 to 6 pts"), (6, 8, "6 to 8 pts"), (8, 99, "8+ pts")):
        grid.append(["Gap", label] + _agg([r for r in bets if lo <= (c.num(r[ix["Shadow Gap"]], 0) or 0) < hi], ix))
    grid.append(["", "BY HOW SOON AFTER THE OPENER"] + pad)
    for lo, hi, label in ((0, 60, "within 1 hour"), (60, 360, "1 to 6 hours"), (360, 10 ** 9, "6+ hours")):
        grid.append(["Timing", label] + _agg(
            [r for r in bets if lo <= (c.num(r[ix["Mins After Open"]], 0) or 0) < hi], ix))
    days = {}
    for r in bets:
        tip = c.parse_utc(r[ix["Tip UTC"]])
        if tip:
            days.setdefault(tip.astimezone(c.ET).date(), []).append(r)
    if days:
        grid.append(["", "BY DAY — most recent first"] + pad)
        for d in sorted(days, reverse=True):
            grid.append([f"{d:%a %b %d}", "all"] + _agg(days[d], ix))
    pws = c.open_tab(gc, PERF_TAB, PERF_HEADER)
    c.safe_rewrite(pws, grid)
    c.pin_formats(pws, PERF_HEADER, ["Units", "Avg CLV (pts)"], ["Win %", "ROI %"],
                  number_pattern="0.00", percent_pattern="0.00%")
