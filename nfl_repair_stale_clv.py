"""
nfl_repair_stale_clv.py - blank CLV that was computed against a stale close.

ONE-OFF REPAIR for the 2026-12-19..23 outage, kept in the repo because it is
idempotent and because the incident should be legible later.

WHAT WENT WRONG: the spreadsheet hit its 20,000,000-cell ceiling, every append
died for four days, and Week 16's games were then "closed" against whatever
line had last been captured - up to 50 hours before kickoff. Those rows carry a
CLV number that looks completely valid. The same thing happened at smaller
scale on 2026-11-28 (130 bets, 2-21h old) and was never repaired.

WHAT THIS DOES: for every graded row whose 'Closing Captured' timestamp is more
than CLV_MAX_SNAPSHOT_AGE_MIN before kickoff, blank 'CLV Line' and
'CLV Price %'. It KEEPS Closing Line, Closing Price and Closing Captured - the
record of what was seen stays; only the derived comparison is withdrawn,
because a wrong CLV is worse than a missing one.

Idempotent: rows already blank are left alone, so re-running changes nothing.
Dry run by default; pass --apply to write.
"""

import sys
from datetime import datetime

import nfl_analyze_edges as edges
import nfl_bet_tracking as tracking
from nfl_bet_tracking import CLV_MAX_SNAPSHOT_AGE_MIN


def main() -> int:
    apply = "--apply" in sys.argv
    gc = edges.get_client()
    bh = tracking._tab(gc, tracking.BET_HISTORY_TAB, tracking.BET_HISTORY_HEADER)
    vals = bh.get_all_values()
    header, rows = vals[0], [list(r) for r in vals[1:]]
    ix = {h: i for i, h in enumerate(header)}

    hits, ages = [], []
    for n, r in enumerate(rows):
        if not (str(r[ix["CLV Line"]]).strip()
                or str(r[ix["CLV Price %"]]).strip()):
            continue                                   # already blank
        ko = tracking._parse_utc(r[ix["Kickoff UTC"]])
        cap = tracking._parse_utc(r[ix["Closing Captured"]])
        if ko is None or cap is None:
            continue
        age = (ko - cap).total_seconds() / 60
        if age > CLV_MAX_SNAPSHOT_AGE_MIN:
            hits.append(n)
            ages.append((age, str(r[ix["Game"]]), str(r[ix["Bet Type"]])))

    print(f"Bet History rows            : {len(rows):,}")
    print(f"threshold                   : {CLV_MAX_SNAPSHOT_AGE_MIN} min before kickoff")
    print(f"rows with a STALE CLV number: {len(hits):,}")
    if ages:
        ages.sort(reverse=True)
        print(f"  worst: T-{ages[0][0]:,.0f} min  {ages[0][1]} ({ages[0][2]})")
        print(f"  median of the affected: T-{ages[len(ages) // 2][0]:,.0f} min")
        by_game = {}
        for a, g, _bt in ages:
            by_game[g] = max(by_game.get(g, 0), a)
        print(f"  games affected: {len(by_game)}")
        for g, a in sorted(by_game.items(), key=lambda kv: -kv[1])[:8]:
            print(f"     T-{a:,.0f} min  {g}")

    if not hits:
        print("\nnothing to repair.")
        return 0
    if not apply:
        print("\nDRY RUN - nothing written. Re-run with --apply to blank these.")
        return 0

    for n in hits:
        rows[n][ix["CLV Line"]] = ""
        rows[n][ix["CLV Price %"]] = ""
    # never clear-then-write: safe_rewrite overwrites in place, so a failure
    # mid-write leaves the old contents rather than an empty Bet History.
    tracking.safe_rewrite(bh, [header] + rows)
    tracking._pin_numeric_formats(bh, header, tracking.BET_HISTORY_NUMERIC_COLS)
    print(f"\nblanked CLV on {len(hits):,} row(s). "
          f"Closing Line / Price / Captured kept.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
