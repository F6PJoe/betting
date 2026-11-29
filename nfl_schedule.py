"""
nfl_schedule.py — the NFL schedule, from a source that is actually up.

WHY THIS EXISTS (2026-11-28)
----------------------------
nfl_data_py 0.3.3's import_schedules() is one line:

    pandas.read_csv(r'http://www.habitatring.com/games.csv')

habitatring.com is Lee Sharpe's personal host, and on 2026-11-28 it started
returning 404 over http and failing TLS entirely over https. That one dead URL
took down ALL THREE workflows at once, because the schedule is read by the
kickoff guard, the team ratings, the rest-day lookup, grading, the weekly
ledger, the audit and the cron generator. The snapshot workflow showed it
loudest only because it runs most often: 15 of 15 red, failing in 18 seconds.

Nothing else in nfl_data_py broke — rosters, snap counts, play-by-play and
team_desc all come from nflverse's GitHub releases and were fine throughout.
So this replaces exactly one function and leaves the rest of the package alone.

THE CANONICAL SOURCE IS THE NFLVERSE REPO, not a personal domain. Tried in
order, first success wins, so if habitatring comes back nothing needs undoing
and if GitHub has a bad day the old host is still tried.

Same signature and semantics as nfl_data_py.import_schedules(years): a
DataFrame filtered to those seasons, with the same columns. Drop-in.
"""

import io
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests

# Order matters: canonical mirror first, the original host second.
SOURCES = [
    "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv",
    "https://github.com/nflverse/nfldata/raw/master/data/games.csv",
    "http://www.habitatring.com/games.csv",
]

# Columns the rest of the model actually reads. Checked on every load, because
# a source that silently changes shape is worse than one that 404s — a missing
# column reads as "no games" and every caller quietly does nothing.
REQUIRED = ("game_id", "season", "game_type", "week", "gameday", "gametime",
            "home_team", "away_team", "home_score", "away_score")

_CACHE = None          # whole file, fetched at most once per process


def _fetch() -> pd.DataFrame:
    """Download the games table from the first source that works."""
    global _CACHE
    if _CACHE is not None:
        return _CACHE

    errors = []
    for url in SOURCES:
        try:
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            df = pd.read_csv(io.StringIO(r.text), low_memory=False)
        except Exception as e:                       # noqa: BLE001 - try the next source
            errors.append(f"{url} -> {type(e).__name__}: {str(e)[:80]}")
            continue
        missing = [c for c in REQUIRED if c not in df.columns]
        if missing:
            errors.append(f"{url} -> missing columns {missing}")
            continue
        if url != SOURCES[0]:
            print(f"  [note] schedule came from the fallback source: {url}")
        _CACHE = df
        return df

    raise RuntimeError("could not load the NFL schedule from any source:\n  "
                       + "\n  ".join(errors))


def import_schedules(years) -> pd.DataFrame:
    """Drop-in replacement for nfl_data_py.import_schedules(years)."""
    if not isinstance(years, (list, range, tuple)):
        raise ValueError("Input must be list or range.")
    if min(years) < 1999:
        raise ValueError("Data not available before 1999.")
    df = _fetch()
    return df[df["season"].isin(list(years))]


def minutes_to_next_kickoff(season: int = 2026, now: datetime | None = None):
    """Minutes until the next scheduled REG kickoff, or None if none remain.

    ONE implementation of the kickoff rule, on purpose. This lived inline in
    nfl_fetch_odds.py until 2026-11-29 and now has a second caller in
    nfl_snapshot_loop.py, which has to agree with it exactly — the model has
    already been bitten twice by this rule existing in two places:

      - the offset was hardcoded to -04:00 and survived the 1 Nov DST change,
        so for four weeks every kickoff was computed an hour early;
      - SNAPSHOT_KICKOFF_WINDOW_H in nfl_analyze_edges.py has to be kept equal
        to --only-if-kickoff-within in the workflow by hand, and when it was
        larger that end re-logged odds the fetcher had declined to refresh,
        writing a stale price under a fresh timestamp.

    `gametime` in the schedule is Eastern WALL CLOCK, so it is read in
    America/New_York rather than at a fixed offset. ZoneInfo handles every date
    and every future season without a DST table.

    FREE to call: kickoff times come from the schedule, never from the Odds
    API, so nothing is spent deciding not to spend. The schedule itself is
    cached per process (see _CACHE), which is what makes this cheap to call in
    a loop — kickoff times do not move intraday.
    """
    now = now or datetime.now(timezone.utc)
    sched = import_schedules([season])
    sched = sched[sched["game_type"] == "REG"]
    et = ZoneInfo("America/New_York")

    soonest = None
    for _, g in sched.iterrows():
        try:
            ko = datetime.fromisoformat(
                f"{g['gameday']}T{g['gametime']}:00").replace(tzinfo=et)
        except (ValueError, TypeError):
            continue
        if ko > now and (soonest is None or ko < soonest):
            soonest = ko

    if soonest is None:
        return None
    return (soonest - now).total_seconds() / 60


if __name__ == "__main__":
    import sys
    yrs = [int(a) for a in sys.argv[1:]] or [2026]
    s = import_schedules(yrs)
    reg = s[s["game_type"] == "REG"]
    print(f"seasons {yrs}: {len(s)} games ({len(reg)} REG)")
    played = reg[reg["home_score"].notna()]
    print(f"  played: {len(played)}  | weeks: {sorted(reg['week'].unique())[:20]}")
    print(f"  columns present: {all(c in s.columns for c in REQUIRED)}")
