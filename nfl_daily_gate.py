"""
nfl_daily_gate.py — decide whether today's morning routine still needs to run.

    python nfl_daily_gate.py --target-hour 7 >> "$GITHUB_OUTPUT"

Prints `run=true` or `run=false` on stdout (the GitHub Actions output format);
everything explanatory goes to stderr so it shows in the log without polluting
the output file. Exit code is 0 either way — "already done" is a success, not a
failure.

WHY THIS EXISTS (2026-11-28)
---------------------------
GitHub's scheduler does not run crons near their stated time on this repo.
Measured over the preceding two weeks from the Actions API:

    nfl_morning_routine.yml  cron 0 12 * * *  (7:00 AM ET)
        median 489 minutes late, max 659 -- it actually ran 2-6 PM ET
    nfl_nightly_grading.yml  cron 14 6 * * *  (1:14 AM ET)
        median 674 minutes late, max 781 -- it actually ran 11 AM - 2 PM ET

On 23 Nov the morning run landed at 22:58Z, which is 5:58 PM ET -- after the
1 PM games had kicked off. The bets were still created (the post-kickoff guard
held, and all 30 of the 1 PM games got bets), but they were priced in the
afternoon instead of the morning, which is a straight loss of price quality.

A single daily cron cannot be made punctual, because when GitHub defers it
there is no second firing to fall back on. The fix is the same one that
replaced the snapshot grid: stop aiming, and schedule DENSELY instead, so
whichever firing GitHub delivers first after the target time does the work.
Density then needs an idempotency guard, or the ~149 credits of a full fetch
would be spent on every firing. That guard is this script.

WHY THE MARKER IS THE PROJECTION LOG
------------------------------------
No new state file, no cache, no artifact: the Projection Log already records
one row per game-side per full analysis run, stamped with the local date. Its
presence for today therefore means the work actually COMPLETED, which is a
stronger claim than "a workflow run finished" -- a run that crashed halfway
leaves no rows and correctly gets retried by the next firing.

Only the morning routine writes it. The snapshot workflow runs
nfl_analyze_edges.py with --snapshot-only, which writes the Line Log and
returns before the projection log, so snapshots cannot satisfy this gate.

It reads ONE column rather than the whole tab, because this runs many times a
day and the log grows all season.
"""

import argparse
import sys
import time
from datetime import datetime

import nfl_analyze_edges as edges
import nfl_bet_tracking as tracking


def already_ran_today(gc, today: str) -> int:
    """How many Projection Log rows carry today's date."""
    ws = edges.ws(gc, edges.NFL_SHEET_ID, tracking.PROJECTION_LOG_TAB,
                  header=tracking.PROJECTION_LOG_HEADER)
    # Column 1 is "Date", written as text in local time by append_projection_log.
    dates = ws.col_values(1)
    return sum(1 for d in dates[1:] if str(d).strip() == today)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target-hour", type=int, default=7,
                    help="local hour the run is wanted at or after (default 7)")
    ap.add_argument("--wait-minutes", type=int, default=0,
                    help="when it is too early, hold the job open for up to "
                         "this long waiting for the target hour instead of "
                         "exiting (default 0 = exit immediately)")
    args = ap.parse_args()

    now = datetime.now()          # TZ=America/New_York is set by the workflow
    today = now.strftime("%Y-%m-%d")
    print(f"local time {now:%Y-%m-%d %H:%M} (target hour {args.target_hour})",
          file=sys.stderr)

    # WAIT RATHER THAN DISCARD (2026-11-29).
    #
    # Exiting on "too early" assumed another firing would arrive at a better
    # time. On this repo most firings never arrive at all — the morning
    # workflow was delivered 0 of ~21 requested firings on 29 Nov — so throwing
    # away the one that did come can cost the whole day's product run. Holding
    # the job open instead means ANY firing in the cron's band produces a
    # punctual run: one at 06:07 ET waits 53 minutes and runs at 07:00, one at
    # 10:07 ET finds itself already past the target and runs immediately.
    #
    # That is the whole reason the cron can now be sparse. It is also why the
    # wait is bounded: a job held open for hours is a runner held open for
    # hours, and the cron's earliest firing is only ~53 min before the target.
    waited = 0
    while now.hour < args.target_hour:
        remaining = args.wait_minutes - waited
        if remaining <= 0:
            # RUN ANYWAY (2026-12-02). This used to print run=false and exit,
            # which threw the firing away. That cost two full days: on 1 Dec no
            # firing arrived at all, and the one that arrived on 2 Dec came at
            # 04:30 ET — a very late delivery of an earlier scheduled firing —
            # was judged "too early" for the 7 AM target, waited out its budget
            # and was discarded. The odds tab went 46.9 hours stale and the
            # audit showed 0 of 510 quotes on a future kickoff.
            #
            # At a ~2% delivery rate a firing in hand is worth far more than a
            # better-timed hypothetical one. Pricing an NFL board at 04:30 is
            # mildly worse than at 07:00; pricing it never is a lost day. The
            # target hour is still worth waiting for when it is close, which is
            # what the budget above does — it just must not be a veto.
            print(f"  still before {args.target_hour}:00 local after waiting "
                  f"{args.wait_minutes} min — running anyway rather than "
                  f"discarding the firing", file=sys.stderr)
            break
        nap = min(5, remaining)
        print(f"  too early at {now:%H:%M} — holding {nap} min for "
              f"{args.target_hour}:00 local", file=sys.stderr)
        time.sleep(nap * 60)
        waited += nap
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")

    try:
        n = already_ran_today(edges.get_client(), today)
    except Exception as e:                      # noqa: BLE001
        # Fail OPEN. A sheet read failing is not a reason to skip the day's
        # product run; at worst the routine runs twice and the second pass is
        # harmless (grading and closing capture are idempotent, and duplicate
        # bets are blocked by the dedupe in bet tracking). Skipping on error,
        # by contrast, could silently cost a whole day of picks.
        print(f"  [warn] could not read the marker ({type(e).__name__}: {e})"
              f" — running anyway", file=sys.stderr)
        print("run=true")
        return 0

    if n:
        print(f"  already ran today — {n} Projection Log row(s) dated {today}",
              file=sys.stderr)
        print("run=false")
    else:
        print(f"  nothing logged for {today} yet — running", file=sys.stderr)
        print("run=true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
