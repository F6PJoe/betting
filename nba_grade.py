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
PERF_HEADER = ["Scope", "Bet Type", "Side", "Stars", "Bets", "Wins", "Losses", "Pushes",
               "Voids", "Win %", "Units Staked", "Units Result", "ROI %",
               "Avg CLV Line", "Avg CLV Price (pts)", "Bets With CLV"]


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
        c.safe_rewrite(ws, [header] + rows)
        c.pin_formats(ws, header, t.BET_HISTORY_NUMBERS)
    return {"graded": graded, "waiting": waiting}


# ── Performance ───────────────────────────────────────────────────────────────
def _agg(rows, ix) -> list:
    w = sum(1 for r in rows if r[ix["Result"]] == "Win")
    l_ = sum(1 for r in rows if r[ix["Result"]] == "Loss")
    p = sum(1 for r in rows if r[ix["Result"]] == "Push")
    v = sum(1 for r in rows if r[ix["Result"]] == "Void")
    staked = sum(c.num(r[ix["Entry Units"]], 0) or 0 for r in rows if r[ix["Result"]] != "Void")
    res = sum(c.num(r[ix["Units Result"]], 0) or 0 for r in rows)
    cl = [x for x in (c.num(r[ix["CLV Line"]]) for r in rows) if x is not None]
    cp = [x for x in (c.num(r[ix["CLV Price %"]]) for r in rows) if x is not None]
    return [len(rows), w, l_, p, v,
            round(w / (w + l_), 4) if w + l_ else "",
            round(staked, 2), round(res, 2), round(res / staked, 4) if staked else "",
            round(sum(cl) / len(cl), 2) if cl else "", round(sum(cp) / len(cp), 2) if cp else "",
            len(cp)]


def rebuild_performance(gc) -> None:
    header, rows = c.read_rows(c.open_tab(gc, t.BET_HISTORY_TAB, t.BET_HISTORY_HEADER))
    ix = {h: i for i, h in enumerate(header)}
    graded = [r for r in rows if str(r[ix["Result"]]).strip() and r[ix["Model"]] == c.MODEL_COHORT]
    for tab, subset in ((PERF_TAB, [r for r in graded if str(r[ix["Is Primary"]]).upper() == "TRUE"]),
                        (PERF_ALL_TAB, graded)):
        side = lambda r: "Over" if str(r[ix["Side"]]).endswith(" Over") else "Under"  # noqa: E731
        grid = [PERF_HEADER, ["TOTAL", "All", "All", "All"] + _agg(subset, ix)]
        for bt in c.PROP_MARKETS.values():
            grid.append(["TOTAL", bt, "All", "All"] + _agg([r for r in subset if r[ix["Bet Type"]] == bt], ix))
        for sd in ("Over", "Under"):
            grid.append(["TOTAL", "All", sd, "All"] + _agg([r for r in subset if side(r) == sd], ix))
        for stars in (3, 4, 5):
            grid.append(["TOTAL", "All", "All", stars] +
                        _agg([r for r in subset if int(c.num(r[ix["Entry Stars"]], 0) or 0) == stars], ix))
        weeks = {}
        for r in subset:
            tip = c.parse_utc(r[ix["Tip UTC"]])
            if tip is None:
                continue
            d = tip.astimezone(c.ET).date()
            weeks.setdefault(d - timedelta(days=d.weekday()), []).append(r)
        for wk in sorted(weeks, reverse=True):
            grid.append([f"Week of {wk:%a %b %d}", "All", "All", "All"] + _agg(weeks[wk], ix))
        ws = c.open_tab(gc, tab, PERF_HEADER)
        c.safe_rewrite(ws, grid)
        c.pin_formats(ws, PERF_HEADER, number_cols=["Units Staked", "Units Result", "Avg CLV Line",
                                                    "Avg CLV Price (pts)"],
                      percent_cols=["Win %", "ROI %"])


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
