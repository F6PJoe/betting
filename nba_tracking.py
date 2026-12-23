"""
nba_tracking.py — Bet History, Line Log, Projection Log, run log, Board, and
closing-line value for the NBA props model. Patterns copied from
nfl_bet_tracking.py (the spec); the NBA-specific differences are noted inline.

  Bet History     permanent record, one row per tracked bet, keyed on
                  EVENT + PLAYER + STAT + SIDE + LINE, and never more than one
                  bet per player-stat per game. Entry values are FROZEN at
                  first qualification and never rewritten — overwriting them
                  is how MLB's CLV silently read zero for its whole existence.
                  The "Now" columns are the opposite: refreshed every pass.
  Opinion Group   EVENT + PLAYER. A player's points, rebounds, assists and threes
                  all ride on the same minutes, so they are one opinion, not four.
                  Is Primary marks his first-posted bet (the strongest, when
                  several post on the same check); win/ROI is judged on
                  primaries only, CLV on every row.
  Line Log        every distinct line, every book's best price at it, for every
                  player-market, on every pass — filter-free, so a bet's line is
                  tracked whether or not anything qualified.
  Projection Log  EVERY player-market priced on every pass, qualified or not —
                  so thresholds can be re-cut on evidence, never on survivors.
  Runs            one row per pass: credits, sample sizes, calibration factors.
  Board           the day's card as a subscriber would see it — posted bets and
                  where each stands now — rebuilt after every pass and every
                  grading round.
"""

import math
from datetime import datetime, timedelta

import gspread

import nba_common as c

# ── When the props passes run ─────────────────────────────────────────────────
# Each pass runs inside a window measured back from the OFFICIAL tip: (first
# moment it may run, last moment it may still run), in minutes before tip. A
# pass whose window has passed is skipped, never run late — a "4-hour" price
# taken at T-2h would quietly mislabel it. (Why these minutes sit clear of
# Joe's update runs: nba_loop.py.)
LOOK_4H_LEAD_MIN = 235
PASS_WINDOWS = {
    "look-4h": (LOOK_4H_LEAD_MIN, 100),
    "entry":   (85, 10),      # after the game's injury report
    "look-30": (25, 12),
    "close":   (7, 0),        # the closing line (CLV) — never posts a bet
}

# ── Public-style running (owner, 2026-12-04) ──────────────────────────────────
# "Run it like we would if it were public facing ... get all the kinks out of
# the way." From the games of PUBLIC_FROM on, the sheet works the way it would
# for subscribers:
#   * bets go on the sheet from 11:20 AM, and the sheet is refreshed through
#     the day: clock-time UPDATES at 11:20 AM, 1:20 PM, 3:20 PM and 5:20 PM,
#     then each game's 4-hour, 85-minute and 25-minute passes;
#   * every one of those can POST a bet, the first time a player-stat
#     qualifies. Once posted it is that game's bet for that stat: never a
#     second line, never the other side — a subscriber who bet at 11:20 holds
#     that bet, so the record must hold it too;
#   * every pass, the close included, refreshes each posted bet's STATUS
#     (still a bet / edge gone / model flipped / injury news) and the best line
#     and price now, so whoever looks later knows whether it is still worth
#     taking at the number on offer;
#   * a bet is graded at its POSTED line and price — what a subscriber who
#     acted on it got.
# Before PUBLIC_FROM (1-4 Dec) only the entry pass posted bets; the look passes
# recorded prices. Those bets are their own cohort (cohort_for).
#
# Update times sit clear of Joe's hourly run (starts :12, lands :13-:14). A
# slot is used only if it ENDS before the game's 4-hour pass opens, so two
# passes never overlap: 11:20 for tips from 4:25 PM, 1:20 from 6:25 PM, 3:20
# from 8:25 PM, 5:20 from 10:25 PM. An afternoon game's first post is its
# 4-hour pass. On December's schedule that is ~6 passes a game: ~24 credits.
PUBLIC_FROM = "2026-12-05"            # Eastern GAME date
UPDATE_SLOTS = (("update 11:20 AM", 11, 20), ("update 1:20 PM", 13, 20),
                ("update 3:20 PM", 15, 20), ("update 5:20 PM", 17, 20))
SLOT_MINUTES = 70                     # a slot may still run up to 70 min late
PASS_NAMES = tuple(name for name, _, _ in UPDATE_SLOTS) + tuple(PASS_WINDOWS)

# Bet History "Model" values. v0 (1 Dec) was the first-night rule, replaced
# before any game tipped; v1 (2-4 Dec) bets were posted only at the 85-minute
# entry pass; c.MODEL_COHORT (v2) bets are posted public-style. Same pricing,
# different moment of posting — a different population, so a separate record.
PRE_PUBLIC_COHORT = "nba-props-v1"
RETIRED_COHORTS = ("nba-props-v0",)


def game_date(tip_utc) -> str:
    return tip_utc.astimezone(c.ET).strftime("%Y-%m-%d")


def public_mode(tip_utc) -> bool:
    return tip_utc is not None and game_date(tip_utc) >= PUBLIC_FROM


def cohort_for(tip_utc) -> str:
    return c.MODEL_COHORT if tip_utc is None or public_mode(tip_utc) else PRE_PUBLIC_COHORT


def pass_windows(tip_utc) -> dict:
    """{pass name: (opens, closes)} for every pass this game gets."""
    w = {name: (tip_utc - timedelta(minutes=start), tip_utc - timedelta(minutes=end))
         for name, (start, end) in PASS_WINDOWS.items()}
    if public_mode(tip_utc):
        tip_et = tip_utc.astimezone(c.ET)
        look_4h = w["look-4h"][0]
        for name, hh, mm in UPDATE_SLOTS:
            opens = tip_et.replace(hour=hh, minute=mm, second=0, microsecond=0)
            closes = opens + timedelta(minutes=SLOT_MINUTES)
            if closes <= look_4h:
                w[name] = (opens, closes)
    return w


def first_pass(tip_utc) -> str:
    w = pass_windows(tip_utc)
    return min(w, key=lambda name: w[name][0])


def posts_bets(pass_name: str, tip_utc) -> bool:
    """Entry always has; from PUBLIC_FROM every pass but the close does."""
    return pass_name == "entry" or (pass_name != "close" and public_mode(tip_utc))


def essential(pass_name: str, tip_utc) -> bool:
    """The passes credit pacing never drops: the game's first post (bets on the
    sheet early), the entry (after the injury report) and the close (CLV)."""
    return pass_name in ("entry", "close") or pass_name == first_pass(tip_utc)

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
    # ── Added 2026-12-04 for public-style running. APPENDED, never inserted:
    # a run still on older code checks only its own leading columns and
    # carries the rest (conform), so nothing shifts under it.
    "Entry Pass",                    # the pass that first posted the bet
    # Refreshed on every pass until tip (the last value is the status at the
    # close): is the bet still worth taking, and at what number now.
    "Status Now", "Line Now", "Price Now", "Book Now", "Stars Now", "Last Check (ET)",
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
    "Line Now": c.FMT_DEC, "Price Now": c.FMT_PRICE, "Stars Now": c.FMT_INT,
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

# What a subscriber would read: the bet as posted, then where it stands now.
BOARD_HEADER = ["Tip (ET)", "Game", "Player", "Bet", "Posted (ET)", "Price", "Book", "Stars",
                "Units", "Status Now", "Line Now", "Price Now", "Book Now", "Checked (ET)",
                "Joe Model", "Market", "Our Number", "EV %", "Minutes", "Primary"]
BOARD_NUMBERS = {"Price": c.FMT_PRICE, "Stars": c.FMT_INT, "Units": c.FMT_DEC,
                 "Line Now": c.FMT_DEC, "Price Now": c.FMT_PRICE, "Joe Model": c.FMT_ONE,
                 "Market": c.FMT_TWO, "Our Number": c.FMT_TWO, "EV %": c.FMT_TWO,
                 "Minutes": c.FMT_ONE}
# The Board is one day's card. Last night's stays up, with results, until 6 AM
# Eastern; then it shows the new day's bets as they are posted.
CARD_SWITCH_HOUR = 6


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


# ── Bet History: post, refresh, close — one read, one rewrite per pass ────────
# Joe's injury codes as a subscriber would read them.
STATUS_WORDS = {"Q": "questionable", "QUESTIONABLE": "questionable", "D": "doubtful",
                "DOUBTFUL": "doubtful", "O": "out", "OUT": "out", "GTD": "a game-time decision"}
# A pricing gate (nba_props.price_event / finish_pricing) seen on a POSTED bet.
GATE_STATUS = {
    "not in Joe's sheet": "Not in Joe's projections",
    "no model value": "No projection now",
    "under 12 projected minutes": "Minutes cut (under 12)",
    "role mismatch (points)": "Role in doubt",
    "role mismatch (stat)": "Role in doubt",
    "no model lean": "Edge gone",
    "Under on a team with a questionable rotation player": "Teammate questionable",
}


def load_bet_history(gc, write: bool = True):
    """(worksheet, header, rows) — read once per pass, never dropping a row.
    write=False (a dry run) reads the tab as it is: open_tab would MIGRATE an
    older header in place, and a dry run must never write (found 4 Dec, when a
    dry run added this file's new columns to the live tab early — harmless only
    because new columns are always appended)."""
    if write:
        ws = c.open_tab(gc, BET_HISTORY_TAB, BET_HISTORY_HEADER)
    else:
        ws = c.spreadsheet(gc, c.NBA_SHEET_ID).worksheet(BET_HISTORY_TAB)
    header, rows = conform(*c.read_rows(ws), BET_HISTORY_HEADER)
    return ws, header, rows


def posted_stats(header: list[str], rows: list[list]) -> set:
    """{(event id, player, stat)} already on the sheet — one bet per player-stat per game."""
    ix = {h: i for i, h in enumerate(header)}
    return {(str(r[ix["Event ID"]]), c.norm_name(r[ix["Player"]]), str(r[ix["Bet Type"]]))
            for r in rows if str(r[ix["Bet Key"]]).strip()}


def status_now(direction: str, it: dict | None, min_stars: int) -> tuple[str, dict]:
    """(status, best offer on OUR side or {}) for a posted bet, from this pass's
    pricing of its player-stat (None = no book lists the prop any more)."""
    if it is None:
        return "Off the board", {}
    reason = str(it.get("reason") or "")
    if reason.startswith("status "):
        code = str(it.get("status") or reason[7:]).strip()
        return f"Player now {STATUS_WORDS.get(code.upper(), code)}", {}
    if reason:
        return GATE_STATUS.get(reason, reason), {}
    b = it.get("best") or {}
    if not b:
        return "Edge gone", {}
    if b.get("direction") != direction:
        return "Model flipped", {}
    return ("Still a bet" if (b.get("stars") or 0) >= min_stars else "Edge gone"), b


def apply_pass(header: list[str], rows: list[list], pass_name: str, candidates: list[dict],
               checked: dict, min_stars: int, close=None, now=None) -> dict:
    """
    The pass's changes to Bet History, made IN PLACE on `rows` (pure — no I/O):

      post     each candidate, strongest first, unless its game has started or
               that player-stat already has a bet on this game (any line, either
               side, any earlier pass). Entry fields are frozen from here on.
      refresh  every bet on a game in `checked` ({event id: {(player, stat):
               priced item}}) that has not tipped: Status Now, the best line /
               price / book on our side now, Stars Now, Last Check. A game whose
               props did not come back is left out of `checked`, so an API blip
               never reads as "Off the board".
      close    (event ids, {player: minutes}) at the close pass: Joe's latest
               projected minutes, once — the "lineup changed after entry" flag.
    """
    ix = {h: i for i, h in enumerate(header)}
    now = now or c.now_utc()
    local = now.astimezone(c.ET)
    stamp = c.fmt_et(now)
    keys = {str(r[ix["Bet Key"]]) for r in rows if str(r[ix["Bet Key"]]).strip()}
    posted = posted_stats(header, rows)
    groups = {str(r[ix["Opinion Group"]]) for r in rows if str(r[ix["Opinion Group"]]).strip()}
    added, already, skipped_started, new_keys = 0, 0, 0, set()
    added_by_event = {}
    # Strongest first, so a game's first-posted bet for a player is his best one.
    for cand in sorted(candidates, key=lambda x: -(c.num(x.get("ev_pct"), 0) or 0)):
        key = bet_key(cand["event_id"], cand["player"], cand["bet_type"], cand["direction"],
                      cand["line"])
        stat = (str(cand["event_id"]), c.norm_name(cand["player"]), cand["bet_type"])
        if key in keys or stat in posted:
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
        put("Model", cohort_for(tip))
        put("Entry Date", local.strftime("%Y-%m-%d"))
        put("Entry Run", local.strftime("%H:%M"))
        put("Entry Pass", pass_name)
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
        # Just posted: it qualified on this very check.
        put("Status Now", "Still a bet")
        put("Line Now", new[ix["Entry Line"]])
        put("Price Now", new[ix["Entry Price"]])
        put("Book Now", new[ix["Entry Book"]])
        put("Stars Now", new[ix["Entry Stars"]])
        put("Last Check (ET)", stamp)
        rows.append(new)
        keys.add(key)
        new_keys.add(key)
        posted.add(stat)
        added += 1
        added_by_event[str(cand["event_id"])] = added_by_event.get(str(cand["event_id"]), 0) + 1

    refreshed = 0
    for r in rows:
        ev = str(r[ix["Event ID"]])
        if ev not in checked or str(r[ix["Bet Key"]]) in new_keys:
            continue
        tip = c.parse_utc(r[ix["Tip UTC"]])
        if tip is None or tip <= now:
            continue
        it = checked[ev].get((c.norm_name(r[ix["Player"]]), str(r[ix["Bet Type"]])))
        status, b = status_now(_direction(r[ix["Side"]]), it, min_stars)
        line = b.get("line") if b else (it or {}).get("consensus_line")
        r[ix["Status Now"]] = status
        r[ix["Line Now"]] = "" if line is None else line
        r[ix["Price Now"]] = b.get("price", "") if b else ""
        r[ix["Book Now"]] = c.book_name(b.get("book", "")) if b else ""
        r[ix["Stars Now"]] = b.get("stars", "") if b else ""
        r[ix["Last Check (ET)"]] = stamp
        refreshed += 1

    closed = 0
    if close:
        events, minutes = close
        for r in rows:
            if str(r[ix["Event ID"]]) not in events or str(r[ix["Close Minutes"]]).strip():
                continue
            m = minutes.get(c.norm_name(r[ix["Player"]]))
            if m is not None:
                r[ix["Close Minutes"]] = m
                closed += 1

    if added:
        # Readable book names on older rows too (they were written as API keys).
        for r in rows:
            r[ix["Entry Book"]] = c.book_name(r[ix["Entry Book"]])
    rows.sort(key=lambda r: (str(r[ix["Entry Date"]]), str(r[ix["Tip UTC"]]),
                             str(r[ix["Entry Run"]])), reverse=True)
    return {"added": added, "already": already, "skipped_started": skipped_started,
            "refreshed": refreshed, "closed": closed, "added_by_event": added_by_event,
            "total": len(rows)}


def record_pass(gc, pass_name: str, candidates: list[dict], checked: dict, min_stars: int,
                close=None, bh=None) -> dict:
    """Read Bet History (or use the pass's earlier read, `bh`), apply_pass, and
    write it back ONCE. Never clear-then-write: safe_rewrite. Returns
    apply_pass's counts plus 'table' (header, rows) for the Board."""
    ws, header, rows = bh or load_bet_history(gc)
    res = apply_pass(header, rows, pass_name, candidates, checked, min_stars, close)
    if res["added"] or res["refreshed"] or res["closed"]:
        stamp_rows(header, rows)
        c.safe_rewrite(ws, [header] + rows)          # never clear-then-write
        c.pin_formats(ws, header, BET_HISTORY_NUMBERS)
    if res["skipped_started"]:
        print(f"  [guard] skipped {res['skipped_started']} new bet(s) on games already tipped off")
    res["table"] = (header, rows)
    return res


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


def projection_columns(ws, names: tuple, rows_back: int) -> list[dict]:
    """Only the named Projection Log columns, for the last `rows_back` rows, as
    {column: value} dicts. Public-style running logs ~3,000 rows a game day,
    so a week of WHOLE rows would be ~650,000 cells on every pass; five columns
    of the same rows are a sixth of that."""
    n = ws.row_count
    start = max(2, n - rows_back)
    letters = []
    for name in names:
        a1 = gspread.utils.rowcol_to_a1(1, PROJECTION_LOG_HEADER.index(name) + 1)
        letters.append("".join(ch for ch in a1 if ch.isalpha()))
    got = ws.batch_get([f"{col}{start}:{col}{n}" for col in letters], major_dimension="COLUMNS",
                       value_render_option="UNFORMATTED_VALUE")
    # Each column comes back as [[v, v, ...]] with only TRAILING blanks trimmed,
    # so padding at the end keeps every column aligned row for row.
    cols = [list(vr[0]) if vr else [] for vr in got]
    length = max((len(x) for x in cols), default=0)
    cols = [x + [""] * (length - len(x)) for x in cols]
    return [dict(zip(names, vals)) for vals in zip(*cols)]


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
# A close taken hours before tip is not a close. When every book pulls a player
# during the day, the last line we ever saw can be the very one we bet, so CLV
# came out as exactly 0 — "the market did not move" — when the truth is that
# there was no market left to compare with. Found 2026-12-23: 6 of 542 bets,
# their last line 4 to 10.7 hours before tip (NFL had 760; its guard is d84582b).
#
# 120 MINUTES, the same rule as NFL: it keeps the 85-minute check, which reads
# after the day's injury report, and drops the ~4-hour check and the clock-time
# updates before it. The Closing Line is still recorded; only the CLV is withheld.
CLV_MAX_SNAPSHOT_AGE_MIN = 120


def blank_stale_clv(rows: list[list], ix: dict) -> int:
    """Blank the CLV of every bet whose closing line is older than the limit.
    Idempotent, so it also cleans rows written before the rule existed."""
    blanked = 0
    for r in rows:
        captured, tip = c.parse_utc(r[ix["Closing Captured"]]), c.parse_utc(r[ix["Tip UTC"]])
        if captured is None or tip is None:
            continue
        if tip - captured <= timedelta(minutes=CLV_MAX_SNAPSHOT_AGE_MIN):
            continue
        if any(str(r[ix[col]]).strip() for col in ("CLV Line", "CLV Price %")):
            r[ix["CLV Line"]] = r[ix["CLV Price %"]] = ""
            blanked += 1
    return blanked


def _save_bet_history(ws, header: list[str], rows: list[list]) -> None:
    stamp_rows(header, rows)
    c.safe_rewrite(ws, [header] + rows)
    c.pin_formats(ws, header, BET_HISTORY_NUMBERS)


def capture_closing_and_clv(gc) -> dict:
    """
    For every tracked bet whose game has tipped and whose close is not yet
    captured: closing line = books-weighted consensus of the LAST Line Log
    snapshot strictly before the OFFICIAL tip; closing price = best price at OUR
    entry line in that snapshot (blank if no book still offers it). CLV is left
    blank when that snapshot is too old to count as a close (blank_stale_clv).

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
        if blank_stale_clv(rows, ix):                     # rows from before the rule
            _save_bet_history(bh, header, rows)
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
    if blank_stale_clv(rows, ix) or captured:
        _save_bet_history(bh, header, rows)
    return {"captured": captured, "pending": pending, "no_snapshot": no_snapshot}


# ── Board ─────────────────────────────────────────────────────────────────────
RESULT_WORDS = {"Win": "Won", "Loss": "Lost", "Push": "Push", "Void": "Void (did not play)"}


def _clock(value) -> str:
    """'7:05 PM' from a 'YYYY-MM-DD hh:mm AM' stamp or an 'HH:MM' entry run."""
    s = str(value or "").strip()
    for fmt in ("%Y-%m-%d %I:%M %p", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).strftime("%I:%M %p").lstrip("0")
        except ValueError:
            continue
    return s


def board_grid(header: list[str], rows: list[list], now=None) -> tuple[list[list], int]:
    """(grid, bets shown) — one day's card, as a subscriber would read it:
    every bet on that day's games, when it was posted and at what number, and
    where it stands now: its status before tip, "In play", then the result.
    Pure — no I/O."""
    ix = {h: i for i, h in enumerate(header)}
    now = now or c.now_utc()
    card = (now.astimezone(c.ET) - timedelta(hours=CARD_SWITCH_HOUR)).date()
    live = []
    for r in rows:
        tip = c.parse_utc(r[ix["Tip UTC"]]) if ix else None
        if tip is None or tip.astimezone(c.ET).date() != card:
            continue
        if str(r[ix["Model"]]) in RETIRED_COHORTS:
            continue
        live.append((tip, r))
    live.sort(key=lambda x: (x[0], -(c.num(x[1][ix["Entry EV %"]], 0) or 0)))
    grid = [BOARD_HEADER]
    for tip, r in live:
        result = str(r[ix["Result"]]).strip()
        if result:
            units = c.num(r[ix["Units Result"]])
            status = RESULT_WORDS.get(result, result) + (
                f" {units:+.2f}u" if units is not None and result in ("Win", "Loss") else "")
        elif tip <= now:
            status = "In play"
        else:
            status = str(r[ix["Status Now"]]).strip() or "Posted"
        grid.append([
            r[ix["Tip (ET)"]], r[ix["Game"]], r[ix["Player"]], r[ix["Bet On"]],
            _clock(r[ix["Entry Run"]]), r[ix["Entry Price"]], c.book_name(r[ix["Entry Book"]]),
            r[ix["Entry Stars"]], r[ix["Entry Units"]], status,
            r[ix["Line Now"]], r[ix["Price Now"]], r[ix["Book Now"]], _clock(r[ix["Last Check (ET)"]]),
            r[ix["Entry Model"]], r[ix["Entry Market"]], r[ix["Entry Projection"]],
            r[ix["Entry EV %"]], r[ix["Entry Minutes"]], r[ix["Is Primary"]]])
    if len(grid) == 1:
        when = ("checks run from 11:20 AM Eastern (from 4 hours before an earlier tip) and bets "
                "post as they qualify" if card.strftime("%Y-%m-%d") >= PUBLIC_FROM
                else "bets are posted 85 minutes before each tip")
        grid.append([f"No bets on the card yet for {card:%a %b %d} — {when}."]
                    + [""] * (len(BOARD_HEADER) - 1))
    return grid, len(live)


def rebuild_board(gc, table=None) -> int:
    """Rewrite the Board from Bet History (`table` = a pass's (header, rows),
    saving a read). A live view only — the permanent record is Bet History."""
    header, rows = table or c.read_rows(c.open_tab(gc, BET_HISTORY_TAB, BET_HISTORY_HEADER))
    if header and header != BET_HISTORY_HEADER:
        header, rows = conform(header, rows, BET_HISTORY_HEADER)
    grid, n = board_grid(header, rows)
    ws = c.open_tab(gc, BOARD_TAB, BOARD_HEADER)
    c.safe_rewrite(ws, grid)
    c.pin_formats(ws, BOARD_HEADER, BOARD_NUMBERS)
    return n
