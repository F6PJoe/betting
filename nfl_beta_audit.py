"""
nfl_beta_audit.py - Does the projection actually know anything? Measured weekly.

WHY THIS EXISTS. Every prop beta in nfl_edge_calibration.CALIBRATION was fit
from BET HISTORY, i.e. only the opinions that qualified as bets. That is the
one sample guaranteed to understate the projection, because qualification
selects the biggest claimed edges and a big claimed edge on a prop is far more
often our own error - a wrong role or snap-share assumption, an injury we do
not know about - than the market's. Measured 2026-12-13 on the unselected
Projection Log:

    market        bets we placed        all opinions
    Receptions    +0.064 (t 0.30)       +0.280 (t 2.18, n=1,768 skipped)
    Rush Yds      n too small           +0.542 (t 3.02, n=880 skipped)

The signal lives in the opinions we skip. So this module fits on the PROJECTION
LOG - every opinion, qualified or not - which is 20-200x the sample and carries
no selection bias.

WHAT BETA MEANS: regress (actual - line) on (projection - line). Beta is the
fraction of our claimed edge that is real. Beta 0 means our deviations from the
market are noise. Beta 1 would mean the market is ignoring us entirely.

ALWAYS READ THE CONTROL ROW FIRST. The control regresses the market line on the
actual result and must land near +1.0. If it does not, the join, the actuals or
the method is broken and every other number on the page is meaningless. This is
not decoration: it is what separates "we have no edge" from "the script is
wrong", and those look identical without it.

NOTHING HERE CHANGES A STAKE. It writes a tab and returns numbers. Updating
CALIBRATION is a deliberate, owner-approved act - see refit()'s docstring in
nfl_edge_calibration.py.

Self-pacing: --if-stale N exits immediately unless the newest measurement is at
least N days old, so the morning routine can call it every day and it still
lands weekly. Keyed on staleness rather than a weekday on purpose, because this
repo's scheduler misses firings and a missed Tuesday would cost a whole week.
"""

import math
import sys
from collections import defaultdict
from datetime import date, datetime

import nfl_analyze_edges as edges
import nfl_bet_tracking as tracking
from nfl_edge_calibration import Fit, MIN_BETA_T

SEASON = 2026
BETA_TAB = "Beta Audit"
BETA_HEADER = ["Measured", "Market", "Cohort", "Beta", "SE", "t",
               "Sigma", "n", "Clears Bar"]

# Newest first: the owner reads this tab top-down and "latest" must be row 2,
# never the bottom of a thousand rows.
MAX_ROWS = 2000

GAME_MARKETS = ("Game Total", "Spread")
# Anytime TD is excluded: its "line" is a probability against a binary outcome,
# so an OLS slope there is not the same quantity and would not be comparable.
PROP_MARKETS = ("Rec Yds", "Rush Yds", "Receptions", "Pass Yds", "Pass TDs")

MIN_N = 100


def ols(points, source: str) -> Fit | None:
    """Plain OLS of y on x. Returns None below MIN_N rather than a noisy Fit."""
    n = len(points)
    if n < MIN_N:
        return None
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    sxx = sum((p[0] - mx) ** 2 for p in points)
    if not sxx:
        return None
    beta = sum((p[0] - mx) * (p[1] - my) for p in points) / sxx
    alpha = my - beta * mx
    resid = [p[1] - (alpha + beta * p[0]) for p in points]
    sigma = math.sqrt(sum(e * e for e in resid) / (n - 2))
    return Fit(beta, sigma / math.sqrt(sxx), sigma, n, source)


def _projection_log(gc):
    """Latest opinion per (game, market, side), from the unselected log.

    LATEST, not earliest. nfl_edge_calibration.refit() keeps the earliest row,
    which is the 4+ day cohort; the latest row is the most informed opinion and
    is what we would actually bet.
    """
    vals = edges.ws(gc, edges.NFL_SHEET_ID,
                    tracking.PROJECTION_LOG_TAB).get_all_values()
    ix = {h: i for i, h in enumerate(vals[0])}
    seen = {}
    for r in vals[1:]:
        try:
            key = (r[ix["Game"]], r[ix["Bet Type"]], r[ix["Side"]])
            d = str(r[ix["Date"]]).strip()
        except (IndexError, KeyError):
            continue
        if not d:
            continue
        if key not in seen or d > seen[key][0]:
            seen[key] = (d, r)
    return seen, ix


def _num(row, ix, col):
    try:
        s = str(row[ix[col]]).strip().replace("%", "")
    except (IndexError, KeyError):
        return None
    try:
        return float(s) if s else None
    except ValueError:
        return None


def fit_game_markets(gc, seen, ix, season=SEASON) -> list[tuple]:
    """(market, cohort, Fit) for Game Total and Spread, against final scores."""
    import nfl_schedule as nfl
    abbr = edges.TEAM_NAME_TO_ABBR
    sched = nfl.import_schedules([season])
    sched = sched[(sched["game_type"] == "REG") & sched["home_score"].notna()]
    by_pair = {}
    for _, g in sched.iterrows():
        by_pair.setdefault((g["away_team"], g["home_team"]), []).append(
            (str(g["gameday"]), float(g["away_score"]), float(g["home_score"])))

    out = []
    for bt in GAME_MARKETS:
        pts, ctrl = [], []
        for (game, t, side), (d, r) in seen.items():
            if t != bt or " @ " not in game:
                continue
            a, h = (x.strip() for x in game.split(" @ ", 1))
            games = by_pair.get((abbr.get(a), abbr.get(h)))
            proj, line = _num(r, ix, "Our Projection"), _num(r, ix, "Consensus Line")
            if proj is None or line is None or not games:
                continue
            cand = [g for g in games if g[0] >= d] or games
            _, away, home = cand[0]
            if bt == "Game Total":
                actual = away + home
                pts.append((proj - line, actual - line))
                ctrl.append((line, actual))
            else:
                side_abbr = abbr.get(side)
                if side_abbr == abbr.get(a):
                    margin = away - home
                elif side_abbr == abbr.get(h):
                    margin = home - away
                else:
                    continue
                pts.append((proj + line, margin + line))
                # Control for a spread is the line against the margin it is
                # quoting, so it comes back near -1.0 by convention, not +1.0.
                # Magnitude near 1 is what validates the join.
                ctrl.append((line, margin))
        for cohort, data in (("control", ctrl), ("ours", pts)):
            fit = ols(data, cohort)
            if fit:
                out.append((bt, cohort, fit))
    return out


def fit_prop_markets(gc, seen, ix, season=SEASON) -> list[tuple]:
    """(market, cohort, Fit) for the player props, against play-by-play."""
    import nfl_grade_bets as grade
    import nfl_props_data as props_data
    abbr = edges.TEAM_NAME_TO_ABBR

    stats, played = grade.load_player_game_stats(season)
    gids = grade.build_nflverse_game_ids(season)
    name_map = props_data.build_name_to_id()
    name_map.pop("_ambiguous", None)

    pts = defaultdict(list)
    ctrl = defaultdict(list)
    for (game, bt, side), (_d, r) in seen.items():
        if bt not in PROP_MARKETS or " @ " not in game:
            continue
        a, h = (x.strip() for x in game.split(" @ ", 1))
        gid = gids.get((abbr.get(h), abbr.get(a)))
        if not gid:
            continue
        # The Projection Log's Side is the bare player name - unlike Bet
        # History there is no trailing Over/Under to strip, and direction is
        # irrelevant to beta anyway.
        pid = name_map.get(props_data.normalize_name(side))
        if not pid:
            continue
        game_played = played.get(gid)
        if game_played is None or pid not in game_played:
            continue                       # inactive, or snaps not published
        proj, line = _num(r, ix, "Our Projection"), _num(r, ix, "Consensus Line")
        if proj is None or line is None:
            continue
        actual = float(stats.get((gid, pid), {}).get(grade.PROP_STAT[bt], 0.0))
        pts[bt].append((proj - line, actual - line))
        ctrl[bt].append((line, actual))

    out = []
    for bt in PROP_MARKETS:
        for cohort, data in (("control", ctrl[bt]), ("ours", pts[bt])):
            fit = ols(data, cohort)
            if fit:
                out.append((bt, cohort, fit))
    return out


def measure(gc, season=SEASON) -> list[tuple]:
    seen, ix = _projection_log(gc)
    return fit_game_markets(gc, seen, ix, season) + \
        fit_prop_markets(gc, seen, ix, season)


def latest_measured(gc):
    """(date, rows) of the newest measurement on the tab, or (None, []).

    Cheap: one tab read, no play-by-play. This is what the pipeline audit uses
    so the daily health check never pays for a refit.
    """
    try:
        vals = tracking._tab(gc, BETA_TAB, BETA_HEADER).get_all_values()
    except Exception:
        return None, []
    if len(vals) < 2:
        return None, []
    newest = str(vals[1][0])[:10]
    return newest, [r for r in vals[1:] if str(r[0])[:10] == newest]


def write_beta_tab(gc, fits) -> None:
    w = tracking._tab(gc, BETA_TAB, BETA_HEADER)
    existing = w.get_all_values()
    body = existing[1:] if len(existing) > 1 else []
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    fresh = [[stamp, market, cohort,
              round(f.beta, 4), round(f.se, 4), round(f.t, 2),
              round(f.sigma, 3), f.n,
              ("YES" if f.has_skill else "no") if cohort == "ours" else ""]
             for market, cohort, f in fits]
    # Newest first, and never clear-then-write.
    tracking.safe_rewrite(w, [BETA_HEADER] + fresh + body[:MAX_ROWS])


def main() -> int:
    if "--if-stale" in sys.argv:
        days = int(sys.argv[sys.argv.index("--if-stale") + 1])
        gc = edges.get_client()
        newest, _ = latest_measured(gc)
        if newest:
            try:
                age = (date.today() - date.fromisoformat(newest)).days
            except ValueError:
                age = 999
            if age < days:
                print(f"beta audit measured {age}d ago (< {days}d) - skipping")
                return 0
    else:
        gc = edges.get_client()

    print("=" * 64)
    print("nfl_beta_audit.py - is the projection carrying any information?")
    print("=" * 64)
    fits = measure(gc)
    if not fits:
        print("nothing fittable yet (need n >= %d per market)" % MIN_N)
        return 0
    write_beta_tab(gc, fits)

    print(f"{'market':<13}{'cohort':<9}{'beta':>9}{'SE':>8}{'t':>7}"
          f"{'sigma':>9}{'n':>7}   stakes?")
    print("-" * 70)
    for market, cohort, f in fits:
        flag = ("YES" if f.has_skill else "no") if cohort == "ours" else "(want ~1.0)"
        print(f"{market:<13}{cohort:<9}{f.beta:>+9.3f}{f.se:>8.3f}{f.t:>+7.2f}"
              f"{f.sigma:>9.2f}{f.n:>7,}   {flag}")
    skilled = [m for m, c, f in fits if c == "ours" and f.has_skill]
    print()
    print(f"bar: t >= {MIN_BETA_T}.  clearing it: "
          f"{', '.join(skilled) if skilled else 'none'}")
    print(f"Written to '{BETA_TAB}'. CALIBRATION was NOT changed - that is the "
          f"owner's call.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
