"""
nfl_check_snapshot_coverage.py — prove the snapshot schedule still reaches the
hour before every kickoff.

    python nfl_check_snapshot_coverage.py

WHAT THIS REPLACED, AND WHY (2026-11-28)
----------------------------------------
This file used to be nfl_gen_snapshot_crons.py, which GENERATED a grid of 217
cron entries, each aimed at a measured lead before a real kickoff. That design
failed quietly. GitHub fired about 214 of the 217 every week, so the workflow
history looked healthy, but the firings arrived displaced by hours and in
bursts, and the displacement repeated: every Wednesday UTC was zero runs for
four consecutive weeks, and Mon 08:30Z -> Tue 04:00Z was dead every week, which
is exactly Monday Night Football.

The damage was invisible because a missing snapshot does not error. Of 60 games
played between 1 Nov and the 27 Nov outage, 9 had NO snapshot in the final hour
-- the London 9:30 AM games, the Thanksgiving and Saturday afternoon games, and
the standalone night games, whose last recorded line was anywhere from 133
minutes to 21 hours before kickoff. Those 9 games carried 130 bets and 66.3
units, 14% of volume, and each still had a "Closing Line" written from hours
earlier. CLV was wrong rather than blank, which is the worse failure.

So the grid is gone, replaced by ONE uniform cron at :03 :18 :33 :48. Aim is
what broke; evenness cannot be missed. There is nothing left to generate, and
this script's job is now to CHECK -- run it after any change to the schedule
block, the kickoff guard, or at the start of a new season.

It verifies the property the design rests on: the kickoff guard is evaluated
when a run EXECUTES, not when it was scheduled, so a delayed firing still does
the right thing for the moment it lands. With firings spaced evenly, coverage
therefore holds under ANY uniform lag -- which is what the sweep below shows.
"""

import datetime as dt
import os
import re
import sys

import nfl_schedule as nfl    # not nfl_data_py — see nfl_schedule.py

SEASON = 2026
WORKFLOW = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        ".github", "workflows", "nfl_line_snapshots.yml")

# Must match --only-if-kickoff-within and --props-if-kickoff-within in the
# workflow, and SNAPSHOT_KICKOFF_WINDOW_H in nfl_analyze_edges.py.
GUARD_H = 3
PROPS_MIN = 60
LINES_CREDITS = 19          # one lines-only pull, 5 books, 1 region
PROPS_PER_GAME = 7

# A firing must land inside this many minutes of kickoff to be worth anything:
# it has to be after the T-90 inactive report.
WINDOW_MIN = 60
# Coverage must survive at least this much uniform delay. The old aimed grid
# claimed 349 and depended on lag staying near its historical median.
LAG_CEILING = 600


def crons_from_workflow(path: str) -> list[tuple[set, set]]:
    """[(minutes, weekdays)] for each cron entry. Hours must be '*'."""
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.search(r"cron:\s*'([^']+)'", line)
            if not m:
                continue
            parts = m.group(1).split()
            if len(parts) != 5:
                raise SystemExit(f"cannot parse cron: {m.group(1)!r}")
            mi, hh, dom, mon, dow = parts
            if hh != "*" or dom != "*" or mon != "*" or dow != "*":
                print(f"  [warn] {m.group(1)!r} is not uniform — this script "
                      f"only models every-hour, every-day entries, and an aimed "
                      f"grid is the thing that failed. Coverage below is wrong.")
            out.append({int(x) for x in mi.split(",") if x.strip().isdigit()})
    return out


def kickoffs(season: int, from_dt: dt.datetime) -> list:
    """Remaining regular-season kickoffs in UTC, read as Eastern wall clock."""
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    s = nfl.import_schedules([season])
    s = s[s["game_type"] == "REG"]
    out = []
    for _, g in s.iterrows():
        try:
            ko = dt.datetime.fromisoformat(
                f"{g['gameday']}T{g['gametime']}:00").replace(tzinfo=et)
        except (ValueError, TypeError):
            continue
        ko = ko.astimezone(dt.timezone.utc)
        if ko >= from_dt:
            out.append(ko)
    return sorted(out)


def main() -> int:
    mins = set()
    for s in crons_from_workflow(WORKFLOW):
        mins |= s
    if not mins:
        raise SystemExit("no cron entries found in the workflow")
    print(f"schedule: firings at minutes {sorted(mins)} of every hour "
          f"({len(mins)} a hour, {len(mins)*24} a day)")

    now = dt.datetime.now(dt.timezone.utc)
    kos = kickoffs(SEASON, now)
    if not kos:
        print("No remaining regular-season games — nothing to check.")
        return 0
    distinct = sorted(set(kos))
    print(f"remaining: {len(kos)} games at {len(distinct)} distinct kickoff times "
          f"(through {max(kos):%Y-%m-%d})\n")

    # every firing from now to the last kickoff
    fires = []
    t = now.replace(minute=0, second=0, microsecond=0)
    end = max(kos) + dt.timedelta(hours=1)
    while t < end:
        for mi in sorted(mins):
            f = t.replace(minute=mi)
            if now <= f < end:
                fires.append(f)
        t += dt.timedelta(hours=1)

    # cost: a firing only spends when a kickoff is inside the guard
    credits = 0
    worked = 0
    for f in fires:
        if not any(f < k <= f + dt.timedelta(hours=GUARD_H) for k in kos):
            continue
        worked += 1
        credits += LINES_CREDITS
        n = sum(1 for k in kos if f < k <= f + dt.timedelta(minutes=PROPS_MIN))
        credits += PROPS_PER_GAME * n
    days = max((end - now).total_seconds() / 86400, 1)
    print(f"cost: {len(fires)} firings over {days:.0f} days "
          f"({len(fires)/days:.0f}/day), {worked/days:.1f}/day do work")
    print(f"      {credits:,} credits to season end = "
          f"{credits/days*30:,.0f} per 30 days\n")

    print(f"coverage — firings inside the final {WINDOW_MIN} min, guard applied "
          f"at execution time:")
    worst = None
    for lag in (0, 15, 37, 60, 120, 240, 360, 480, LAG_CEILING):
        exe = [f + dt.timedelta(minutes=lag) for f in fires]
        counts = []
        for k in distinct:
            inw = [h for h in exe
                   if k - dt.timedelta(minutes=WINDOW_MIN) <= h < k
                   and any(h < kk <= h + dt.timedelta(hours=GUARD_H)
                           for kk in kos)]
            counts.append(len(inw))
        bad = sum(1 for c in counts if c == 0)
        worst = bad if worst is None else max(worst, bad)
        flag = "   *** UNCOVERED ***" if bad else ""
        print(f"  lag {lag:4} min: {len(distinct)-bad}/{len(distinct)} kickoffs "
              f"covered, median {sorted(counts)[len(counts)//2]} firings"
              f"{flag}")

    if worst:
        print(f"\nFAIL: {worst} kickoff time(s) would get no snapshot inside the "
              f"final {WINDOW_MIN} minutes at some lag up to {LAG_CEILING} min.")
        return 1
    print(f"\nOK: every remaining kickoff gets a snapshot inside the final "
          f"{WINDOW_MIN} minutes for any uniform lag up to {LAG_CEILING} min.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
