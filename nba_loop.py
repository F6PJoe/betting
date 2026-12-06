"""
nba_loop.py — one long NBA run that does everything at the right moments.

    python nba_loop.py --max-minutes 320

WHAT IT DOES (props: nba_tracking.pass_windows; public-style from 5 Dec)
  UPDATE  11:20 AM, 1:20 PM, 3:20 PM, 5:20 PM Eastern — each game gets the
          ones that end before its 4-hour pass (11:20 for tips from 4:25 PM,
          1:20 from 6:25 PM, ...). Posts bets and refreshes posted ones.
  LOOK-4H 3 h 55 min before each OFFICIAL tip.
  ENTRY   85 min before each official tip — after that game's injury report,
          5+ minutes after Joe's latest 15-minute update.
  LOOK-30 25 min before each official tip.
  CLOSE   7 min before each official tip — the closing line for CLV, and
          Joe's latest minutes (the "lineup changed after entry" flag).
  From 5 Dec every pass but the close can post a bet (once per player-stat
  per game) and every pass refreshes each posted bet's status on the Board —
  run as it would be for subscribers (owner, 4 Dec). Before that only the
  entry posted; the look passes recorded prices for the timing study.
  (Times sit clear of Joe's update runs — see the note at PASS_WINDOWS.)
  TOTALS  every 15 min from 9 AM to 1 AM Eastern: one 1-credit check of every
          game's total (the opening-totals shadow test, nba_totals.py).
  GRADE   every 30 minutes, around the clock: closing lines, final scores,
          Performance tabs, and the Board (results, and the new day's card at
          6 AM) — so last night is graded by ~2 AM and ready first thing in
          the morning (owner, 2026-12-02). Free (ESPN).
  AUDIT   every hour: Pipeline Health stays current, not only at run end.
  ARCHIVE once a morning, 3-7 AM Eastern: Line Log / Projection Log rows of
          games more than 8 days old move to the archive sheet, so the main
          sheet stays far below Google's 10M-cell limit (nba_archive.py).

WHY IT NEVER EXITS EARLY ANY MORE (2026-12-02)
----------------------------------------------
It used to stop when nothing was due within 3 hours and wait for GitHub's
scheduler to start it again. GitHub delivered 1 of 7 scheduled NBA starts in
24 hours, so last night's bets sat ungraded until the next evening. Now each
run uses its full budget (sleeping when idle) and the workflow's last step
(nba_chain.py) starts the next run, so one is always alive. cron-job.org also
starts it 17 times a day (GitHub's own schedule was removed 2 Dec).

IDEMPOTENCY is keyed on the work's own output: a pass counts as done only when
its row is in the Runs tab, and that row is written last. A run that starts
after another finds the finished passes already recorded.
"""

import argparse
import os
import sys
import time
from datetime import timedelta

import nba_archive as ar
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


# Each props pass runs inside a window measured back from the OFFICIAL tip
# (nba_tracking.PASS_WINDOWS), plus the clock-time updates from 5 Dec
# (nba_tracking.UPDATE_SLOTS). A pass whose window has passed is skipped, never
# run late.
#
# CLEAR OF JOE'S UPDATES (2 Dec). Joe's projections can update at :12, :27,
# :42 and :57, and his script decides which of those actually run, counted
# from the NEXT game still to tip (his schedule, 2 Dec):
#     > 3 h before tip       about hourly (usually :12)
#     3 h to 1 h before      about every 30 minutes
#     last hour              T-45, T-30, T-20, T-15, T-10, T-6, T-3
#     after the last tip     stops; days with no games: no runs
# Each run lands 1-2 minutes after it starts. Tips are almost all on :00/:30,
# so passes at T-240 / T-90 / T-30 used to fire exactly as a run was landing.
# Now (7:00 PM tip): look-4h 3:05 PM and entry 5:35 PM read well after his
# hourly / half-hourly runs; look-30 at 6:35 PM reads after his T-30 run has
# landed and before his T-20 run; the close at 6:53 PM sits after his T-10 run
# has landed and before his T-6 run. read_joe() re-reads if a run still lands
# mid-read.
# The 11:20 AM / 1:20 PM / 3:20 PM / 5:20 PM updates sit clear of his hourly
# :12 run (it lands :13-:14) and end before the game's 4-hour pass opens.
PASS_WINDOWS = t.PASS_WINDOWS
# When several are due at once, the most time-critical goes first.
PASS_ORDER = ("close", "look-30", "entry", "look-4h") + tuple(
    name for name, _, _ in reversed(t.UPDATE_SLOTS))
assert set(PASS_ORDER) == set(t.PASS_NAMES)


def plan(games, done, now):
    """({pass: [games due]}, next_action_time, missed_entries) for this moment."""
    due, missed, nxt = {p: [] for p in PASS_ORDER}, [], None
    for gm in games:
        tip = gm["tip_utc"]
        if tip <= now:
            continue
        for name, (opens, closes) in t.pass_windows(tip).items():
            if (name, gm["event_id"]) in done:
                continue
            if opens <= now < closes:
                due[name].append(gm)
            elif now >= closes:
                if name == "entry":
                    missed.append(gm)
            else:
                nxt = min(nxt or opens, opens)
    return due, nxt, missed


def next_window_start(now):
    """Next 9 AM Eastern (the totals window opens then)."""
    et = now.astimezone(c.ET)
    start = et.replace(hour=tt.WINDOW_START_HOUR, minute=0, second=0, microsecond=0)
    if et >= start:
        start += timedelta(days=1)
    return start.astimezone(now.tzinfo)


# ── Idle days (2026-12-02, for running through the playoffs) ─────────────────
# Joe: "if there are no games on the schedule, the script doesn't run." The
# playoffs have stretches of days off and the season ends in June; the
# regular season has a few too (All-Star break, holidays). On such a day the
# job grades anything outstanding, stamps the heartbeat, leaves this flag for
# nba_chain.py (which then starts NO next run) and exits within a minute. The
# next scheduled start (cron-job.org) checks again, so games coming back is
# picked up automatically.
IDLE_FLAG = os.path.join(c.HERE, ".nba_idle")


def games_soon(now):
    """(schedule_ok, games) — official ESPN schedule for today and tomorrow.
    Fails SAFE: if the schedule cannot be read, the caller must NOT go idle —
    a network blip must never switch the pipeline off for a game day."""
    today = now.astimezone(c.ET).date()
    games = []
    try:
        for d in (today, today + timedelta(days=1)):
            games += s._espn_day(d)
    except Exception as e:                               # noqa: BLE001
        log(f"!! schedule unreadable ({type(e).__name__}: {e}) — staying up to be safe")
        return False, []
    return True, games


def ungraded_due(gc, now) -> int:
    """Bets and totals games that have tipped but are not graded yet."""
    n = 0
    for tab, header in ((t.BET_HISTORY_TAB, t.BET_HISTORY_HEADER), (tt.TRACKER_TAB, tt.TRACKER_HEADER)):
        h, rows = c.read_rows(c.open_tab(gc, tab, header))
        ix = {k: i for i, k in enumerate(h)}
        n += sum(1 for r in rows if not str(r[ix["Graded"]]).strip()
                 and (c.parse_utc(r[ix["Tip UTC"]]) or now + timedelta(days=1)) <= now)
    return n


def is_idle(schedule_ok: bool, games: list, now, ungraded: int) -> bool:
    """Idle = the schedule was read, no game from 4 hours ago (one could still
    be in progress) through the end of tomorrow, and nothing left to grade."""
    if not schedule_ok or ungraded:
        return False
    return not any(g["tip_utc"] >= now - timedelta(hours=4) for g in games)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-minutes", type=int, default=320)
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
            # Results onto the day's card as games are graded, and the new
            # day's (empty) card from 6 AM — not only when a pass runs.
            t.rebuild_board(gc)
        except Exception as e:                           # noqa: BLE001
            log(f"!! Board rebuild failed ({type(e).__name__}: {e})")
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

    def idle_now() -> bool:
        """True (and leaves the flag) when there is nothing to do — see IDLE_FLAG."""
        now = c.now_utc()
        try:
            ok, soon = games_soon(now)
            # Count what is still ungraded whenever no game is upcoming or in
            # progress — including when today's games have all finished.
            quiet = ok and not any(g["tip_utc"] >= now - timedelta(hours=4) for g in soon)
            idle = is_idle(ok, soon, now, ungraded_due(gc, now) if quiet else 0)
        except Exception as e:                           # noqa: BLE001
            log(f"!! idle check failed ({type(e).__name__}: {e}) — staying up to be safe")
            return False
        if idle:
            with open(IDLE_FLAG, "w", encoding="utf-8") as f:
                f.write(c.fmt_et(now))
            log("no NBA game today or tomorrow and nothing left to grade — exiting; "
                "no next run is started, the next scheduled start checks again")
        return idle

    if os.path.exists(IDLE_FLAG):
        os.remove(IDLE_FLAG)
    try:
        t.sort_runs(gc)          # newest first, including rows an older run appended
    except Exception as e:                               # noqa: BLE001
        log(f"!! could not sort the Runs tab ({type(e).__name__}: {e})")
    grade_round(force=True)
    if idle_now():
        return 0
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
    archived_on = None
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

        # ── Props passes (updates, look-4h, entry, look-30, close) ───────────
        try:
            games, _ = s.slate(key)                      # free calls only
            done = t.passes_done(gc, {now_et.strftime("%Y-%m-%d"),
                                      (now_et - timedelta(days=1)).strftime("%Y-%m-%d")})
        except Exception as e:                           # noqa: BLE001
            log(f"!! schedule / run log unavailable ({type(e).__name__}: {e})")
            games, done = [], set()
        due_by_pass, nxt, missed = plan(games, done, now)
        for gm in missed:
            if gm["event_id"] not in warned_missed:
                warned_missed.add(gm["event_id"])
                log(f"entry window missed for {gm['game']} (tip {c.fmt_et(gm['tip_utc'])}) — "
                    f"no bets on it; the audit reports this")
        any_due = False
        for pass_name in PASS_ORDER:
            due = [x for x in due_by_pass[pass_name] if (pass_name, x["event_id"]) not in attempted]
            if not due:
                continue
            log(f"{pass_name.upper()} pass: {', '.join(x['game'] for x in due)}")
            try:
                res = p.run_pass(gc, key, due, pass_name)
                # A pass HELD for a stale Joe sheet spent nothing and is retried
                # on the next check (<= --max-sleep minutes) while its window
                # is open — so it is neither "attempted" nor a reason to re-plan
                # at once (that would re-read his sheet in a tight loop).
                held = set(res.get("held", ()))
                attempted |= {(pass_name, x["event_id"]) for x in due if x["event_id"] not in held}
                any_due = any_due or len(held) < len(due)
            except Exception as e:                       # noqa: BLE001
                any_due = True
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
            if idle_now():                    # e.g. last game graded, day off tomorrow
                return 0
        if now >= next_audit:
            audit_round()
            next_audit = now + timedelta(minutes=args.audit_every)

        # ── Archive old log rows: once a morning, 3-7 AM ET, no pass due soon ──
        # Copies, reads back and compares BEFORE deleting anything (nba_archive).
        if (ar.in_window(now_et) and archived_on != now_et.date()
                and (nxt is None or nxt - now > timedelta(minutes=20))):
            archived_on = now_et.date()
            try:
                res = ar.archive_logs(gc)
                log(f"archive: {res.get('note') or res.get('skipped') or 'nothing old enough to move'}")
            except Exception as e:                       # noqa: BLE001
                log(f"!! archive failed ({type(e).__name__}: {e}) — rows are only deleted after "
                    "their copy was read back; tomorrow morning retries")

        if any_due:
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
