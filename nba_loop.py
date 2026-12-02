"""
nba_loop.py — one long NBA run that does everything at the right moments.

    python nba_loop.py --max-minutes 320

WHAT IT DOES
  ENTRY   ~90 min before each OFFICIAL tip — after that game's injury report,
          while Joe's sheet refreshes every 15 minutes. Creates the props bets.
  CLOSE   ~5 min before each official tip — the closing line for CLV, and
          Joe's latest minutes (the "lineup changed after entry" flag).
  TOTALS  every 15 min from 9 AM to 1 AM Eastern: one 1-credit check of every
          game's total (the opening-totals shadow test, nba_totals.py).
  GRADE   every 30 minutes, around the clock: closing lines, final scores,
          Performance tabs — so last night is graded by ~2 AM and ready first
          thing in the morning (owner, 2026-12-02). Free (ESPN).
  AUDIT   every hour: Pipeline Health stays current, not only at run end.

WHY IT NEVER EXITS EARLY ANY MORE (2026-12-02)
----------------------------------------------
It used to stop when nothing was due within 3 hours and wait for GitHub's
scheduler to start it again. GitHub delivered 1 of 7 scheduled NBA starts in
24 hours, so last night's bets sat ungraded until the next evening. Now each
run uses its full budget (sleeping when idle) and the workflow's last step
(nba_chain.py) starts the next run, so one is always alive. The cron schedule
stays as a backup starter only.

IDEMPOTENCY is keyed on the work's own output: a pass counts as done only when
its row is in the Runs tab, and that row is written last. A run that starts
after another finds the finished passes already recorded.
"""

import argparse
import sys
import time
from datetime import timedelta

import nba_audit as a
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


def next_window_start(now):
    """Next 9 AM Eastern (the totals window opens then)."""
    et = now.astimezone(c.ET)
    start = et.replace(hour=tt.WINDOW_START_HOUR, minute=0, second=0, microsecond=0)
    if et >= start:
        start += timedelta(days=1)
    return start.astimezone(now.tzinfo)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-minutes", type=int, default=320)
    ap.add_argument("--entry-lead", type=int, default=90, help="minutes before official tip")
    ap.add_argument("--close-lead", type=int, default=5, help="minutes before official tip")
    ap.add_argument("--max-sleep", type=int, default=5, help="minutes between checks")
    ap.add_argument("--grade-every", type=int, default=30, help="minutes between grading rounds")
    ap.add_argument("--audit-every", type=int, default=60, help="minutes between health checks")
    args = ap.parse_args()

    deadline = time.monotonic() + args.max_minutes * 60
    gc, key = c.get_client(), c.odds_api_key()

    def grade_round(force: bool = False) -> None:
        """Closing lines, grading, Performance — free, idempotent, full lookback."""
        try:
            cap = t.capture_closing_and_clv(gc)
            gr = g.grade_bet_history(gc)
            if force or gr["graded"] or cap["captured"]:
                g.rebuild_performance(gc)
                log(f"props: closing lines {cap} | grading {gr}")
            # Heartbeat on Bet History's "Last Run (ET)" column, every round,
            # so the owner can see at a glance that the pipeline is alive.
            t.stamp_last_run(gc)
        except Exception as e:                           # noqa: BLE001
            log(f"!! props grading failed ({type(e).__name__}: {e})")
        try:
            res = tt.capture_and_grade(gc, force=force)
            if force or res["closed"] or res["graded"]:
                log(f"totals tracker: {res}")
        except Exception as e:                           # noqa: BLE001
            log(f"!! totals grading failed ({type(e).__name__}: {e})")

    def audit_round() -> None:
        try:
            verdict = a.write_health(gc, a.run_audit(gc, key))
            log(f"Pipeline Health: {verdict}")
        except Exception as e:                           # noqa: BLE001
            log(f"!! audit failed ({type(e).__name__}: {e})")

    try:
        t.sort_runs(gc)          # newest first, including rows an older run appended
    except Exception as e:                               # noqa: BLE001
        log(f"!! could not sort the Runs tab ({type(e).__name__}: {e})")
    grade_round(force=True)
    audit_round()
    next_grade = c.now_utc() + timedelta(minutes=args.grade_every)
    next_audit = c.now_utc() + timedelta(minutes=args.audit_every)

    last_capture_tip = None
    warned_missed = set()
    # A pass that RETURNED is never retried in this run (a skipped or empty pass
    # must not spin); one that RAISED is retried once, then given up — a
    # persistent error must not spend 4 credits per game on every iteration.
    attempted, failures = set(), {}
    model, model_day, next_totals = None, None, c.now_utc()
    while True:
        now = c.now_utc()
        now_et = now.astimezone(c.ET)
        window = tt.in_window(now_et)

        # ── Totals: every 15 minutes inside 9 AM - 1 AM ──────────────────────
        if window and now >= next_totals:
            if model_day != now_et.date():
                try:
                    model = tm.build_today(now_et.date())
                    model_day = now_et.date()
                    log(f"team model refitted (games through {model.last_game}, "
                        f"level {model.level:+.2f} from {model.level_n} games)")
                except Exception as e:                   # noqa: BLE001
                    log(f"!! team model failed ({type(e).__name__}: {e}) — lines logged without it")
            try:
                tt.check(gc, key, model)
            except Exception as e:                       # noqa: BLE001
                log(f"!! totals check failed ({type(e).__name__}: {e})")
            next_totals = now + timedelta(minutes=tt.CHECK_EVERY_MIN)

        # ── Props: entry and close passes ────────────────────────────────────
        try:
            games, _ = s.slate(key)                      # free calls only
            done = t.passes_done(gc, {now_et.strftime("%Y-%m-%d"),
                                      (now_et - timedelta(days=1)).strftime("%Y-%m-%d")})
        except Exception as e:                           # noqa: BLE001
            log(f"!! schedule / run log unavailable ({type(e).__name__}: {e})")
            games, done = [], set()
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

        # ── Closing lines right after each tip (free) ────────────────────────
        tipped = [x["tip_utc"] for x in games if x["tip_utc"] <= now]
        if tipped and max(tipped) != last_capture_tip:
            last_capture_tip = max(tipped)
            grade_round()

        # ── Grading every 30 min, health every hour, around the clock ────────
        if now >= next_grade:
            grade_round()
            next_grade = now + timedelta(minutes=args.grade_every)
        if now >= next_audit:
            audit_round()
            next_audit = now + timedelta(minutes=args.audit_every)

        if due_entry or due_close:
            continue                                      # re-plan immediately
        remaining = deadline - time.monotonic()
        if remaining < 90:
            log("run budget reached — exiting; the chain step starts the next run")
            return 0
        wake = min(x for x in (nxt, next_totals if window else next_window_start(now),
                               next_grade, next_audit) if x is not None)
        wait = (wake - c.now_utc()).total_seconds()
        time.sleep(max(10, min(wait, args.max_sleep * 60, remaining - 60)))


if __name__ == "__main__":
    sys.exit(main())
