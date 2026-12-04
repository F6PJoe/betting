"""
nba_tracking.py — Bet History, Line Log, Projection Log, run log, Board, and
closing-line value for the NBA props model. Patterns copied from
nfl_bet_tracking.py (the spec); the NBA-specific differences are noted inline.

  Bet History     permanent record, one row per tracked bet, keyed on
                  EVENT + PLAYER + STAT + SIDE + LINE. Entry values are FROZEN
                  at first qualification and never rewritten — overwriting them
                  is how MLB's CLV silently read zero for its whole existence.
  Opinion Group   EVENT + PLAYER. A player's points, rebounds, assists and threes
                  all ride on the same minutes, so they are one opinion, not four.
                  Is Primary marks the strongest bet in the group; win/ROI is
                  judged on primaries only, CLV on every row.
  Line Log        every distinct line, every book's best price at it, for every
                  player-market, on every pass — filter-free, so a bet's line is
                  tracked whether or not anything qualified.
  Projection Log  EVERY player-market priced on every pass, qualified or not —
                  so thresholds can be re-cut on evidence, never on survivors.
  Runs            one row per pass: credits, sample sizes, calibration factors.
  Board           tonight's tracked bets, rebuilt after each entry pass.
"""

import math
from datetime import datetime, timedelta

import gspread

import nba_common as c

# Props passes per game, earliest first. Only "entry" creates bets; the two
# "look" passes record prices so the trial can show WHEN the edge is biggest.
PASS_NAMES = ("look-am", "look-4h", "entry", "look-30", "close")

# How long before the official tip the 4-hour look opens (nba_loop.PASS_WINDOWS
# reads it from here, so the morning look below can never overlap it).
LOOK_4H_LEAD_MIN = 235

# ── Morning look (owner, 2026-12-04) ──────────────────────────────────────────
# One record-only price check at 11:20 AM Eastern for each evening game. It lets
# the trial show whether bets could go on the sheet in the morning, when
# subscribers plan their day, without being worse than the 85-minute bets.
# Earlier means before the day's injury news and with fewer props posted, but
# against softer lines; which wins is measured, not guessed.
#   11:20 sits clear of Joe's hourly run (starts :12, lands :13-:14).
#   The window shuts at 12:30 PM: a "morning" price taken later would mislabel
#   the study (the same rule as PASS_WINDOWS: never run a pass late).
#   Only games whose 4-hour look opens after 12:30 (tip 4:25 PM or later) get
#   one; for an afternoon game the 4-hour look already is the morning look.
#   Approved "for the rest of the trial": 5 Dec to 22 Dec only.
LOOK_AM_OPENS, LOOK_AM_CLOSES = (11, 20), (12, 30)       # Eastern clock times
LOOK_AM_FIRST_DAY, LOOK_AM_LAST_DAY = "2026-12-05", "2026-12-22"


def look_am_window(tip_utc):
    """(opens, closes) for this game's morning look, or None if it gets none."""
    tip_et = tip_utc.astimezone(c.ET)
    if not LOOK_AM_FIRST_DAY <= tip_et.strftime("%Y-%m-%d") <= LOOK_AM_LAST_DAY:
        return None
    opens = tip_et.replace(hour=LOOK_AM_OPENS[0], minute=LOOK_AM_OPENS[1], second=0, microsecond=0)
    closes = tip_et.replace(hour=LOOK_AM_CLOSES[0], minute=LOOK_AM_CLOSES[1], second=0, microsecond=0)
    if tip_et - timedelta(minutes=LOOK_4H_LEAD_MIN) < closes:
        return None
    return opens, closes

BET_HISTORY_TAB = "Bet History"
LINE_LOG_TAB = "Line Log"
PROJECTION_LOG_TAB = "Projection Log"
RUNS_TAB = "Runs"
BOARD_TAB = "Board"

BET_HISTORY_HEADER = [
    "Bet Key", "Opinion Group", "Is Primary", "Model",
    "Entry Date", "Entry Run", "Event ID", "ESPN ID", "Game", "Tip (ET)", "Tip UTC",
    "Player", "Team", "Bet Type", "Side", "Bet On",
    # FROZEN at first qualification
    "Entry Line", "Entry Consensus", "Books At Line", "Entry Price", "Entry Book",
    "Entry Stars", "Entry Units", "Entry Model", "Entry Market", "Entry Projection",
    "Entry Prob", "Entry Fair Prob", "Entry Edge pp", "Entry Model Edge pp", "Entry EV %",
    "Entry Minutes", "Entry Status",
    # lineup-change flag: Joe's projected minutes at the close pass
    "Close Minutes",
    # last snapshot strictly before the OFFICIAL tip
    "Closing Line", "Closing Price", "Closing Captured",
    # signed so positive always means we hold the better number / price
    "CLV Line", "CLV Price %",
    # grading
    "Actual", "Minutes Played", "Result", "Units Result", "Graded",
    # heartbeat (owner request 2026-12-02): when the pipeline last ran, Eastern.
    # Same on every row; refreshed every grading round (every 30 min), so a
    # stale value here means the runs have stopped.
    "Last Run (ET)",
]
# column -> display pattern (see nba_common.FMT_*). Display only: reads are unformatted.
BET_HISTORY_NUMBERS = {
    "Entry Line": c.FMT_DEC, "Entry Consensus": c.FMT_DEC, "Books At Line": c.FMT_INT,
    "Entry Price": c.FMT_PRICE, "Entry Stars": c.FMT_INT, "Entry Units": c.FMT_DEC,
    "Entry Model": c.FMT_ONE, "Entry Market": c.FMT_TWO, "Entry Projection": c.FMT_TWO,
    "Entry Prob": c.FMT_PROB, "Entry Fair Prob": c.FMT_PROB, "Entry Edge pp": c.FMT_TWO,
    "Entry Model Edge pp": c.FMT_TWO, "Entry EV %": c.FMT_TWO, "Entry Minutes": c.FMT_ONE,
    "Close Minutes": c.FMT_ONE,
    "Closing Line": c.FMT_DEC, "Closing Price": c.FMT_PRICE, "CLV Line": c.FMT_SIGNED_LINE,
    "CLV Price %": c.FMT_SIGNED, "Actual": c.FMT_INT, "Minutes Played": c.FMT_INT,
    "Units Result": c.FMT_SIGNED,
}

LINE_LOG_HEADER = ["Snapshot", "Pass", "Event ID", "Game", "Tip (ET)", "Tip UTC",
                   "Player", "Bet Type", "Side", "Line", "Best Price", "Best Book", "Books"]

PROJECTION_LOG_HEADER = [
    "Date", "Run", "Pass", "Event ID", "Game", "Tip (ET)", "Player", "Team", "Bet Type",
    "Status", "Model Min", "Model Mean", "Blended Mean", "Market Mean", "Level Factor",
    "Used Mean", "Consensus Line", "Books", "Best Side", "Best Line", "Best Price",
    "Best Book", "Our Prob", "Fair Prob", "Edge pp", "Model Edge pp", "EV %", "Stars", "Units",
    "Qualified", "Reason",
]
# Projection Log spans A..AE (31 columns); range reads use this.
PROJECTION_LOG_LAST_COL = "AE"

RUNS_HEADER = ["Time (ET)", "Pass", "Event ID", "Game", "Tip (ET)", "Credits This Call",
               "Credits Used", "Credits Remaining", "Player Markets", "Matched To Joe",
               "Priced", "Qualified", "Level Factors", "Joe Updated", "Note"]

BOARD_HEADER = ["Tip (ET)", "Game", "Player", "Bet", "Price", "Book", "Stars", "Units",
                "Joe Model", "Market", "Our Number", "EV %", "Minutes", "Status", "Primary"]


# ── Keys and CLV maths (same conventions as NFL) ──────────────────────────────
def opinion_group(event_id: str, player: str) -> str:
    return f"{event_id}|{c.norm_name(player)}"


def bet_key(event_id: str, player: str, bet_type: str, direction: str, line) -> str:
    return f"{event_id}|{c.norm_name(player)}|{bet_type}|{direction}|{c.fmt_line(line)}"


def clv_line(direction: str, entry_line, closing_line):
    """Over: closing - entry. Under: entry - closing. Positive = we hold the easier number."""
    e, cl = c.num(entry_line), c.num(closing_line)
    if e is None or cl is None:
        return None
    d = (direction or "").strip().lower()
    if d == "over":
        return round(cl - e, 2)
    if d == "under":
        return round(e - cl, 2)
    return None


def clv_price_pct(entry_price, closing_price):
    """Percentage POINTS of implied probability; positive = we bought it cheap."""
    e, cl = c.american_to_implied(entry_price), c.american_to_implied(closing_price)
    if e is None or cl is None:
        return None
    return round((cl - e) * 100, 2)


def _direction(side: str) -> str:
    s = str(side or "").strip()
    return "Over" if s.endswith(" Over") else ("Under" if s.endswith(" Under") else "")


def conform(header: list[str], rows: list[list], target: list[str]) -> tuple[list[str], list[list]]:
    """
    Map rows onto `target` by column NAME, keeping any columns the sheet has
    that the code does not (a newer schema) at the end. NEVER drops rows.

    Found 2026-12-02: upsert_bet_history used to reset to an EMPTY row list
    whenever the sheet's header differed from the code's — so the first time
    a column was added while an older run was still writing, that run would
    have rewritten Bet History with only its new bets. The same class of loss
    as the NFL wipe of 2026-09-11.
    """
    if header == target:
        return header, rows
    extra = [h for h in header if h not in target]
    new_header = list(target) + extra
    old = {h: i for i, h in enumerate(header)}
    return new_header, [[r[old[h]] if h in old and old[h] < len(r) else "" for h in new_header]
                        for r in rows]


def stamp_rows(header: list[str], rows: list[list]) -> None:
    """Set the 'Last Run (ET)' heartbeat on every row before a full rewrite."""
    if "Last Run (ET)" in header:
        i = header.index("Last Run (ET)")
        stamp = c.fmt_et(c.now_utc())
        for r in rows:
            r[i] = stamp


def stamp_last_run(gc) -> None:
    """Refresh just the heartbeat column (one read, one write) — called every
    grading round so Bet History always shows when the pipeline last ran."""
    ws = c.open_tab(gc, BET_HISTORY_TAB, BET_HISTORY_HEADER)
    n = len(ws.col_values(1))
    if n < 2:
        return
    col = BET_HISTORY_HEADER.index("Last Run (ET)") + 1
    letter = "".join(ch for ch in gspread.utils.rowcol_to_a1(1, col) if ch.isalpha())
    ws.update([[c.fmt_et(c.now_utc())]] * (n - 1), f"{letter}2:{letter}{n}", value_input_option="RAW")


# ── Bet History upsert ────────────────────────────────────────────────────────
def upsert_bet_history(gc, candidates: list[dict]) -> dict:
    """
    Insert first-time bets; never duplicate; never rewrite a frozen entry field.

    NEVER OPENS A BET ON A GAME THAT HAS STARTED — judged on the OFFICIAL tip,
    not the API's (+10 min) time. A missing tip fails OPEN (logged), so a gap in
    the schedule can never silently stop tracking.
    """
    ws = c.open_tab(gc, BET_HISTORY_TAB, BET_HISTORY_HEADER)
    header, rows = conform(*c.read_rows(ws), BET_HISTORY_HEADER)   # never drops rows
    ix = {h: i for i, h in enumerate(header)}
    by_key = {str(r[ix["Bet Key"]]): r for r in rows if str(r[ix["Bet Key"]]).strip()}
    groups = {str(r[ix["Opinion Group"]]) for r in rows if str(r[ix["Opinion Group"]]).strip()}

    now = c.now_utc()
    local = now.astimezone(c.ET)
    added = skipped_started = already = 0
    # Strongest first, so the Primary of each opinion group is its best bet.
    for cand in sorted(candidates, key=lambda x: -(c.num(x.get("ev_pct"), 0) or 0)):
        key = bet_key(cand["event_id"], cand["player"], cand["bet_type"], cand["direction"],
                      cand["line"])
        if key in by_key:
            already += 1
            continue
        tip = cand.get("tip_utc")
        if tip is not None and tip <= now:
            skipped_started += 1
            continue
        grp = opinion_group(cand["event_id"], cand["player"])
        primary = "FALSE" if grp in groups else "TRUE"
        groups.add(grp)
        new = [""] * len(header)

        def put(col, val):
            new[ix[col]] = val

        put("Bet Key", key)
        put("Opinion Group", grp)
        put("Is Primary", primary)
        put("Model", c.MODEL_COHORT)
        put("Entry Date", local.strftime("%Y-%m-%d"))
        put("Entry Run", local.strftime("%H:%M"))
        put("Event ID", cand["event_id"])
        put("ESPN ID", cand.get("espn_id", ""))
        put("Game", cand["game"])
        put("Tip (ET)", c.fmt_et(tip))
        put("Tip UTC", c.iso_utc(tip) if tip else "")
        put("Player", cand["player"])
        put("Team", cand.get("team", ""))
        put("Bet Type", cand["bet_type"])
        put("Side", f"{cand['player']} {cand['direction']}")
        put("Bet On", f"{cand['player']} {cand['direction']} {c.fmt_line(cand['line'])} "
                      f"{cand['bet_type']}")
        for col, k in (("Entry Line", "line"), ("Entry Consensus", "consensus_line"),
                       ("Books At Line", "books_at_line"), ("Entry Price", "price"),
                       ("Entry Stars", "stars"), ("Entry Units", "units"),
                       ("Entry Model", "model_mean"), ("Entry Market", "market_mean"),
                       ("Entry Projection", "used_mean"), ("Entry Prob", "our_prob"),
                       ("Entry Fair Prob", "fair_prob"), ("Entry Edge pp", "edge_pp"),
                       ("Entry Model Edge pp", "model_edge_pp"),
                       ("Entry EV %", "ev_pct"), ("Entry Minutes", "minutes")):
            v = c.num(cand.get(k))
            put(col, "" if v is None else v)
        put("Entry Book", c.book_name(cand.get("book", "")))
        put("Entry Status", cand.get("status", ""))
        rows.append(new)
        by_key[key] = new
        added += 1

    rows.sort(key=lambda r: (str(r[ix["Entry Date"]]), str(r[ix["Tip UTC"]]),
                             str(r[ix["Entry Run"]])), reverse=True)
    if added:
        # Readable book names on older rows too (they were written as API keys).
        for r in rows:
            r[ix["Entry Book"]] = c.book_name(r[ix["Entry Book"]])
        stamp_rows(header, rows)
        c.safe_rewrite(ws, [header] + rows)          # never clear-then-write
        c.pin_formats(ws, header, BET_HISTORY_NUMBERS)
    if skipped_started:
        print(f"  [guard] skipped {skipped_started} new bet(s) on games already tipped off")
    return {"added": added, "already": already, "skipped_started": skipped_started,
            "total": len(rows)}


def record_close_minutes(gc, event_id: str, minutes_by_player: dict) -> int:
    """At the close pass, write Joe's latest projected minutes onto this game's
    bets — Entry Minutes vs Close Minutes is the 'lineup changed after entry'
    flag that separates injury luck from model skill when reading CLV."""
    ws = c.open_tab(gc, BET_HISTORY_TAB, BET_HISTORY_HEADER)
    header, rows = c.read_rows(ws)
    if not rows:
        return 0
    ix = {h: i for i, h in enumerate(header)}
    n = 0
    for r in rows:
        if str(r[ix["Event ID"]]) != str(event_id) or str(r[ix["Close Minutes"]]).strip():
            continue
        m = minutes_by_player.get(c.norm_name(r[ix["Player"]]))
        if m is not None:
            r[ix["Close Minutes"]] = m
            n += 1
    if n:
        stamp_rows(header, rows)
        c.safe_rewrite(ws, [header] + rows)
        c.pin_formats(ws, header, BET_HISTORY_NUMBERS)
    return n


# ── Logs ──────────────────────────────────────────────────────────────────────
def append_line_log(gc, rows: list[list]) -> int:
    if rows:
        # RAW: USER_ENTERED turns the ISO stamp into a date serial, and closing
        # capture works by comparing stamps against the tip.
        c.open_tab(gc, LINE_LOG_TAB, LINE_LOG_HEADER).append_rows(rows, value_input_option="RAW")
    return len(rows)


def append_projection_log(gc, rows: list[list]) -> int:
    if rows:
        c.open_tab(gc, PROJECTION_LOG_TAB, PROJECTION_LOG_HEADER).append_rows(
            [[c._clean_cell(v) for v in r] for r in rows], value_input_option="RAW")
    return len(rows)


def append_runs(gc, rows: list[list]) -> None:
    """Add run-log rows at the TOP (row 2), newest first — the owner reads this
    tab to see when the pipeline last ran (2026-12-02), so the latest belongs
    where the eye lands, not at the bottom of a growing list. Nothing reads it
    by position: passes_done and the credit total scan every row."""
    if rows:
        c.open_tab(gc, RUNS_TAB, RUNS_HEADER).insert_rows(
            [[c._clean_cell(v) for v in r] for r in rows], row=2, value_input_option="RAW")


def _run_time(r, ix):
    try:
        return datetime.strptime(str(r[ix["Time (ET)"]]), "%Y-%m-%d %I:%M %p")
    except ValueError:
        return datetime.min


def sort_runs(gc) -> int:
    """Re-sort the whole Runs tab newest-first (rows written by an older run
    that appended at the bottom, or any out-of-order insert). Called once at
    the start of every run. Never clear-then-write: safe_rewrite."""
    ws = c.open_tab(gc, RUNS_TAB, RUNS_HEADER)
    header, rows = c.read_rows(ws)
    if len(rows) < 2:
        return len(rows)
    ix = {h: i for i, h in enumerate(header)}
    ordered = sorted(rows, key=lambda r: _run_time(r, ix), reverse=True)
    if ordered != rows:
        c.safe_rewrite(ws, [header] + ordered)
    return len(rows)


def latest_run(rows: list[list], ix: dict, pass_name: str):
    """The most recent Runs row of a given pass, by its time — not by position."""
    mine = [r for r in rows if str(r[ix["Pass"]]) == pass_name]
    return max(mine, key=lambda r: _run_time(r, ix)) if mine else None


def passes_done(gc, days_et: set) -> set:
    """{(pass, event_id)} completed on the given ET dates — the loop's
    idempotency key. Keyed on the work's own OUTPUT (a Runs row is written only
    after the pass's logs are written), never on 'a workflow ran'. One read."""
    ws = c.open_tab(gc, RUNS_TAB, RUNS_HEADER)
    header, rows = c.read_rows(ws)
    ix = {h: i for i, h in enumerate(header)}
    done = set()
    for r in rows:
        if str(r[ix["Time (ET)"]])[:10] in days_et and str(r[ix["Pass"]]) in PASS_NAMES:
            done.add((str(r[ix["Pass"]]), str(r[ix["Event ID"]])))
    return done


# ── Closing line + CLV ────────────────────────────────────────────────────────
def capture_closing_and_clv(gc) -> dict:
    """
    For every tracked bet whose game has tipped and whose close is not yet
    captured: closing line = books-weighted consensus of the LAST Line Log
    snapshot strictly before the OFFICIAL tip; closing price = best price at OUR
    entry line in that snapshot (blank if no book still offers it).

    Full lookback and idempotent: every uncaptured row is re-examined on every
    run, so a missed run is picked up later instead of lost.
    """
    bh = c.open_tab(gc, BET_HISTORY_TAB, BET_HISTORY_HEADER)
    header, rows = c.read_rows(bh)
    if not rows:
        return {"captured": 0, "pending": 0, "no_snapshot": 0}
    ix = {h: i for i, h in enumerate(header)}
    now = c.now_utc()
    due = [r for r in rows if not str(r[ix["Closing Captured"]]).strip()
           and (c.parse_utc(r[ix["Tip UTC"]]) or now) <= now]
    pending = sum(1 for r in rows if not str(r[ix["Closing Captured"]]).strip()) - len(due)
    if not due:
        return {"captured": 0, "pending": pending, "no_snapshot": 0}

    events = {str(r[ix["Event ID"]]) for r in due}
    lh, lrows = c.read_rows(c.open_tab(gc, LINE_LOG_TAB, LINE_LOG_HEADER))
    li = {h: i for i, h in enumerate(lh)}
    quotes = {}   # (event, bet_type, side) -> [(ts, line, price, books)]
    for q in lrows:
        ev = str(q[li["Event ID"]])
        if ev not in events:
            continue
        ts = c.parse_utc(q[li["Snapshot"]])
        if ts is None:
            continue
        quotes.setdefault((ev, str(q[li["Bet Type"]]), str(q[li["Side"]])), []).append(
            (ts, c.num(q[li["Line"]]), c.num(q[li["Best Price"]]), c.num(q[li["Books"]], 1) or 1))

    captured = no_snapshot = 0
    for r in due:
        tip = c.parse_utc(r[ix["Tip UTC"]])
        key = (str(r[ix["Event ID"]]), str(r[ix["Bet Type"]]), str(r[ix["Side"]]))
        pre = [q for q in quotes.get(key, []) if tip is not None and q[0] < tip]
        if not pre:
            no_snapshot += 1
            continue
        last = max(q[0] for q in pre)
        at_close = [q for q in pre if q[0] == last]
        wsum = sum(q[3] for q in at_close if q[1] is not None)
        closing_line = (round(sum(q[1] * q[3] for q in at_close if q[1] is not None) / wsum, 2)
                        if wsum else None)
        entry_line = c.num(r[ix["Entry Line"]])
        same = [q[2] for q in at_close if q[1] is not None and entry_line is not None
                and abs(q[1] - entry_line) < 1e-9 and q[2] is not None]
        closing_price = max(same) if same else None
        r[ix["Closing Line"]] = "" if closing_line is None else closing_line
        r[ix["Closing Price"]] = "" if closing_price is None else closing_price
        r[ix["Closing Captured"]] = c.iso_utc(last)
        direction = _direction(r[ix["Side"]])
        cl = clv_line(direction, entry_line, closing_line)
        cp = clv_price_pct(r[ix["Entry Price"]], closing_price)
        r[ix["CLV Line"]] = "" if cl is None else cl
        r[ix["CLV Price %"]] = "" if cp is None else cp
        captured += 1
    if captured:
        stamp_rows(header, rows)
        c.safe_rewrite(bh, [header] + rows)
        c.pin_formats(bh, header, BET_HISTORY_NUMBERS)
    return {"captured": captured, "pending": pending, "no_snapshot": no_snapshot}


# ── Board ─────────────────────────────────────────────────────────────────────
def rebuild_board(gc) -> int:
    """Tonight's tracked bets (games not yet tipped), strongest first per game.
    A live view only — the permanent record is Bet History."""
    header, rows = c.read_rows(c.open_tab(gc, BET_HISTORY_TAB, BET_HISTORY_HEADER))
    ix = {h: i for i, h in enumerate(header)}
    now = c.now_utc()
    live = []
    for r in rows:
        tip = c.parse_utc(r[ix["Tip UTC"]]) if ix else None
        if tip is None or tip <= now or tip > now + timedelta(hours=20):
            continue
        if str(r[ix["Model"]]) != c.MODEL_COHORT:
            continue                                 # earlier rules stay in Bet History only
        live.append(r)
    live.sort(key=lambda r: (str(r[ix["Tip UTC"]]), -(c.num(r[ix["Entry EV %"]], 0) or 0)))
    grid = [BOARD_HEADER]
    for r in live:
        grid.append([r[ix["Tip (ET)"]], r[ix["Game"]], r[ix["Player"]], r[ix["Bet On"]],
                     r[ix["Entry Price"]], c.book_name(r[ix["Entry Book"]]), r[ix["Entry Stars"]],
                     r[ix["Entry Units"]], r[ix["Entry Model"]], r[ix["Entry Market"]],
                     r[ix["Entry Projection"]], r[ix["Entry EV %"]], r[ix["Entry Minutes"]],
                     r[ix["Entry Status"]], r[ix["Is Primary"]]])
    if len(grid) == 1:
        grid.append(["No tracked bets on games still to tip."] + [""] * (len(BOARD_HEADER) - 1))
    c.safe_rewrite(c.open_tab(gc, BOARD_TAB, BOARD_HEADER), grid)
    return len(live)
