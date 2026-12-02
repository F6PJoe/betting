"""
nba_grade.py — grade NBA prop bets from ESPN box scores and rebuild the
Performance tabs.

FULL LOOKBACK, IDEMPOTENT: every run re-examines every ungraded row whose game
has tipped, so a missed or crashed run is picked up later — never one-shot
(the one-shot assumption is what left 1,033 MLB rows ungraded forever).

Rules (the books' own): a player who does not play is VOID (stake returned);
otherwise Over wins above the line, Under below, and a whole-number line can
push. A game is graded only once ESPN marks it completed.

    python nba_grade.py            # grade + rebuild Performance
"""

import sys
from datetime import timedelta

import requests

import nba_common as c
import nba_tracking as t

ESPN_SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
UA = {"User-Agent": "Mozilla/5.0 (compatible; nba-model)"}
STAT_KEY = {"Points": "points", "Rebounds": "rebounds", "Assists": "assists",
            "Threes": "threePointFieldGoalsMade-threePointFieldGoalsAttempted"}

PERF_TAB = "Performance"
PERF_ALL_TAB = "Performance (All Lines)"
# Same columns as NFL's Performance tab, plus Voids (players who sat — common
# in the NBA, and a void returns the stake, so it is neither a win nor a loss).
PERF_HEADER = ["Scope", "Bet Type", "Stars", "Bets", "Wins", "Losses", "Pushes", "Voids",
               "Win %", "Units Staked", "Units Result", "ROI %",
               "Avg CLV Line (pts)", "Avg CLV Price %"]
PERF_NUM_COLS = ["Units Staked", "Units Result", "Avg CLV Line (pts)"]
PERF_PCT_COLS = ["Win %", "ROI %", "Avg CLV Price %"]
STAR_LEVELS = (3, 4, 5)


def box_score(espn_id: str) -> dict | None:
    """{'completed': bool, 'players': {(norm_name, team): {...}}} or None."""
    r = requests.get(ESPN_SUMMARY, params={"event": espn_id}, headers=UA, timeout=20)
    if r.status_code != 200:
        return None
    s = r.json()
    comp = ((s.get("header") or {}).get("competitions") or [{}])[0]
    st = ((comp.get("status") or {}).get("type") or {})
    out = {"completed": bool(st.get("completed")), "players": {}, "teams": set()}
    for team_block in (s.get("boxscore") or {}).get("players", []):
        team = c.team_code(team_block.get("team", {}).get("displayName")) or \
            c.team_code(team_block.get("team", {}).get("abbreviation"))
        if not team:
            continue
        out["teams"].add(team)
        for stat_block in team_block.get("statistics", []):
            keys = stat_block.get("keys", [])
            for a in stat_block.get("athletes", []):
                name = (a.get("athlete") or {}).get("displayName", "")
                vals = dict(zip(keys, a.get("stats") or []))
                mins = c.num(vals.get("minutes"))
                rec = {"dnp": bool(a.get("didNotPlay")) or not a.get("stats") or (mins or 0) <= 0,
                       "minutes": mins}
                for bet_type, k in STAT_KEY.items():
                    v = vals.get(k)
                    rec[bet_type] = c.num(str(v).split("-")[0]) if v not in (None, "") else None
                out["players"][(c.norm_name(name), team)] = rec
    return out


def grade_bet_history(gc) -> dict:
    ws = c.open_tab(gc, t.BET_HISTORY_TAB, t.BET_HISTORY_HEADER)
    header, rows = c.read_rows(ws)
    ix = {h: i for i, h in enumerate(header)}
    now = c.now_utc()
    todo = [r for r in rows if not str(r[ix["Graded"]]).strip()
            and (c.parse_utc(r[ix["Tip UTC"]]) or now) + timedelta(hours=2) <= now]
    if not todo:
        return {"graded": 0, "waiting": 0}
    boxes, graded, waiting = {}, 0, 0
    for r in todo:
        eid = str(r[ix["ESPN ID"]]).strip()
        if not eid:
            waiting += 1
            continue
        if eid not in boxes:
            try:
                boxes[eid] = box_score(eid)
            except Exception as e:                       # noqa: BLE001
                print(f"  [grade] ESPN {eid}: {type(e).__name__}: {e}")
                boxes[eid] = None
        box = boxes[eid]
        if not box or not box["completed"]:
            waiting += 1
            continue
        team = c.team_code(r[ix["Team"]])
        rec = box["players"].get((c.norm_name(r[ix["Player"]]), team))
        bet_type, line = str(r[ix["Bet Type"]]), c.num(r[ix["Entry Line"]])
        units, price = c.num(r[ix["Entry Units"]], 0) or 0, r[ix["Entry Price"]]
        direction = "Over" if str(r[ix["Side"]]).endswith(" Over") else "Under"
        if rec is None:
            if team in box["teams"]:
                result, actual, mins = "Void", "", ""         # not in the box: did not dress
            else:
                waiting += 1
                continue
        elif rec["dnp"]:
            result, actual, mins = "Void", "", 0
        else:
            actual, mins = rec.get(bet_type), rec.get("minutes")
            if actual is None or line is None:
                waiting += 1
                continue
            if actual == line:
                result = "Push"
            elif (actual > line) == (direction == "Over"):
                result = "Win"
            else:
                result = "Loss"
        ppu = c.profit_per_unit(price) or 0
        r[ix["Actual"]] = actual
        r[ix["Minutes Played"]] = "" if mins is None else mins
        r[ix["Result"]] = result
        r[ix["Units Result"]] = round(units * ppu, 4) if result == "Win" else (
            -units if result == "Loss" else 0)
        r[ix["Graded"]] = c.iso_utc(now)
        graded += 1
    if graded:
        t.stamp_rows(header, rows)
        c.safe_rewrite(ws, [header] + rows)
        c.pin_formats(ws, header, t.BET_HISTORY_NUMBERS)
    return {"graded": graded, "waiting": waiting}


# ── Performance ───────────────────────────────────────────────────────────────
# Layout set by the owner 2026-12-01 (two rounds):
#
#   TOTAL (yellow, bold, ROW 2)    "simply shows total bets, wins, losses,
#                                  units won/lost" — the first thing you see
#   each stat x 3/4/5 stars        NFL-style; these rows add up to the TOTAL
#   OVERS by star level + total    "the overs and the unders separated and by
#   UNDERS by star level + total    star level as well"
#   each star level, all stats     kept from the first layout (owner liked it)
#   BY WEEK, newest first          (Primary tab only)
#   BY DAY, newest first           "underneath it all ... day by day" (Primary)
#
# Every row with bets is shaded green when up units, red when down. Only the
# stat x star block adds up to the TOTAL; every other section is the same bets
# cut another way, so summing the Units column down the whole tab double-counts
# (the trap NFL's owner hit on 2026-09-21) — each section's label says so.
def _stats(rows, ix) -> dict:
    s = {"w": 0, "l": 0, "p": 0, "v": 0, "staked": 0.0, "res": 0.0, "cl": [], "cp": []}
    for r in rows:
        result = str(r[ix["Result"]])
        s["w"] += result == "Win"
        s["l"] += result == "Loss"
        s["p"] += result == "Push"
        s["v"] += result == "Void"
        # Staked = DECIDED bets only: a push or void returns the stake, and
        # counting it would quietly understate ROI (NFL hit exactly this).
        if result in ("Win", "Loss"):
            s["staked"] += c.num(r[ix["Entry Units"]], 0) or 0
        s["res"] += c.num(r[ix["Units Result"]], 0) or 0
        for col, key in (("CLV Line", "cl"), ("CLV Price %", "cp")):
            v = c.num(r[ix[col]])
            if v is not None:
                s[key].append(v)
    return s


def _row(scope, label, stars, s) -> list:
    decided = s["w"] + s["l"]
    return [scope, label, stars, decided + s["p"], s["w"], s["l"], s["p"], s["v"],
            round(s["w"] / decided, 4) if decided else "",
            round(s["staked"], 2), round(s["res"], 3),
            round(s["res"] / s["staked"], 4) if s["staked"] else "",
            # CLV is a per-bet rate: averaged, never summed.
            round(sum(s["cl"]) / len(s["cl"]), 3) if s["cl"] else "",
            # Bet History stores price CLV in percentage POINTS (0.72 = 0.72%),
            # so /100 for a percent-formatted cell.
            round(sum(s["cp"]) / len(s["cp"]) / 100, 4) if s["cp"] else ""]


def _banner(s) -> str:
    decided = s["w"] + s["l"]
    if not decided or not s["staked"]:
        return "no graded bets yet"
    txt = (f"{s['w']}-{s['l']} ({s['w'] / decided * 100:.1f}%) · {s['res']:+.2f} units on "
           f"{s['staked']:.1f} staked · ROI {s['res'] / s['staked'] * 100:+.1f}%")
    if s["cl"]:
        txt += f" · avg CLV line {sum(s['cl']) / len(s['cl']):+.2f}"
    if s["cp"]:
        txt += f" · avg CLV price {sum(s['cp']) / len(s['cp']):+.2f} pts"
    if s["v"]:
        txt += f" · {s['v']} void (player sat)"
    return txt


def _highlight_total_row(ws, row_idx: int) -> None:
    """Bold + yellow on the TOTAL row by CODE (the row moves as weeks are added,
    so hand formatting drifts — NFL's lesson). Everything else reset to plain."""
    ncols = len(PERF_HEADER)
    reqs = [
        {"repeatCell": {
            "range": {"sheetId": ws.id, "startRowIndex": 1, "startColumnIndex": 0,
                      "endColumnIndex": ncols},
            "cell": {"userEnteredFormat": {"backgroundColor": {"red": 1, "green": 1, "blue": 1},
                                           "textFormat": {"bold": False}}},
            "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat.bold"}},
        {"repeatCell": {
            "range": {"sheetId": ws.id, "startRowIndex": row_idx, "endRowIndex": row_idx + 1,
                      "startColumnIndex": 0, "endColumnIndex": ncols},
            "cell": {"userEnteredFormat": {"backgroundColor": {"red": 1, "green": 1, "blue": 0},
                                           "textFormat": {"bold": True}}},
            "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat.bold"}},
    ]
    try:
        ws.spreadsheet.batch_update({"requests": reqs})
    except Exception as e:                               # noqa: BLE001
        print(f"  [warn] could not highlight the TOTAL row: {e}")


def _conditional_fill(ws) -> None:
    """Green when a row is up units, red when down — real conditional-format
    rules keyed on each row's own content, so they follow rows wherever they
    land (the daily section gains a row every game day). Applies to every data
    row with bets except the yellow TOTAL; section labels have a blank column A.
    Old rules are deleted first (adding appends, so they would stack)."""
    units = chr(ord("A") + PERF_HEADER.index("Units Result"))
    bets = chr(ord("A") + PERF_HEADER.index("Bets"))
    rng = {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": max(ws.row_count, 200),
           "startColumnIndex": 0, "endColumnIndex": len(PERF_HEADER)}
    base = f'$A2<>"",$A2<>"TOTAL",N(${bets}2)>0'
    try:
        meta = ws.spreadsheet.fetch_sheet_metadata()
        existing = next((len(s.get("conditionalFormats", [])) for s in meta.get("sheets", [])
                         if s["properties"]["sheetId"] == ws.id), 0)
        reqs = [{"deleteConditionalFormatRule": {"sheetId": ws.id, "index": i}}
                for i in reversed(range(existing))]
        for formula, colour in ((f'=AND({base},N(${units}2)>0)', {"red": 0.851, "green": 0.918, "blue": 0.827}),
                                (f'=AND({base},N(${units}2)<0)', {"red": 0.957, "green": 0.800, "blue": 0.800})):
            reqs.append({"addConditionalFormatRule": {"index": 0, "rule": {
                "ranges": [rng],
                "booleanRule": {"condition": {"type": "CUSTOM_FORMULA",
                                              "values": [{"userEnteredValue": formula}]},
                                "format": {"backgroundColor": colour}}}}})
        ws.spreadsheet.batch_update({"requests": reqs})
    except Exception as e:                               # noqa: BLE001
        print(f"  [warn] could not set conditional formatting: {e}")


def build_performance_grid(rows: list[list], ix: dict, scope: str, note: str,
                           weekly: bool) -> tuple[list[list], int]:
    """(grid, row index of the yellow TOTAL row) for one scope."""
    pad = [""] * (len(PERF_HEADER) - 2)

    def stars(r):
        return int(c.num(r[ix["Entry Stars"]], 0) or 0)

    def side(r):
        return "Over" if str(r[ix["Side"]]).endswith(" Over") else "Under"

    # Row 2: the simple combined total — bets, wins, losses, units won/lost.
    total_at = 1
    grid = [PERF_HEADER, _row("TOTAL", "all bets", "all", _stats(rows, ix)),
            ["", f"{note}  Summary: {_banner(_stats(rows, ix))}"] + pad]

    grid.append(["", "BY STAT AND STAR LEVEL — these rows add up to the TOTAL at the top"] + pad)
    for bt in c.PROP_MARKETS.values():
        for s in STAR_LEVELS:
            grid.append(_row(scope, bt, s, _stats(
                [r for r in rows if r[ix["Bet Type"]] == bt and stars(r) == s], ix)))

    for sd in ("Over", "Under"):
        grid.append(["", f"{sd.upper()}S BY STAR LEVEL — the same bets, cut by side"] + pad)
        mine = [r for r in rows if side(r) == sd]
        for s in STAR_LEVELS:
            grid.append(_row(scope, f"all stats, {sd}s", s,
                             _stats([r for r in mine if stars(r) == s], ix)))
        grid.append(_row(scope, f"all stats, {sd}s", "all", _stats(mine, ix)))

    grid.append(["", "EACH STAR LEVEL, ALL STATS COMBINED — the same bets, cut by stars"] + pad)
    for s in STAR_LEVELS:
        grid.append(_row(scope, "all stats", s, _stats([r for r in rows if stars(r) == s], ix)))

    if weekly:
        days = {}
        for r in rows:
            tip = c.parse_utc(r[ix["Tip UTC"]])
            if tip is not None:
                days.setdefault(tip.astimezone(c.ET).date(), []).append(r)
        if days:
            weeks = {}
            for d, rs in days.items():
                weeks.setdefault(d - timedelta(days=d.weekday()), []).extend(rs)
            grid.append(["", "BY WEEK — Monday to Sunday by the game's Eastern date, "
                             "most recent first"] + pad)
            for wk in sorted(weeks, reverse=True):
                grid.append(_row(f"Week of {wk:%a %b %d}", "all bets", "all", _stats(weeks[wk], ix)))
            grid.append(["", "BY DAY — every bet that day combined, by the game's Eastern "
                             "date, most recent first"] + pad)
            for d in sorted(days, reverse=True):
                grid.append(_row(f"{d:%a %b %d}", "all bets", "all", _stats(days[d], ix)))
    return grid, total_at


RETIRED_COHORT = "nba-props-v0"


FIRST_NIGHT = "1 Dec old rule"


def retired_block(rows: list[list], ix: dict, counted_note: str) -> list[list]:
    """The first-night bets (1 Dec, 6:32 PM pass) came from an EV >= 4% rule
    that bet ~13 props a game and was tightened before any game tipped. They
    are NOT the trial record, but they were graded and the owner went looking
    for them (2 Dec), so they are shown here, below everything. Labelled in
    plain words: "Retired v0" read as if something had broken."""
    if not rows:
        return []
    pad = [""] * (len(PERF_HEADER) - 2)
    side = lambda r: "Over" if str(r[ix["Side"]]).endswith(" Over") else "Under"  # noqa: E731
    out = [["", "FIRST NIGHT, 1 Dec — bets from the first, looser version of the rule (about 13 a "
                "game; tightened before tip-off). Graded and shown here, but NOT counted in any "
                f"total above. {counted_note}"] + pad,
           _row(FIRST_NIGHT, "all bets", "all", _stats(rows, ix))]
    for bt in c.PROP_MARKETS.values():
        out.append(_row(FIRST_NIGHT, bt, "all", _stats([r for r in rows if r[ix["Bet Type"]] == bt], ix)))
    for sd in ("Over", "Under"):
        out.append(_row(FIRST_NIGHT, f"all stats, {sd}s", "all",
                        _stats([r for r in rows if side(r) == sd], ix)))
    return out


def rebuild_performance(gc) -> None:
    header, rows = c.read_rows(c.open_tab(gc, t.BET_HISTORY_TAB, t.BET_HISTORY_HEADER))
    ix = {h: i for i, h in enumerate(header)}
    # Current model only: the first-night "nba-props-v0" bets came from a rule
    # replaced before any game tipped. They stay in Bet History, graded, and get
    # their own labelled block at the bottom (retired_block).
    graded = [r for r in rows if str(r[ix["Result"]]).strip() and r[ix["Model"]] == c.MODEL_COHORT]
    primary = [r for r in graded if str(r[ix["Is Primary"]]).upper() == "TRUE"]
    retired = [r for r in rows if str(r[ix["Result"]]).strip() and r[ix["Model"]] == RETIRED_COHORT]
    retired_primary = [r for r in retired if str(r[ix["Is Primary"]]).upper() == "TRUE"]
    stamp = c.fmt_et(c.now_utc())
    # The two tabs count differently, and saying so ON the tab is the point:
    # the owner saw 35 here after being told 51 (2 Dec) — both right, unexplained.
    for tab, scope, subset, note, weekly, old, old_note in (
        (PERF_TAB, "Primary", primary,
         f"Updated {stamp} ET. COUNTS ONE BET PER PLAYER PER GAME — {len(primary)} counted of "
         f"{len(graded)} graded (a player's points, rebounds, assists and threes ride on the "
         f"same minutes, so they are one opinion). Every bet is on 'Performance (All Lines)'.",
         True, retired_primary,
         f"{len(retired_primary)} counted here (one per player per game) of {len(retired)}; "
         f"all {len(retired)} are on 'Performance (All Lines)'."),
        (PERF_ALL_TAB, "All Lines", graded,
         f"Updated {stamp} ET. EVERY BET — {len(graded)} graded, including each one counted on "
         f"the Performance tab. Use it to see every bet; the Performance tab is the record.",
         False, retired, f"All {len(retired)} first-night bets."),
    ):
        grid, total_at = build_performance_grid(subset, ix, scope, note, weekly)
        grid += retired_block(old, ix, old_note)
        ws = c.open_tab(gc, tab, PERF_HEADER)
        c.safe_rewrite(ws, grid)                     # never clear-then-write
        c.pin_formats(ws, PERF_HEADER, PERF_NUM_COLS, PERF_PCT_COLS,
                      number_pattern="0.00", percent_pattern="0.00%")
        _highlight_total_row(ws, total_at)
        _conditional_fill(ws)


def main() -> int:
    gc = c.get_client()
    cap = t.capture_closing_and_clv(gc)
    print(f"closing lines: {cap}")
    g = grade_bet_history(gc)
    print(f"grading: {g}")
    rebuild_performance(gc)
    print("Performance tabs rebuilt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
