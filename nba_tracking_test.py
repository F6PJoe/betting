"""
Offline tests for the closing-line rule in nba_tracking: a "close" taken more
than CLV_MAX_SNAPSHOT_AGE_MIN before tip is recorded, but never scored as CLV.

    python nba_tracking_test.py

No network: the sheet is a plain dict of tabs.
"""
from datetime import datetime, timedelta, timezone

import nba_common as c
import nba_tracking as t

TIP = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)          # long past
IX = {h: i for i, h in enumerate(t.BET_HISTORY_HEADER)}
LX = {h: i for i, h in enumerate(t.LINE_LOG_HEADER)}


def bet(player="A Player", line=4.5, price=-110, tip=TIP, **over):
    r = [""] * len(t.BET_HISTORY_HEADER)
    for k, v in {"Bet Key": f"ev|{player}", "Event ID": "ev", "Tip UTC": c.iso_utc(tip), "Player": player,
                 "Bet Type": "Rebounds", "Side": f"{player} Under", "Entry Line": line,
                 "Entry Price": price, **over}.items():
        r[IX[k]] = v
    return r


def quote(minutes_before, player="A Player", line=4.5, price=-110, books=5, tip=TIP):
    r = [""] * len(t.LINE_LOG_HEADER)
    for k, v in {"Snapshot": c.iso_utc(tip - timedelta(minutes=minutes_before)), "Event ID": "ev",
                 "Player": player, "Bet Type": "Rebounds", "Side": f"{player} Under", "Line": line,
                 "Best Price": price, "Books": books}.items():
        r[LX[k]] = v
    return r


def run(bets, quotes):
    """capture_closing_and_clv against fake tabs -> (result, saved rows or None)."""
    tabs = {t.BET_HISTORY_TAB: (list(t.BET_HISTORY_HEADER), [list(b) for b in bets]),
            t.LINE_LOG_TAB: (list(t.LINE_LOG_HEADER), quotes)}
    saved = []
    real = c.open_tab, c.read_rows, c.safe_rewrite, c.pin_formats
    c.open_tab = lambda gc, name, header, *a: name
    c.read_rows = lambda ws: tabs[ws]
    c.safe_rewrite = lambda ws, grid: saved.append((ws, grid))
    c.pin_formats = lambda *a, **k: None
    try:
        out = t.capture_closing_and_clv(None)
    finally:
        c.open_tab, c.read_rows, c.safe_rewrite, c.pin_formats = real
    assert len(saved) <= 1 and all(ws == t.BET_HISTORY_TAB for ws, _ in saved)
    return out, (saved[0][1][1:] if saved else None)


def cell(r, k):
    return r[IX[k]]


def test_normal_close_is_scored():
    out, rows = run([bet()], [quote(640), quote(7, line=3.5), quote(7, line=4.5, price=-130, books=1)])
    assert out["captured"] == 1
    r = rows[0]
    assert cell(r, "Closing Captured") == c.iso_utc(TIP - timedelta(minutes=7))
    assert cell(r, "CLV Line") > 0 and cell(r, "CLV Price %") > 0


def test_pulled_player_is_recorded_but_not_scored():
    # Posted at 11:20 AM, then every book pulled him: the only line is ours.
    out, rows = run([bet()], [quote(640)])
    r = rows[0]
    assert out["captured"] == 1                                   # not retried for ever
    assert cell(r, "Closing Line") == 4.5 and cell(r, "Closing Price") == -110
    assert cell(r, "Closing Captured") == c.iso_utc(TIP - timedelta(minutes=640))
    assert cell(r, "CLV Line") == "" and cell(r, "CLV Price %") == ""


def test_85_minute_check_still_counts_and_the_4_hour_one_does_not():
    _, kept = run([bet()], [quote(85, line=3.5)])
    assert cell(kept[0], "CLV Line") == 1.0
    _, cut = run([bet()], [quote(235, line=3.5)])
    assert cell(cut[0], "CLV Line") == ""


def test_limit_is_inclusive():
    assert cell(run([bet()], [quote(120, line=3.5)])[1][0], "CLV Line") == 1.0
    assert cell(run([bet()], [quote(121, line=3.5)])[1][0], "CLV Line") == ""


def test_old_rows_are_cleaned_once_even_when_nothing_is_due():
    done = {"Closing Line": 4.5, "Closing Price": -110, "CLV Line": 0, "CLV Price %": 0}
    stale = bet("Stale", **done, **{"Closing Captured": c.iso_utc(TIP - timedelta(minutes=640))})
    good = bet("Good", **done, **{"Closing Captured": c.iso_utc(TIP - timedelta(minutes=7))})
    out, rows = run([stale, good], [])
    assert out["captured"] == 0 and rows is not None
    assert cell(rows[0], "CLV Line") == "" and cell(rows[0], "CLV Price %") == ""
    assert cell(rows[0], "Closing Line") == 4.5                   # the record stays
    assert cell(rows[1], "CLV Line") == 0 and cell(rows[1], "CLV Price %") == 0
    assert run(rows, [])[1] is None                               # second run writes nothing


def test_bets_not_yet_tipped_are_left_alone():
    later = c.now_utc() + timedelta(hours=5)
    out, rows = run([bet(tip=later)], [quote(640, tip=later)])
    assert out == {"captured": 0, "pending": 1, "no_snapshot": 0} and rows is None


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"{len(tests)} passed")
