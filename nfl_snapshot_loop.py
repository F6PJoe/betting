"""
nfl_snapshot_loop.py — cover a whole kickoff window from ONE delivered firing.

    python nfl_snapshot_loop.py --interval 15 --max-minutes 320

WHY THIS EXISTS (2026-11-29)
---------------------------
GitHub does not deliver this repo's scheduled firings. Measured over the 13.9
hours after the uniform crons went live:

    nfl_line_snapshots   asked ~55 firings ->  1 delivered
    nfl_morning_routine  asked ~21 firings ->  0 delivered
    nfl_nightly_grading  asked ~13 firings ->  1 delivered

All three workflows were active, nothing queued or cancelled, and the two
firings that did arrive were PUNCTUAL. So the lag that the uniform cron was
built to defeat is genuinely gone; what remains is that most firings never
happen at all. Worse, the old sparse-but-aimed grid had delivered ~30 snapshot
runs in the preceding 22 hours, so asking 15x more often got 15x fewer — which
points at a per-repo rate limit rather than mere load.

That is not fixable by any cron design, because the problem is the number of
firings, not their placement. The fix is to stop needing many: a single firing
stays alive and snapshots every 15 minutes for as long as a game is close.
One firing delivered anywhere before the 1 PM games then covers the entire
afternoon, so the schedule needs ~3 firings a day instead of ~96.

WHY IT EXITS INSTEAD OF SLEEPING ALL DAY
----------------------------------------
It would be simpler to loop for the full 6-hour job limit every time. It also
would not be honest: occupying GitHub's free public-repo runners around the
clock to do nothing is the behaviour that gets a repo throttled harder, which
is the problem we are already in. So the loop exits as soon as no kickoff is
within --stay-alive-within hours. On a Tuesday it exits in seconds; on a Sunday
it runs the slate.

--stay-alive-within (7h) is deliberately WIDER than --act-within (3h), which
matches the fetcher's own --only-if-kickoff-within guard. A firing that lands
early must survive until the window it was meant to cover opens, rather than
exiting and leaving us waiting on another firing that may not come. Between the
two thresholds it waits without spending anything.

HANDOFF BETWEEN RUNS
--------------------
--max-minutes 320 keeps the job inside GitHub's 6-hour ceiling with room to
finish a pass. A Sunday's acting window is about 10:00-20:20 ET, longer than
one job can cover, so the workflow's concurrency group (cancel-in-progress:
false) is what chains them: a firing that arrives mid-run goes pending and
starts as soon as this one ends.
"""

import argparse
import subprocess
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import nfl_schedule as nfl

ET = ZoneInfo("America/New_York")

# Exactly the two commands the workflow used to run as separate steps, in order.
# The fetcher's guard and SNAPSHOT_KICKOFF_WINDOW_H in nfl_analyze_edges.py must
# agree (both 3h) or the second re-logs odds the first declined to refresh,
# writing a stale price under a fresh timestamp.
SNAPSHOT_STEPS = (
    ["nfl_fetch_odds.py", "--lines-only",
     "--only-if-kickoff-within", "3", "--props-if-kickoff-within", "60"],
    ["nfl_analyze_edges.py", "--snapshot-only"],
)


def log(msg: str) -> None:
    # flush, or nothing appears in the Actions log until the job ends hours later
    print(f"[{datetime.now(ET):%H:%M:%S} ET] {msg}", flush=True)


def run_snapshot() -> bool:
    """One snapshot pass. True if both steps succeeded."""
    for step in SNAPSHOT_STEPS:
        result = subprocess.run([sys.executable] + step)
        if result.returncode != 0:
            log(f"  !! {step[0]} exited {result.returncode}")
            return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=15,
                    help="minutes between snapshot passes (default 15)")
    ap.add_argument("--max-minutes", type=int, default=320,
                    help="give up the job after this long (GitHub's ceiling is "
                         "360; default 320 leaves room to finish a pass)")
    ap.add_argument("--stay-alive-within", type=float, default=7.0,
                    help="keep looping while a kickoff is within this many "
                         "hours (default 7)")
    ap.add_argument("--act-within", type=float, default=3.0,
                    help="actually snapshot inside this many hours. MUST match "
                         "--only-if-kickoff-within in SNAPSHOT_STEPS and "
                         "SNAPSHOT_KICKOFF_WINDOW_H (default 3)")
    ap.add_argument("--max-consecutive-failures", type=int, default=4,
                    help="exit non-zero after this many failed passes in a row")
    args = ap.parse_args()

    deadline = time.monotonic() + args.max_minutes * 60
    passes = snapshots = failures = 0
    log(f"loop starting — interval {args.interval}m, budget {args.max_minutes}m, "
        f"acting inside {args.act_within}h, staying alive inside "
        f"{args.stay_alive_within}h")

    while True:
        # Free: kickoff times come from the schedule, never the Odds API.
        mins = nfl.minutes_to_next_kickoff(2026)

        if mins is None:
            log(f"no scheduled games remain — exiting after {passes} pass(es), "
                f"{snapshots} snapshot(s)")
            return 0

        if mins / 60 > args.stay_alive_within:
            log(f"next kickoff {mins/60:.1f}h away (> {args.stay_alive_within}h) "
                f"— nothing to cover, exiting after {passes} pass(es), "
                f"{snapshots} snapshot(s)")
            return 0

        passes += 1
        if mins / 60 > args.act_within:
            # Inside the stay-alive band but outside the acting band. Spend
            # nothing and do not start the scripts at all — they would only
            # decline, at the cost of two interpreter startups every 15 min.
            log(f"pass {passes}: kickoff {mins/60:.1f}h away — waiting for the "
                f"{args.act_within}h window, 0 credits spent")
        else:
            log(f"pass {passes}: kickoff in {mins:.0f} min — snapshotting")
            if run_snapshot():
                snapshots += 1
                failures = 0
            else:
                failures += 1
                if failures >= args.max_consecutive_failures:
                    # Go red. A transient Odds API blip must not end hours of
                    # coverage, but a real breakage has to be visible.
                    log(f"{failures} consecutive failures — exiting non-zero")
                    return 1
                log(f"  continuing ({failures} consecutive failure(s))")

        remaining = deadline - time.monotonic()
        if remaining < args.interval * 60:
            log(f"within {args.interval} min of the job budget — exiting cleanly "
                f"after {passes} pass(es), {snapshots} snapshot(s). A queued "
                f"firing takes over from here.")
            return 0
        time.sleep(args.interval * 60)


if __name__ == "__main__":
    sys.exit(main())
