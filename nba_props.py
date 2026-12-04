"""
nba_props.py — price NBA player props off Joe's MODEL-ONLY projections.

One ENTRY pass per game (~90 min before the official tip, after that game's
injury report, while Joe's sheet refreshes every 15 min) and one CLOSE pass
(~5 min before tip). Each pass is one Odds API call per game: 4 markets x 1
region = 4 credits. Every player-market is logged to the Projection Log whether
or not it qualifies; only the entry pass creates bets.

HOW A PROJECTION BECOMES A BET
------------------------------
1. Market mean (K): for each book, line + spread x z(no-vig over probability);
   median across books. This is what the books think the average is.
2. Level: Joe's model is re-levelled per stat to the market at RUNTIME
   (median K / model over this pass plus the last 7 days of the Projection
   Log) — never a hardcoded constant: a projection sheet can re-level itself on
   any refresh (the NFL lesson).
3. Shrink: used mean = K + 0.5 x (model - K). Joe's own testing found a 50/50
   blend of his model and the props most accurate for DFS — evidence the two
   carry about equal information — so the honest estimate sits half-way, and
   edges are measured from there. 0.5 is a documented starting value; the trial
   re-estimates it from results (slope of actual - market on model - market).
4. Probability: normal around the used mean with the stat's game-to-game spread
   (SD_FORM below, fitted from real box scores), with push handling for whole-
   number lines. Edge = our probability minus the book's no-vig probability;
   EV = return at the price actually offered. Best offer = highest EV.
5. Gates (logged with a reason, never silently dropped): not in Joe's sheet,
   questionable/doubtful/out, under 12 projected minutes, a role disagreement
   too large to be a projection nuance, and UNDERS on a team with a
   questionable 20-minute player (if he sits, teammates' minutes go up).
"""

import math
import statistics as st
from datetime import timedelta
from statistics import NormalDist

import requests

import nba_common as c
import nba_tracking as t

# ── Spread model ─────────────────────────────────────────────────────────────
# FITTED 2026-12-01 from sportsdataverse player box scores, 2024-25 + 2025-26
# regular seasons: 770 player-seasons with 20+ games and 12+ minutes a game
# (52,903 player-games). Per player-season mean and SD, then whichever form fit
# better (lower RMSE):
#   Points   linear  sd = 0.1957 * mean + 3.806   (r 0.79, rmse 0.92; sqrt 0.97)
#   Rebounds sqrt    sd = 1.210 * sqrt(mean)       (rmse 0.40; linear 0.41)
#   Assists  sqrt    sd = 1.141 * sqrt(mean)       (rmse 0.27; linear 0.30)
#   Threes   sqrt    sd = 1.090 * sqrt(mean)       (rmse 0.14; linear 0.22)
# Within-season SDs include role changes, which is right: Joe's minutes
# projection is itself uncertain. The trial checks calibration (do our 60%s
# win 60%?) and this gets re-fitted if they do not.
SD_FORM = {
    "Points": ("linear", 0.1957, 3.806),
    "Rebounds": ("sqrt", 1.210, 0.0),
    "Assists": ("sqrt", 1.141, 0.0),
    "Threes": ("sqrt", 1.090, 0.0),
}
# COUNT STATS ARE PRICED AS COUNTS. A normal curve is badly wrong at low means:
# "Over 0.5 threes" for a 0.62 mean reads 55.5% on a normal and 46% on a count
# distribution — opposite sides of the bet (found in the 2026-12-01 dry run).
# The sqrt fits above say variance = k x mean, which is a negative binomial
# (k > 1, a little more spread than Poisson) with k = coefficient squared.
# Points stay normal: at 10-30 a game the normal is accurate and the fit is linear.
DISPERSION = {"Rebounds": 1.210 ** 2, "Assists": 1.141 ** 2, "Threes": 1.090 ** 2}
SHRINK_W = 0.5

LEVEL_BAND = (0.85, 1.15)        # outside this, the factor is reported, not applied
MIN_LEVEL_SAMPLE = 12
MIN_MODEL_MINUTES = 12.0
UNSAFE_STATUS = {"Q", "D", "O", "GTD", "OUT", "QUESTIONABLE", "DOUBTFUL"}
Q_TEAMMATE_MINUTES = 20.0
# Role check: if Joe's points and the market's points imply different ROLES
# (starter vs bench, full minutes vs restriction), the disagreement is about
# news, not projection — skip rather than bet it (NFL uses 0.80-1.35).
ROLE_BAND_POINTS = (0.75, 1.33)
ROLE_MAX_Z = 1.0                 # any stat: model more than 1 game-SD from market

# WHAT QUALIFIES (v1, set 2026-12-01 from the first live slate, not results).
#
# A bet must be on the side Joe's model leans to, and is rated on the MODEL
# EDGE: our probability minus the market's own probability at that line, in
# percentage points. Price only decides where to place it (best EV among books
# on that side) and sets a floor (EV >= 3% at the price actually offered).
#
# Why model edge and not EV: the first live pass rated on EV >= 4% alone and
# tracked 51 of 205 props on 4 games (13 a game). Joe's model sits a median
# 2.0pp from the market on every stat — that is its NOISE FLOOR, and a bar
# barely above it bets the noise. NFL's rule is ~3x the noise floor
# (PROP_SCALE in nfl_props_model.py): 6pp here. On the same slate that tracks
# 17 bets on 8 player-games (~2 primaries a game, NFL runs ~3).
# Those first 51 bets are kept in Bet History as cohort "nba-props-v0".
#
# Starting values: the Projection Log keeps EVERY priced market with its model
# edge and EV, so the bar is re-cut on graded evidence after the trial.
MODEL_EDGE_SCALE = [(6.0, 0.3), (6.5, 0.4), (7.0, 0.5), (7.5, 0.6),
                    (8.0, 0.7), (9.0, 0.8), (10.0, 0.9), (12.0, 1.0)]
MIN_EV_PCT = 3.0
MIN_STARS_TO_TRACK = 3

# Credit guards. The plan is shared with NFL (20,000/month, resets on the 1st).
# NBA total = props, 4 passes x 4 credits a game (January: 236 games x 16 =
# ~3,800) + the totals tracker (~2,000: 64 one-credit checks a day).
#   2,500 -> 4,500 on 2026-12-01 when the totals tracker was added
#   4,500 -> 6,500 on 2026-12-02 when the two look passes were added (owner:
#            "utilize these credits as best I can"). December worst case with
#            NFL at its maximum: ~10,500 + ~5,200 = ~15,700 of 20,000.
NBA_MONTHLY_CAP = 6500
SHARED_RESERVE = 2000            # never spend NBA credits below this remaining

_N = NormalDist()


def stat_sd(bet_type: str, mean: float) -> float:
    form, a, b = SD_FORM[bet_type]
    m = max(float(mean), 0.1)
    sd = a * m + b if form == "linear" else a * m ** 0.5
    return max(sd, 0.4)


def _count_cdf(n: int, mu: float, k: float) -> float:
    """P(X <= n) for a count with mean mu and variance k*mu (negative binomial;
    Poisson when k <= 1)."""
    if n < 0:
        return 0.0
    mu = max(mu, 1e-6)
    if k <= 1.0001:
        term = math.exp(-mu)
        s = term
        for i in range(1, n + 1):
            term *= mu / i
            s += term
        return min(s, 1.0)
    r = mu / (k - 1.0)
    p = r / (r + mu)
    term = p ** r
    s = term
    for i in range(1, n + 1):
        term *= (i - 1 + r) / i * (1 - p)
        s += term
    return min(s, 1.0)


def outcome_probs(bet_type: str, mean: float, line: float) -> tuple[float, float]:
    """(P over wins, P under wins); whole-number lines can push."""
    whole = abs(line - round(line)) < 1e-9
    if bet_type == "Points":
        sd = stat_sd(bet_type, mean)
        if whole:
            return 1 - _N.cdf((line + 0.5 - mean) / sd), _N.cdf((line - 0.5 - mean) / sd)
        p_over = 1 - _N.cdf((line - mean) / sd)
        return p_over, 1 - p_over
    k = DISPERSION[bet_type]
    if whole:
        n = int(round(line))
        return 1 - _count_cdf(n, mean, k), _count_cdf(n - 1, mean, k)
    n = int(math.floor(line))
    p_under = _count_cdf(n, mean, k)
    return 1 - p_under, p_under


def implied_mean(bet_type: str, line: float, fair_over: float) -> float:
    """The mean at which our distribution agrees with the book's no-vig price."""
    lo, hi = 0.01, max(3.0 * line + 10.0, 5.0)
    for _ in range(50):
        mid = (lo + hi) / 2
        po, pu = outcome_probs(bet_type, mid, line)
        if (po / (po + pu) if po + pu > 0 else 0.5) < fair_over:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def units_for(model_edge_pp: float) -> float:
    u = 0.0
    for floor, units in MODEL_EDGE_SCALE:
        if model_edge_pp >= floor:
            u = units
    return u


def stars_for(units: float) -> int:
    return 5 if units >= 0.7 else 4 if units >= 0.5 else 3 if units >= 0.3 else 0


# ── Odds API ──────────────────────────────────────────────────────────────────
def fetch_props(api_key: str, event_id: str) -> tuple[dict | None, dict]:
    r = requests.get(f"{c.ODDS_BASE}/sports/{c.SPORT}/events/{event_id}/odds",
                     params={"apiKey": api_key, "markets": ",".join(c.PROP_MARKETS),
                             "bookmakers": c.BOOKS, "oddsFormat": "american",
                             "dateFormat": "iso"}, timeout=30)
    hdr = {k: r.headers.get(k) for k in ("x-requests-used", "x-requests-remaining",
                                         "x-requests-last")}
    if r.status_code in (404, 422):
        return None, hdr                       # event gone (started/postponed)
    r.raise_for_status()
    return r.json(), hdr


def parse_quotes(ev: dict) -> dict:
    """{(player, bet_type): {book: (line, over_price, under_price)}} — one main
    line per book (the most even-money one if a book lists several)."""
    out = {}
    for b in (ev or {}).get("bookmakers", []):
        for m in b.get("markets", []):
            bet_type = c.PROP_MARKETS.get(m.get("key"))
            if not bet_type:
                continue
            by = {}
            for o in m.get("outcomes", []):
                pt, pr = c.num(o.get("point")), c.num(o.get("price"))
                if pt is None or pr is None or o.get("name") not in ("Over", "Under"):
                    continue
                by.setdefault((str(o.get("description", "")).strip(), pt), {})[o["name"]] = pr
            for (player, pt), d in by.items():
                if not player or "Over" not in d or "Under" not in d:
                    continue
                io, iu = c.american_to_implied(d["Over"]), c.american_to_implied(d["Under"])
                cur = out.setdefault((player, bet_type), {}).get(b["key"])
                if cur is not None:
                    ci, cu = c.american_to_implied(cur[1]), c.american_to_implied(cur[2])
                    if abs(ci / (ci + cu) - 0.5) <= abs(io / (io + iu) - 0.5):
                        continue
                out[(player, bet_type)][b["key"]] = (pt, d["Over"], d["Under"])
    return out


def market_mean(bet_type: str, books: dict) -> tuple[float, float]:
    """(market mean, consensus line) from each book's line and no-vig price."""
    means, lines = [], []
    for line, po, pu in books.values():
        io, iu = c.american_to_implied(po), c.american_to_implied(pu)
        fair = min(max(io / (io + iu), 0.02), 0.98)
        means.append(implied_mean(bet_type, line, fair))
        lines.append(line)
    return st.median(means), st.median(lines)


# ── Level calibration ─────────────────────────────────────────────────────────
def recent_level_pairs(gc, days: int = 7) -> dict:
    """(market, model) pairs per stat from recent ENTRY passes in the Projection
    Log — pooled with this pass so the level is measured on a slate, not one game."""
    ws = c.fresh(c.open_tab(gc, t.PROJECTION_LOG_TAB, t.PROJECTION_LOG_HEADER))
    n = ws.row_count
    start = max(2, n - 12000)
    vals = ws.get(f"A{start}:{t.PROJECTION_LOG_LAST_COL}{n}", value_render_option="UNFORMATTED_VALUE")
    h = t.PROJECTION_LOG_HEADER
    ix = {k: i for i, k in enumerate(h)}
    cutoff = (c.now_utc().astimezone(c.ET) - timedelta(days=days)).strftime("%Y-%m-%d")
    out = {}
    for r in vals:
        r = list(r) + [""] * (len(h) - len(r))
        if str(r[ix["Pass"]]) != "entry" or str(r[ix["Date"]]) < cutoff:
            continue
        k, m = c.num(r[ix["Market Mean"]]), c.num(r[ix["Model Mean"]])
        if k and m and m > 0:
            out.setdefault(str(r[ix["Bet Type"]]), []).append((k, m))
    return out


def level_factors(pairs: dict) -> dict:
    """Per stat: {'measured', 'n', 'applied'} — median(market / model)."""
    out = {}
    for bet_type in c.PROP_MARKETS.values():
        ps = [k / m for k, m in pairs.get(bet_type, []) if m > 0]
        if len(ps) < MIN_LEVEL_SAMPLE:
            out[bet_type] = {"measured": None, "n": len(ps), "applied": 1.0}
            continue
        f = st.median(ps)
        ok = LEVEL_BAND[0] <= f <= LEVEL_BAND[1]
        out[bet_type] = {"measured": round(f, 4), "n": len(ps), "applied": round(f, 4) if ok else 1.0}
    return out


# ── Pricing ───────────────────────────────────────────────────────────────────
def price_event(ev: dict, quotes: dict, joe: dict) -> list[dict]:
    """Every player-market in one game, with model, market, gates and best offer.
    Level factor and shrink are applied later (they need the whole pass)."""
    teams = {ev["home"], ev["away"]}
    # Teams with a questionable/doubtful rotation player (for the Unders gate).
    shaky = set()
    for (nm, team), row in joe["model"].items():
        if team in teams and str(row.get("Status", "")).strip().upper() in UNSAFE_STATUS \
                and (c.num(row.get("Min"), 0) or 0) >= Q_TEAMMATE_MINUTES:
            shaky.add(team)
    out = []
    for (player, bet_type), books in quotes.items():
        key = c.norm_name(player)
        row = team = None
        for tm in teams:
            if (key, tm) in joe["model"]:
                row, team = joe["model"][(key, tm)], tm
                break
        k, cons = market_mean(bet_type, books)
        item = {"event": ev, "player": player, "bet_type": bet_type, "team": team or "",
                "books": books, "market_mean": k, "consensus_line": cons, "reason": ""}
        if row is None:
            item["reason"] = "not in Joe's sheet"
            out.append(item)
            continue
        blend = joe["blend"].get((key, team), {})
        col = c.STAT_COL[bet_type]
        item.update({"status": str(row.get("Status", "")).strip(),
                     "minutes": c.num(row.get("Min")),
                     "model_mean": c.num(row.get(col)),
                     "blend_mean": c.num(blend.get(col))})
        out.append(item)
    # player-level role check on points, applied to all that player's markets
    role_off = set()
    for it in out:
        if it["bet_type"] == "Points" and it.get("model_mean") and it["market_mean"] > 0:
            ratio = it["model_mean"] / it["market_mean"]
            if not ROLE_BAND_POINTS[0] <= ratio <= ROLE_BAND_POINTS[1]:
                role_off.add(it["player"])
    for it in out:
        if it["reason"]:
            continue
        status = it["status"].upper()
        if it.get("model_mean") is None:
            it["reason"] = "no model value"
        elif status in UNSAFE_STATUS:
            it["reason"] = f"status {it['status']}"
        elif (it.get("minutes") or 0) < MIN_MODEL_MINUTES:
            it["reason"] = "under 12 projected minutes"
        elif it["player"] in role_off:
            it["reason"] = "role mismatch (points)"
        it["shaky_team"] = it["team"] in shaky
    return out


def finish_pricing(items: list[dict], factors: dict) -> None:
    """Apply level + shrink, then find the best-EV offer; mutates items."""
    for it in items:
        it.update({"level": None, "used_mean": None, "best": None})
        if it["reason"] or it.get("model_mean") is None:
            continue
        f = factors[it["bet_type"]]["applied"]
        m = it["model_mean"] * f
        k = it["market_mean"]
        sd_k = stat_sd(it["bet_type"], k)
        it["level"] = f
        if abs(m - k) / sd_k > ROLE_MAX_Z:
            it["reason"] = "role mismatch (stat)"
            continue
        mu = k + SHRINK_W * (m - k)
        it["used_mean"] = mu
        if abs(mu - k) < 1e-9:
            it["reason"] = "no model lean"
            continue
        # Only the side the MODEL leans to — see the qualification note above.
        direction = "Over" if mu > k else "Under"
        if direction == "Under" and it.get("shaky_team"):
            it["reason"] = "Under on a team with a questionable rotation player"
            continue
        best = None
        for book, (line, po, pu) in it["books"].items():
            io, iu = c.american_to_implied(po), c.american_to_implied(pu)
            p_over, p_under = outcome_probs(it["bet_type"], mu, line)
            k_over, k_under = outcome_probs(it["bet_type"], k, line)
            if direction == "Over":
                price, p_win, p_lose, imp, k_win, k_lose = po, p_over, p_under, io, k_over, k_under
            else:
                price, p_win, p_lose, imp, k_win, k_lose = pu, p_under, p_over, iu, k_under, k_over
            ev = p_win * c.profit_per_unit(price) - p_lose
            cond = p_win / (p_win + p_lose) if p_win + p_lose > 0 else 0.0
            k_cond = k_win / (k_win + k_lose) if k_win + k_lose > 0 else 0.0
            cand = {"direction": direction, "line": line, "price": price, "book": book,
                    "our_prob": cond, "fair_prob": imp / (io + iu),
                    "edge_pp": (cond - imp / (io + iu)) * 100,
                    "model_edge_pp": (cond - k_cond) * 100, "ev_pct": ev * 100}
            if best is None or cand["ev_pct"] > best["ev_pct"]:
                best = cand
        best["books_at_line"] = sum(1 for (ln, _, _) in it["books"].values()
                                    if abs(ln - best["line"]) < 1e-9)
        best["units"] = units_for(best["model_edge_pp"]) if best["ev_pct"] >= MIN_EV_PCT else 0.0
        best["stars"] = stars_for(best["units"])
        it["best"] = best


# ── Passes ────────────────────────────────────────────────────────────────────
def nba_credits_this_month(gc) -> int:
    header, rows = c.read_rows(c.open_tab(gc, t.RUNS_TAB, t.RUNS_HEADER))
    ix = {h: i for i, h in enumerate(header)}
    month = c.now_utc().astimezone(c.ET).strftime("%Y-%m")
    return int(sum(c.num(r[ix["Credits This Call"]], 0) or 0 for r in rows
                   if str(r[ix["Time (ET)"]])[:7] == month))


def run_pass(gc, api_key: str, events: list[dict], pass_name: str,
             cached: dict | None = None, write: bool = True) -> dict:
    """
    One pass over the given games. `cached` maps event_id -> props JSON for a
    no-credit dry run; write=False prints instead of logging.

      look-am  11:20 AM Eastern       record only — no bets (games tipping 4:25 PM+, 5-22 Dec)
      look-4h  ~4 hours before tip    record only — no bets
      entry    ~90 min before tip     the only pass that creates bets
      look-30  ~30 min before tip     record only — no bets
      close    ~5 min before tip      the closing line, and Joe's latest minutes

    The two LOOK passes were added 2026-12-02 (owner: use the spare credits for
    the best model): with prices at four points before tip, the trial can show
    WHEN our edge is biggest — when subscribers should bet — instead of only
    measuring the one time we picked. ~8 credits a game, ~1,600 a month.
    """
    assert pass_name in t.PASS_NAMES
    summary = {"events": 0, "credits": 0, "priced": 0, "qualified": 0, "added": 0}
    if not events:
        return summary
    if cached is None:
        spent = nba_credits_this_month(gc)
        if spent + 4 * len(events) > NBA_MONTHLY_CAP:
            print(f"  [credits] NBA month-to-date {spent} + {4 * len(events)} would pass the "
                  f"{NBA_MONTHLY_CAP} cap — skipping this {pass_name} pass")
            t.append_runs(gc, [[c.fmt_et(c.now_utc()), "skipped", ev["event_id"], ev["game"],
                                c.fmt_et(ev["tip_utc"]), 0, "", "", 0, 0, 0, 0, "", "",
                                f"{pass_name} skipped: NBA monthly cap"] for ev in events])
            return summary

    joe = c.read_joe(gc)
    snap = c.now_utc()
    local = snap.astimezone(c.ET)
    per_event, all_items = [], []
    for ev in events:
        if cached is not None:
            data, hdr = cached.get(ev["event_id"]), {"x-requests-last": "0"}
        else:
            data, hdr = fetch_props(api_key, ev["event_id"])
            remaining = c.num(hdr.get("x-requests-remaining"))
            if remaining is not None and remaining < SHARED_RESERVE:
                print(f"  [credits] shared plan down to {remaining:.0f} — stopping NBA pulls")
                per_event.append((ev, {}, hdr, []))
                break
        quotes = parse_quotes(data) if data else {}
        items = price_event(ev, quotes, joe) if quotes else []
        per_event.append((ev, quotes, hdr, items))
        all_items += items

    pairs = recent_level_pairs(gc) if write else {}
    for it in all_items:
        if not it["reason"] and it.get("model_mean"):
            pairs.setdefault(it["bet_type"], []).append((it["market_mean"], it["model_mean"]))
    factors = level_factors(pairs)
    finish_pricing(all_items, factors)
    fstr = " ".join(f"{k[:3]}={v['applied']:.3f}(n{v['n']})" for k, v in factors.items())

    proj_rows, line_rows, candidates = [], [], []
    stamp = c.iso_utc(snap)
    for ev, quotes, hdr, items in per_event:
        tip_et = c.fmt_et(ev["tip_utc"])
        # Line Log: every distinct line, best price at it, per side.
        for (player, bet_type), books in quotes.items():
            for direction, idx in (("Over", 1), ("Under", 2)):
                by_line = {}
                for book, q in books.items():
                    by_line.setdefault(q[0], {})[book] = q[idx]
                for line, bq in by_line.items():
                    bb, bp = max(bq.items(), key=lambda kv: kv[1])
                    line_rows.append([stamp, pass_name, ev["event_id"], ev["game"], tip_et,
                                      c.iso_utc(ev["tip_utc"]), player, bet_type,
                                      f"{player} {direction}", line, bp, bb, len(bq)])
        n_q = 0
        for it in items:
            b = it.get("best") or {}
            qualified = (pass_name == "entry" and not it["reason"]
                         and b.get("stars", 0) >= MIN_STARS_TO_TRACK)
            reason = it["reason"] or ("" if qualified else
                                      ("below threshold" if pass_name == "entry"
                                       else f"{pass_name} pass (no bets)"))
            n_q += qualified
            proj_rows.append([
                local.strftime("%Y-%m-%d"), local.strftime("%H:%M"), pass_name, ev["event_id"],
                ev["game"], tip_et, it["player"], it.get("team", ""), it["bet_type"],
                it.get("status", ""), it.get("minutes"), it.get("model_mean"), it.get("blend_mean"),
                round(it["market_mean"], 3), it.get("level"),
                None if it.get("used_mean") is None else round(it["used_mean"], 3),
                it["consensus_line"], len(it["books"]), b.get("direction", ""), b.get("line"),
                b.get("price"), b.get("book", ""),
                None if not b else round(b["our_prob"], 4), None if not b else round(b["fair_prob"], 4),
                None if not b else round(b["edge_pp"], 2),
                None if not b else round(b["model_edge_pp"], 2),
                None if not b else round(b["ev_pct"], 2),
                b.get("stars", 0), b.get("units", 0), "TRUE" if qualified else "FALSE", reason])
            if qualified:
                candidates.append({
                    "event_id": ev["event_id"], "espn_id": ev.get("espn_id", ""), "game": ev["game"],
                    "tip_utc": ev["tip_utc"], "player": it["player"], "team": it["team"],
                    "bet_type": it["bet_type"], "direction": b["direction"], "line": b["line"],
                    "consensus_line": it["consensus_line"], "books_at_line": b["books_at_line"],
                    "price": b["price"], "book": b["book"], "stars": b["stars"], "units": b["units"],
                    "model_mean": it["model_mean"], "market_mean": round(it["market_mean"], 3),
                    "used_mean": round(it["used_mean"], 3), "our_prob": round(b["our_prob"], 4),
                    "fair_prob": round(b["fair_prob"], 4), "edge_pp": round(b["edge_pp"], 2),
                    "model_edge_pp": round(b["model_edge_pp"], 2),
                    "ev_pct": round(b["ev_pct"], 2), "minutes": it.get("minutes"),
                    "status": it.get("status", "")})
        matched = sum(1 for it in items if it["reason"] != "not in Joe's sheet")
        priced = sum(1 for it in items if it.get("best"))
        summary["events"] += 1
        summary["credits"] += int(c.num(hdr.get("x-requests-last"), 0) or 0)
        summary["priced"] += priced
        summary["qualified"] += n_q
        ev["_run"] = [c.fmt_et(snap), pass_name, ev["event_id"], ev["game"], tip_et,
                      int(c.num(hdr.get("x-requests-last"), 0) or 0), hdr.get("x-requests-used", ""),
                      hdr.get("x-requests-remaining", ""), len(items), matched, priced, n_q, fstr,
                      joe["updated"], "" if quotes else "no props returned"]

    if not write:
        summary.update({"proj_rows": proj_rows, "line_rows": line_rows,
                        "candidates": candidates, "factors": factors})
        return summary

    t.append_line_log(gc, line_rows)
    t.append_projection_log(gc, proj_rows)
    if pass_name == "entry":
        res = t.upsert_bet_history(gc, candidates)
        summary["added"] = res["added"]
        t.rebuild_board(gc)
    elif pass_name == "close":
        mins = {k[0]: c.num(v.get("Min")) for k, v in joe["model"].items()}
        for ev, *_ in per_event:
            t.record_close_minutes(gc, ev["event_id"], mins)
    # look passes: the Line Log and Projection Log rows above are the whole point
    # Runs rows LAST: they are the idempotency marker, so they must only exist
    # once everything above has been written.
    t.append_runs(gc, [ev.pop("_run") for ev, *_ in per_event if "_run" in ev])
    if joe["unknown_teams"]:
        print(f"  [warn] Joe's sheet has unknown team codes: {sorted(joe['unknown_teams'])}")
    print(f"  {pass_name}: {summary['events']} game(s), {summary['credits']} credits, "
          f"{summary['priced']} priced, {summary['qualified']} qualified, "
          f"{summary['added']} new bet(s) | level {fstr}")
    return summary
