"""
nba_loop.py — run a whole NBA evening from ONE delivered GitHub firing.

    python nba_loop.py --max-minutes 320

WHY A LOOP AND NOT A CRON PER ACTION
------------------------------------
GitHub rations scheduled firings on this repo: asking for ~216 a day delivered
~2% (measured 2026-11-29 on the NFL workflows). A schedule that needs a firing
at T-90 and T-5 for every tip time would be a lottery. So, like
nfl_snapshot_loop.py, one firing stays alive and does the evening's work at the
right moments itself:

  ENTRY  ~90 min before each OFFICIAL tip — after that game's injury report,
         while Joe's sheet refreshes every 15 minutes. Creates the bets.
  CLOSE  ~5 min before each official tip — the closing line for CLV, and
         Joe's latest minutes (the "lineup changed after entry" flag).
  After each tip: capture closing lines (free). At start: grade + Performance
  (free, ESPN box scores).
  TOTALS every 15 min from 9 AM to 1 AM Eastern: one 1-credit check of every
  game's total (the opening-totals shadow test, nba_totals.py). Inside that
  window the loop stays alive until its job budget ends and a queued firing
  takes over; outside it, it behaves exactly as before.

IDEMPOTENCY is keyed on the work's own output: a pass counts as done only when
its row is in the Runs tab, and that row is written last. A firing that lands
while another is running waits in the concurrency group and then finds the
finished passes already recorded.

IT EXITS rather than idling: if nothing is due within --stay-within hours it
stops, and a later firing (every 2 hours) picks the evening up. Holding free
runners open to do nothing is what gets a repo throttled harder.
"""

import argparse
import sys
import time
from datetime import timedelta

import nba_common as c
import nba_grade as g
import nba_props as p
import nba_schedule as s
import nba_team_model as tm
import nba_totals as tt
import nba_tracking as t


def log(msg: str) -> None:
    print(f"[{c.now_utc().astimezone(c.ET):%H:%M:%S} ET] {msg}", flush=True)


def plan(games, done, now, entry_lead, close_lead):
    """(due_entry, due_close, next_action_time, missed_entries) for this moment."""
    due_entry, due_close, missed, nxt = [], [], [], None
    for gm in games:
        tip = gm["tip_utc"]
        if tip <= now:
            continue
        entry_at = tip - timedelta(minutes=entry_lead)
        close_at = tip - timedelta(minutes=close_lead)
        latest_entry = tip - timedelta(minutes=close_lead + 5)
        if ("entry", gm["event_id"]) not in done:
            if entry_at <= now < latest_entry:
                due_entry.append(gm)
            elif now >= latest_entry:
                missed.append(gm)
            else:
                nxt = min(nxt or entry_at, entry_at)
        if ("close", gm["event_id"]) not in done:
            if close_at - timedelta(minutes=3) <= now:
                due_close.append(gm)
            else:
                nxt = min(nxt or close_at, close_at)
    return due_entry, due_close, nxt, missed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-minutes", type=int, default=320)
    ap.add_argument("--entry-lead", type=int, default=90, help="minutes before official tip")
    ap.add_argument("--close-lead", type=int, default=5, help="minutes before official tip")
    ap.add_argument("--stay-within", type=float, default=3.0,
                    help="stay alive only if the next pass is within this many hours")
    ap.add_argument("--max-sleep", type=int, default=5, help="minutes between checks")
    args = ap.parse_args()

    deadline = time.monotonic() + args.max_minutes * 60
    gc, key = c.get_client(), c.odds_api_key()

    try:
        log(f"closing lines: {t.capture_closing_and_clv(gc)}")
        log(f"grading: {g.grade_bet_history(gc)}")
        g.rebuild_performance(gc)
    except Exception as e:                               # noqa: BLE001
        log(f"!! grading step failed ({type(e).__name__}: {e}) — continuing to the passes")
    try:
        log(f"totals tracker: {tt.capture_and_grade(gc)}")
    except Exception as e:                               # noqa: BLE001
        log(f"!! totals grading failed ({type(e).__name__}: {e}) — continuing")

    last_capture_tip = None
    warned_missed = set()
    # A pass that RETURNED is never retried in this job (a skipped or empty pass
    # must not spin); one that RAISED is retried once, then given up — a
    # persistent error must not spend 4 credits per game on every iteration.
    attempted, failures = set(), {}
    # Totals tracker: one 1-credit check every 15 minutes inside 9 AM - 1 AM ET.
    model, model_day, next_totals = None, None, c.now_utc()
    while True:
        now = c.now_utc()
        now_et = now.astimezone(c.ET)
        window = tt.in_window(now_et)
        if window and now >= next_totals:
            if model_day != now_et.date():
                try:
                    model = tm.build_today(now_et.date())
                    model_day = now_et.date()
                    log(f"team model refitted (games through {model.last_game})")
                except Exception as e:                   # noqa: BLE001
                    log(f"!! team model failed ({type(e).__name__}: {e}) — lines logged without it")
            try:
                tt.check(gc, key, model)
            except Exception as e:                       # noqa: BLE001
                log(f"!! totals check failed ({type(e).__name__}: {e})")
            next_totals = now + timedelta(minutes=tt.CHECK_EVERY_MIN)
        games, _ = s.slate(key)                          # free calls only
        # Yesterday's markers too: a pass for a game near midnight can be logged
        # on the previous ET date.
        done = t.passes_done(gc, {now_et.strftime("%Y-%m-%d"),
                                  (now_et - timedelta(days=1)).strftime("%Y-%m-%d")})
        due_entry, due_close, nxt, missed = plan(games, done, now, args.entry_lead, args.close_lead)
        due_entry = [x for x in due_entry if ("entry", x["event_id"]) not in attempted]
        due_close = [x for x in due_close if ("close", x["event_id"]) not in attempted]

        for gm in missed:
            if gm["event_id"] not in warned_missed:
                warned_missed.add(gm["event_id"])
                log(f"entry window missed for {gm['game']} (tip {c.fmt_et(gm['tip_utc'])}) — "
                    f"no bets on it; the audit reports this")
        for pass_name, due in (("close", due_close), ("entry", due_entry)):
            if not due:
                continue
            log(f"{pass_name.upper()} pass: {', '.join(x['game'] for x in due)}")
            try:
                p.run_pass(gc, key, due, pass_name)
                attempted |= {(pass_name, x["event_id"]) for x in due}
            except Exception as e:                       # noqa: BLE001
                log(f"!! {pass_name} pass failed: {type(e).__name__}: {e}")
                for x in due:
                    k = (pass_name, x["event_id"])
                    failures[k] = failures.get(k, 0) + 1
                    if failures[k] >= 2:
                        attempted.add(k)
                time.sleep(30)

        # Capture closing lines once a game has tipped (free; idempotent).
        tipped = [x["tip_utc"] for x in games if x["tip_utc"] <= now]
        if tipped and max(tipped) != last_capture_tip:
            last_capture_tip = max(tipped)
            log(f"closing lines: {t.capture_closing_and_clv(gc)}")
            try:
                log(f"totals tracker: {tt.capture_and_grade(gc)}")
            except Exception as e:                       # noqa: BLE001
                log(f"!! totals capture failed ({type(e).__name__}: {e})")

        if due_entry or due_close:
            continue                                      # re-plan immediately
        remaining = deadline - time.monotonic()
        # Next thing to do: a props pass, or (inside the window) a totals check.
        wake = min([x for x in (nxt, next_totals if window else None) if x is not None], default=None)
        if wake is None:
            log("nothing left to do today — exiting")
            return 0
        wait = (wake - c.now_utc()).total_seconds()
        if not window and wait > args.stay_within * 3600:
            log(f"next pass {c.fmt_et(wake)} is more than {args.stay_within}h away — exiting; "
                f"a later firing picks it up")
            return 0
        if wait > remaining - 60:
            log(f"next action {c.fmt_et(wake)} is beyond this job's budget — exiting cleanly; "
                f"a queued firing takes over")
            return 0
        time.sleep(max(10, min(wait, args.max_sleep * 60)))


if __name__ == "__main__":
    sys.exit(main())
