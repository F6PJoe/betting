"""
nfl_edge_calibration.py — turn a raw model-minus-market difference into an
honest win probability, an expected value, and a stake.

WHY THIS EXISTS (2026-12-02)
----------------------------
The model sized bets straight off the raw edge: |projection - line| went into a
hand-written table (GAME_TOTAL_SCALE and friends in nfl_analyze_edges.py) that
mapped points of disagreement to units, and units to 3/4/5 stars. Those tables
carried the comment "Year 1 beta -- NOT yet performance-validated ...
recalibrate off the Performance tab once ~30+ graded bets per type exist."

After 1,778 graded primary bets they were tested, and the result was not that
the scale needed adjusting. Regressing realised return on claimed Edge % gives
a slope of +0.0005 per percentage point (t = +0.14, n = 1,778): a bet the model
calls a 9% edge performs exactly like one it calls 6%. The edge number carries
no information about the outcome.

THE DIAGNOSTIC THAT MATTERS
---------------------------
For each market, regress what actually happened on what we claimed, both
measured relative to the market line:

    y = actual - line          x = our projection - line
    y = alpha + beta * x + e

beta is the fraction of our claimed edge that shows up in reality. beta = 1
means the projection is worth its face value; beta = 0 means the market line
already contains everything we know. sigma, the residual SD, is what converts
an edge in points into a probability.

Fitted 2026-12-02 on two independent samples -- Bet History (bets we placed,
selected on |edge|) and the Projection Log joined to nflverse results (every
opinion we logged, unselected). They agree:

    market line -> actual total   beta +1.198  t +5.01  r +0.353   <- CONTROL
    Game Total                    beta -0.275  t -1.61             (n=179)
    Spread                        beta -0.083  t -0.47             (n=179)
    Team Total                    beta -0.135  t -1.15             (n=226)
    Pass Yds                      beta +0.068  t +0.50             (n=179)
    Rec Yds                       beta -0.055  t -0.21             (n=139)
    Receptions                    beta +0.022  t +0.13             (n=350)
    Rush Yds                      beta +0.056  t +0.22             (n=122)
    Pass TDs                      beta +0.801  t +0.93             (n=56)

The control is the point: the market line predicts outcomes exactly as it
should, so the data, the join and the method are all sound. Against that, not
one of our own markets shows a beta distinguishable from zero, and most point
the wrong way.

WHAT THAT MEANS FOR SIZING
--------------------------
It is not a scaling problem, so this module does not rescale. It shrinks the
raw edge by the measured beta and then refuses to stake when the fit shows no
demonstrated skill. With the current fits that means no market qualifies, which
is the correct output, not a bug -- see SHADOW_ONLY below for why that is a
decision for the owner rather than something this module imposes.

Even the optimistic end of the evidence says the same thing. Game Total's beta
is -0.275 +/- 0.171, so the 95% interval tops out near +0.06. At beta = 0.06,
a mean claimed edge of 3.93 points becomes a real edge of 0.24 against a
residual SD of 13.4 -- a 50.7% win rate, against the 52.4% a -110 price needs.
The data does not merely fail to find an edge; it rules out one big enough to
beat the vig.

HOW TO USE IT ONCE A PROJECTION HAS SKILL
-----------------------------------------
Nothing here is specific to today's numbers. Re-run refit() after any change to
the projection engine; if a market's beta becomes significantly positive, that
market starts qualifying automatically, sized by expected value rather than by
a hand-written table.
"""

import math
from dataclasses import dataclass

# ── Safety switch ───────────────────────────────────────────────────────────
# True  = compute and record what this module would stake, change nothing live.
# False = let it size real bets.
#
# It ships True on purpose. Switching it off with the current fits would stop
# the model staking anything at all, and taking the whole card off the board is
# the owner's call, not a side effect of a calibration commit.
SHADOW_ONLY = True

# A market only earns a stake if its beta is positive by this many standard
# errors. 2.0 is the ordinary 95% bar. Below it we cannot distinguish the
# projection from the market line, and betting into the vig on an edge we
# cannot demonstrate is how the first 1,778 bets went.
MIN_BETA_T = 2.0

# Fraction of full Kelly. Full Kelly is far too aggressive for an edge measured
# this noisily; quarter-Kelly is the usual compromise and keeps the bankroll
# intact through a bad run like 2 Nov (-27.55u in one week).
KELLY_FRACTION = 0.25
MAX_UNITS = 1.0
MIN_UNITS = 0.1

# Kelly returns a FRACTION OF BANKROLL; the model talks in units of 0.3-1.0.
# One unit is taken as 1% of bankroll, the usual convention, so a quarter-Kelly
# stake of 0.0137 of bankroll becomes 1.37 units and then clamps to MAX_UNITS.
#
# That constant is not arbitrary — it is what makes the new sizing land on the
# same scale the old tables used, so the two can be compared honestly during
# the shadow period. At a -110 price it gives 0.33u at a 53% win rate and hits
# the 1.0 cap around 55%, against the old tables' 0.3-1.0 over a range of raw
# point edges. Change this and every historical unit figure stops being
# comparable, so change it deliberately or not at all.
UNIT_AS_BANKROLL_FRACTION = 0.01

# Minimum expected value, per unit staked, to bother. Covers the fact that beta
# and sigma are themselves estimates.
MIN_EV = 0.01


@dataclass(frozen=True)
class Fit:
    """One market's measured relationship between claimed and realised edge."""
    beta: float        # fraction of the claimed edge that is real
    se: float          # standard error of beta
    sigma: float       # residual SD, in the market's own units
    n: int
    source: str

    @property
    def t(self) -> float:
        return self.beta / self.se if self.se else 0.0

    @property
    def has_skill(self) -> bool:
        return self.t >= MIN_BETA_T

    @property
    def beta_optimistic(self) -> float:
        """Upper end of the 95% interval — the most generous reading."""
        return self.beta + 1.96 * self.se


# Fitted 2026-12-02. Game Total and Spread come from the UNSELECTED Projection
# Log joined to nflverse results; the rest from Bet History, which is selected
# on |edge| (harmless for an OLS slope, but worth recording).
CALIBRATION: dict[str, Fit] = {
    "Game Total": Fit(-0.275, 0.171, 13.40, 179, "projection log + nflverse"),
    "Spread":     Fit(-0.083, 0.178, 12.06, 179, "projection log + nflverse"),
    "Team Total": Fit(-0.135, 0.117, 8.78, 226, "bet history"),
    "Pass Yds":   Fit(+0.068, 0.135, 72.22, 179, "bet history"),
    "Rec Yds":    Fit(-0.055, 0.258, 37.98, 139, "bet history"),
    "Receptions": Fit(+0.022, 0.171, 2.25, 350, "bet history"),
    "Rush Yds":   Fit(+0.056, 0.260, 36.83, 122, "bet history"),
    "Pass TDs":   Fit(+0.801, 0.863, 1.19, 56, "bet history"),
}

# Moneyline and Anytime TD are priced as probabilities rather than as a number
# of points, so the same regression does not apply. They are left out until
# they get their own fit rather than being given a borrowed one.
UNFITTED = ("Moneyline", "Anytime TD")


def american_to_implied(price: float) -> float:
    """American odds -> implied probability, including the book's margin."""
    price = float(price)
    if price >= 100:
        return 100.0 / (price + 100.0)
    return abs(price) / (abs(price) + 100.0)


def american_to_decimal_profit(price: float) -> float:
    """Profit per 1 unit staked if the bet wins."""
    price = float(price)
    return price / 100.0 if price >= 100 else 100.0 / abs(price)


def normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def win_probability(bet_type: str, raw_edge: float,
                    optimistic: bool = False) -> float | None:
    """P(this bet wins), from the SHRUNK edge.

    raw_edge is signed toward the side we are backing: projection - line for an
    over, line - projection for an under, so a positive number always means
    "the model likes this side".

    Returns None for a market with no fit, rather than a guess.
    """
    fit = CALIBRATION.get(bet_type)
    if fit is None:
        return None
    beta = fit.beta_optimistic if optimistic else fit.beta
    real_edge = beta * raw_edge
    return normal_cdf(real_edge / fit.sigma) if fit.sigma else None


def expected_value(p_win: float, price: float) -> float:
    """EV per unit staked. +0.05 means a nickel back on every unit risked."""
    return p_win * american_to_decimal_profit(price) - (1.0 - p_win)


def kelly_units(p_win: float, price: float) -> float:
    """Fractional-Kelly stake, clamped to the model's unit range."""
    b = american_to_decimal_profit(price)
    if b <= 0:
        return 0.0
    full = (p_win * b - (1.0 - p_win)) / b     # fraction of bankroll
    if full <= 0:
        return 0.0
    u = round(full * KELLY_FRACTION / UNIT_AS_BANKROLL_FRACTION, 2)
    if u < MIN_UNITS:
        return 0.0
    return min(u, MAX_UNITS)


def size_bet(bet_type: str, raw_edge: float, price: float) -> dict:
    """The whole decision for one opinion.

    Always returns a dict with a `reason`, so a declined bet says why rather
    than vanishing. `units` is what WOULD be staked; callers must respect
    SHADOW_ONLY before acting on it.
    """
    out = {"bet_type": bet_type, "raw_edge": raw_edge, "price": price,
           "units": 0.0, "p_win": None, "ev": None, "qualifies": False,
           "shadow_only": SHADOW_ONLY, "reason": ""}

    fit = CALIBRATION.get(bet_type)
    if fit is None:
        out["reason"] = (f"{bet_type} has no fitted beta "
                         f"({'priced as a probability' if bet_type in UNFITTED else 'unknown market'})")
        return out

    if not fit.has_skill:
        out["reason"] = (f"beta {fit.beta:+.3f} (t {fit.t:+.2f}, n {fit.n}) is "
                         f"not distinguishable from zero — the market line "
                         f"already contains everything this projection knows")
        # Still report what the numbers would be, for the shadow record.
        p = win_probability(bet_type, raw_edge)
        out["p_win"] = p
        out["ev"] = expected_value(p, price) if p is not None else None
        return out

    p = win_probability(bet_type, raw_edge)
    if p is None:
        out["reason"] = "no residual SD for this market"
        return out
    ev = expected_value(p, price)
    out["p_win"], out["ev"] = p, ev

    if ev < MIN_EV:
        out["reason"] = f"EV {ev:+.3f}/unit below the {MIN_EV:+.2f} floor"
        return out

    u = kelly_units(p, price)
    if u <= 0:
        out["reason"] = "Kelly stake rounds below the minimum"
        return out

    out["units"], out["qualifies"] = u, True
    out["reason"] = (f"beta {fit.beta:+.3f} (t {fit.t:+.2f}) -> P(win) "
                     f"{p*100:.1f}%, EV {ev:+.3f}/unit")
    return out


def stars_from_ev(ev: float) -> int:
    """Stars from expected value, not from raw disagreement with the market.

    Deliberately flat-ish: the old 3/4/5 tiers did not separate (3-star -3.9%,
    4-star -7.4%, 5-star -0.7% over the season), because they were buckets of a
    number that carried no signal. These buckets are of EV, so they mean
    something the moment beta is real — but they stay coarse until there is
    evidence they rank.
    """
    if ev >= 0.08:
        return 5
    if ev >= 0.04:
        return 4
    if ev >= MIN_EV:
        return 3
    return 0


# ── Re-fitting ──────────────────────────────────────────────────────────────

def refit(season: int = 2026, verbose: bool = True) -> dict[str, Fit]:
    """Re-measure beta and sigma from the sheets. Prints; does not write.

    Deliberately does not rewrite CALIBRATION. A calibration constant changing
    itself behind the owner's back is exactly what the "audits are for review,
    not auto-implementation" rule exists to prevent. Run it, read it, and paste
    the numbers in with a dated comment if they should change.
    """
    import nfl_analyze_edges as edges
    import nfl_bet_tracking as tracking
    import nfl_schedule as nfl

    gc = edges.get_client()
    abbr = edges.TEAM_NAME_TO_ABBR

    sched = nfl.import_schedules([season])
    sched = sched[(sched["game_type"] == "REG") & sched["home_score"].notna()]
    by_pair: dict[tuple, list] = {}
    for _, g in sched.iterrows():
        by_pair.setdefault((g["away_team"], g["home_team"]), []).append(
            (g["gameday"], float(g["away_score"]), float(g["home_score"])))

    vals = edges.ws(gc, edges.NFL_SHEET_ID,
                    tracking.PROJECTION_LOG_TAB).get_all_values()
    ix = {h: i for i, h in enumerate(vals[0])}

    def cell(r, c):
        try:
            return str(r[ix[c]]).strip()
        except Exception:
            return ""

    def num(r, c):
        s = cell(r, c).replace("%", "")
        try:
            return float(s) if s else None
        except ValueError:
            return None

    seen: dict[tuple, tuple] = {}
    for r in vals[1:]:
        name = cell(r, "Game")
        if " @ " not in name:
            continue
        a, h = (x.strip() for x in name.split(" @ ", 1))
        pair = (abbr.get(a), abbr.get(h))
        if not all(pair):
            continue
        key = (pair, cell(r, "Bet Type"), cell(r, "Side"))
        d = cell(r, "Date")
        if key not in seen or d < seen[key][0]:
            seen[key] = (d, r)

    def ols(points):
        n = len(points)
        if n < 25:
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
        return Fit(beta, sigma / math.sqrt(sxx), sigma, n, "refit")

    fits: dict[str, Fit] = {}
    for bt in ("Game Total", "Spread"):
        pts = []
        for (pair, t, side), (d, r) in seen.items():
            if t != bt:
                continue
            proj, line = num(r, "Our Projection"), num(r, "Consensus Line")
            games = by_pair.get(pair)
            if proj is None or line is None or not games:
                continue
            cand = [g for g in games if g[0] >= d] or games
            _, away, home = cand[0]
            if bt == "Game Total":
                pts.append((proj - line, (away + home) - line))
            else:
                side_abbr = abbr.get(side)
                if side_abbr == pair[0]:
                    margin = away - home
                elif side_abbr == pair[1]:
                    margin = home - away
                else:
                    continue
                pts.append((proj + line, margin + line))
        fit = ols(pts)
        if fit:
            fits[bt] = fit

    if verbose:
        print(f"{'market':<14}{'beta':>9}{'SE':>8}{'t':>7}{'sigma':>8}{'n':>6}"
              f"   skill?")
        for bt, fit in fits.items():
            print(f"{bt:<14}{fit.beta:>+9.3f}{fit.se:>8.3f}{fit.t:>+7.2f}"
                  f"{fit.sigma:>8.2f}{fit.n:>6}   "
                  f"{'YES' if fit.has_skill else 'no'}")
        print("\nNothing was written. Paste these in with a dated comment if "
              "they should replace the constants above.")
    return fits


if __name__ == "__main__":
    import sys
    if "--refit" in sys.argv:
        refit()
    else:
        print(__doc__)
        print(f"SHADOW_ONLY = {SHADOW_ONLY}   MIN_BETA_T = {MIN_BETA_T}\n")
        print(f"{'market':<14}{'beta':>9}{'t':>7}{'n':>6}   stakes?")
        for bt, fit in CALIBRATION.items():
            print(f"{bt:<14}{fit.beta:>+9.3f}{fit.t:>+7.2f}{fit.n:>6}   "
                  f"{'YES' if fit.has_skill else 'no'}")
