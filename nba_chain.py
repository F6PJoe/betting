"""
nba_chain.py — start the NEXT NBA run before this one ends.

WHY (2026-12-02)
----------------
GitHub rations this repo's SCHEDULED starts. The NBA workflow asked for 7 in
24 hours and got 1 (4:46 PM, 80 minutes late), so last night's bets were not
graded until the next evening — and grading must be done overnight, ready
first thing in the morning (owner). Waiting on the scheduler cannot do that.

A run started through "Run workflow" (workflow_dispatch) is not rationed like
a scheduled one, and it is the ONE kind of event a workflow's own GITHUB_TOKEN
is allowed to trigger — so no personal token is needed (the owner declined to
create one for the NFL pinger). The workflow calls this as its last step: the
new run waits in the concurrency group and starts the moment this one ends,
so one run is always alive, grading every 30 minutes and checking totals every
15. The cron schedule stays as a backup starter.

SAFETY
  * dispatches nothing if another run of this workflow is already waiting
  * after a CRASHED run, waits 10 minutes first, so a fault can never become
    a tight restart loop (at most ~6 failing runs an hour, all visible)
  * stop the whole chain any time: GitHub -> Actions -> NBA Props (trial) ->
    "..." -> Disable workflow

    python nba_chain.py --loop-outcome success      # in the workflow (GH_TOKEN set)
    python nba_chain.py --dry-run                     # say what it would do
"""

import argparse
import os
import sys
import time

import requests

WORKFLOW = "nba_props.yml"
WAITING = {"queued", "pending", "waiting", "requested"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop-outcome", default="success")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    repo = os.environ.get("GITHUB_REPOSITORY", "F6PJoe/betting")
    token = os.environ.get("GH_TOKEN", "")
    this_run = os.environ.get("GITHUB_RUN_ID", "")
    hdrs = {"Accept": "application/vnd.github+json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    api = f"https://api.github.com/repos/{repo}/actions/workflows/{WORKFLOW}"

    # Idle day (no NBA game today or tomorrow, nothing to grade): the loop left
    # this flag. Start nothing — the next scheduled start checks again, so a
    # day off or the offseason costs one short run per scheduled start.
    if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".nba_idle")):
        print("chain: no NBA games today or tomorrow and nothing to grade — not starting "
              "another run; the next scheduled start checks again")
        return 0

    runs = requests.get(f"{api}/runs", params={"per_page": 20}, headers=hdrs, timeout=30)
    runs.raise_for_status()
    waiting = [r for r in runs.json().get("workflow_runs", [])
               if r.get("status") in WAITING and str(r.get("id")) != this_run]
    if waiting:
        print(f"chain: run {waiting[0]['id']} is already waiting ({waiting[0]['status']}) — "
              f"not starting another")
        return 0
    if args.dry_run or not token:
        print("chain: would start the next run now" + ("" if token else " (no GH_TOKEN: dry run)"))
        return 0
    if args.loop_outcome != "success":
        print(f"chain: loop ended '{args.loop_outcome}' — waiting 10 minutes before restarting")
        time.sleep(600)
    r = requests.post(f"{api}/dispatches", json={"ref": "main"}, headers=hdrs, timeout=30)
    if r.status_code == 204:
        print("chain: next run started — it begins as soon as this one finishes")
        return 0
    print(f"chain: could not start the next run ({r.status_code}): {r.text[:300]}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
