"""
nba_totals_backtest.py — could a model WE build beat the NBA closing line on
game totals (and spreads)? Research only: zero Odds API credits, nothing written
to any sheet. Approved by the owner 2026-12-01, with the shared expectation that
player props are the likelier edge.

WHY THIS TEST EXISTS
--------------------
Joe's projections cannot answer it: even his model-only tab sums to the
DraftKings game total and spread within 0.13 points on average (6 of 6 games,
1 Dec 2026). So any game-level opinion has to be our own, and it should prove
itself on past games BEFORE a single credit is spent on it.

INPUTS (free, cached in .nba_cache/, which git ignores)
  * sportsdataverse team box scores, 2024-25 to date (points, FGA, FTA, OREB,
    turnovers -> possessions) and schedules (periods played -> overtime)
  * DraftKings OPENING and CLOSING total and spread for every game, which ESPN
    keeps on its odds feed (~7 KB a game)

MODEL (walk-forward: every prediction uses ONLY games played before that day)
  points per possession = league + offence(team) - defence(opponent)
                          +/- home edge + back-to-back effects
  possessions per 48    = league pace + pace(team) + pace(opponent)
  fitted each day by recency-weighted ridge regression (shrinks every team
  toward average, so early-season ratings are not taken at face value);
  total = possessions x (ppp home + ppp away), scaled for average overtime.
  Two settings (recency half-life, shrinkage) are chosen on 2025-26 only and
  then frozen for 2026-27, so this season is a genuine out-of-sample test.

WHAT COUNTS AS EVIDENCE
  1. Does the line MOVE toward us?  slope of (close - open) on (model - open)
  2. Do we know something the CLOSE does not?  slope of (actual - close) on
     (model - close)
  3. Betting at the OPEN line when we disagree by k points: win %, ROI at the
     real DraftKings prices, and closing line value.
  Breakeven at -110 is 52.4%.

    python nba_totals_backtest.py --fetch     # download / refresh inputs (free)
    python nba_totals_backtest.py             # run the test from the cache
"""

import argparse
import json
import math
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, ".nba_cache")
SDV = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
ODDS_URL = ("https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/events/"
            "{gid}/competitions/{gid}/odds")
UA = {"User-Agent": "Mozilla/5.0 (compatible; nba-model)"}
BOX_SEASONS = (2025, 2026, 2027)       # 2024-25 only warms the ratings up
TEST_SEASONS = (2026, 2027)            # 2025-26 (tuning) and 2026-27 (out of sample)
ODDS_FILE = os.path.join(CACHE, "espn_dk_odds.jsonl")


# ── Inputs ────────────────────────────────────────────────────────────────────
def fetch_inputs() -> None:
    os.makedirs(CACHE, exist_ok=True)
    for y in BOX_SEASONS:
        for tag, name in (("espn_nba_team_boxscores", f"team_box_{y}.csv"),
                          ("espn_nba_schedules", f"nba_schedule_{y}.csv")):
            r = requests.get(f"{SDV}/{tag}/{name}", headers=UA, timeout=120)
            r.raise_for_status()
            open(os.path.join(CACHE, name), "wb").write(r.content)
            print(f"  {name}: {len(r.content):,} bytes")
    games = load_games()
    want = games[games.season.isin(TEST_SEASONS) & (games.season_type == 2)].game_id.tolist()
    have = set(load_odds())
    todo = [g for g in want if g not in have]
    print(f"  ESPN odds: {len(have)} cached, fetching {len(todo)}")

    def one(gid):
        try:
            r = requests.get(ODDS_URL.format(gid=gid), headers=UA, timeout=20)
            return gid, (r.json() if r.ok else None)
        except Exception:                                # noqa: BLE001
            return gid, None

    with open(ODDS_FILE, "a", encoding="utf-8") as f, ThreadPoolExecutor(6) as pool:
        for i, (gid, data) in enumerate(pool.map(one, todo), 1):
            f.write(json.dumps({"game_id": gid, "parsed": parse_odds(data)}) + "\n")
            if i % 200 == 0:
                print(f"    {i}/{len(todo)}")


def _num(v):
    try:
        f = float(str(v).replace("+", "").replace("o", "").replace("u", ""))
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def parse_odds(data) -> dict | None:
    """DraftKings open/close total, home spread and prices from ESPN's odds feed."""
    if not data:
        return None
    items = data.get("items") or []
    it = next((x for x in items if (x.get("provider") or {}).get("name") == "DraftKings"),
              items[0] if items else None)
    if not it:
        return None
    out = {}
    for when in ("open", "close"):
        blk = it.get(when) or {}
        out[f"total_{when}"] = _num(((blk.get("total") or {}).get("american")))
        out[f"over_{when}"] = _num(((blk.get("over") or {}).get("american")))
        out[f"under_{when}"] = _num(((blk.get("under") or {}).get("american")))
        for side in ("home", "away"):
            s = ((it.get(f"{side}TeamOdds") or {}).get(when) or {})
            out[f"{side}_spread_{when}"] = _num((s.get("pointSpread") or {}).get("american"))
            out[f"{side}_spread_odds_{when}"] = _num((s.get("spread") or {}).get("american"))
    return out


def load_odds() -> dict:
    out = {}
    if os.path.exists(ODDS_FILE):
        for line in open(ODDS_FILE, encoding="utf-8"):
            rec = json.loads(line)
            out[int(rec["game_id"])] = rec["parsed"]
    return out


def load_games() -> pd.DataFrame:
    """One row per game: teams, points, possessions, minutes, ET date."""
    frames = [pd.read_csv(os.path.join(CACHE, f"team_box_{y}.csv"), low_memory=False)
              for y in BOX_SEASONS]
    b = pd.concat(frames)
    b = b[b.season_type.isin([2, 3])].copy()
    tov = b["total_turnovers"].fillna(b["turnovers"])
    b["poss"] = b.field_goals_attempted - b.offensive_rebounds + tov + 0.44 * b.free_throws_attempted
    home = b[b.team_home_away == "home"].set_index("game_id")
    away = b[b.team_home_away == "away"].set_index("game_id")
    g = home[["season", "season_type", "game_date", "team_id", "team_score", "poss"]].join(
        away[["team_id", "team_score", "poss"]], rsuffix="_a", how="inner")
    g = g.rename(columns={"team_id": "home", "team_score": "pts_h", "poss": "poss_h",
                          "team_id_a": "away", "team_score_a": "pts_a", "poss_a": "poss_a"})
    periods = {}
    for y in BOX_SEASONS:
        p = os.path.join(CACHE, f"nba_schedule_{y}.csv")
        if os.path.exists(p):
            s = pd.read_csv(p, low_memory=False, usecols=["id", "status_period"])
            periods.update(dict(zip(s["id"].astype(int), s["status_period"])))
    g = g.reset_index()
    g["game_id"] = g["game_id"].astype(int)
    g["periods"] = g["game_id"].map(periods).fillna(4).clip(lower=4)
    g["minutes"] = 48 + 5 * (g["periods"] - 4)
    g["poss"] = (g["poss_h"] + g["poss_a"]) / 2
    g["date"] = pd.to_datetime(g["game_date"]).dt.date
    g = g[(g.pts_h > 0) & (g.pts_a > 0) & (g.poss > 50)].sort_values(["date", "game_id"])
    return g.reset_index(drop=True)


# ── Model ─────────────────────────────────────────────────────────────────────
def walk_forward(g: pd.DataFrame, half_life: float, ridge: float,
                 seasons=TEST_SEASONS) -> pd.DataFrame:
    """Predict every game in `seasons` from games strictly before its date."""
    teams = sorted(set(g.home) | set(g.away))
    tix = {t: i for i, t in enumerate(teams)}
    nt = len(teams)
    played = {}                                         # (team, date) -> True
    for r in g.itertuples():
        played[(r.home, r.date)] = played[(r.away, r.date)] = True
    b2b_h = np.array([played.get((r.home, r.date - timedelta(days=1)), False) for r in g.itertuples()])
    b2b_a = np.array([played.get((r.away, r.date - timedelta(days=1)), False) for r in g.itertuples()])
    hi = g.home.map(tix).to_numpy()
    ai = g.away.map(tix).to_numpy()
    days = np.array([(d - date(2000, 1, 1)).days for d in g.date])
    ppp_h = (g.pts_h / g.poss).to_numpy()
    ppp_a = (g.pts_a / g.poss).to_numpy()
    pace = (g.poss * 48 / g.minutes).to_numpy()
    mins = g.minutes.to_numpy()

    # Design for points per possession: two rows per game (each team's offence).
    # cols: [league, off_0..off_n-1, def_0..def_n-1, home, b2b_off, b2b_def]
    k = 1 + 2 * nt + 3
    n = len(g)
    X = np.zeros((2 * n, k))
    X[:, 0] = 1
    X[np.arange(n), 1 + hi] = 1                      # home offence
    X[np.arange(n), 1 + nt + ai] = -1                # vs away defence
    X[np.arange(n), 1 + 2 * nt] = 0.5                # home edge split across the two rows
    X[np.arange(n), 2 + 2 * nt] = b2b_h
    X[np.arange(n), 3 + 2 * nt] = b2b_a
    X[n + np.arange(n), 1 + ai] = 1                  # away offence
    X[n + np.arange(n), 1 + nt + hi] = -1            # vs home defence
    X[n + np.arange(n), 1 + 2 * nt] = -0.5
    X[n + np.arange(n), 2 + 2 * nt] = b2b_a
    X[n + np.arange(n), 3 + 2 * nt] = b2b_h
    y = np.concatenate([ppp_h, ppp_a])
    # Pace: one row per game. cols: [league, pace_0..pace_n-1]
    P = np.zeros((n, 1 + nt))
    P[:, 0] = 1
    P[np.arange(n), 1 + hi] = 1
    P[np.arange(n), 1 + ai] = 1
    pen = np.full(k, ridge)
    pen[[0, 1 + 2 * nt, 2 + 2 * nt, 3 + 2 * nt]] = 0  # shrink TEAM terms only
    pen_p = np.full(1 + nt, ridge)
    pen_p[0] = 0

    out = []
    test = np.where(g.season.isin(seasons) & (g.season_type == 2))[0]
    for d in sorted(set(days[test])):
        past = days < d
        if past.sum() < 200:
            continue
        w = 0.5 ** ((d - days[past]) / half_life)
        w2 = np.concatenate([w, w])
        Xp, yp = np.concatenate([X[:n][past], X[n:][past]]), np.concatenate([y[:n][past], y[n:][past]])
        beta = np.linalg.solve(Xp.T @ (Xp * w2[:, None]) + np.diag(pen), Xp.T @ (w2 * yp))
        Pp = P[past]
        gamma = np.linalg.solve(Pp.T @ (Pp * w[:, None]) + np.diag(pen_p), Pp.T @ (w * pace[past]))
        min_factor = np.average(mins[past], weights=w) / 48
        for i in test[days[test] == d]:
            ph = X[i] @ beta
            pa = X[n + i] @ beta
            poss = (P[i] @ gamma) * min_factor
            out.append((int(g.game_id[i]), int(g.season[i]), g.date[i], poss * (ph + pa),
                        poss * (ph - pa), g.pts_h[i] + g.pts_a[i], g.pts_h[i] - g.pts_a[i]))
    return pd.DataFrame(out, columns=["game_id", "season", "date", "model_total", "model_margin",
                                      "actual_total", "actual_margin"])


# ── Evaluation ────────────────────────────────────────────────────────────────
def slope(x, y):
    """OLS slope of y on x with its standard error."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    xm, ym = x - x.mean(), y - y.mean()
    b = (xm @ ym) / (xm @ xm)
    resid = ym - b * xm
    se = math.sqrt((resid @ resid) / (len(x) - 2) / (xm @ xm))
    return b, se


def profit(price):
    return price / 100 if price > 0 else 100 / -price


def bet_sim(df, model, line, actual, price_over, price_under, close, kind, ks):
    """Bet the model's side at `line` when |model - line| >= k."""
    rows = []
    for k in ks:
        sel = df[(df[model] - df[line]).abs() >= k]
        w = l_ = p = 0
        units = 0.0
        clv = []
        for r in sel.itertuples():
            m, ln, a = getattr(r, model), getattr(r, line), getattr(r, actual)
            over = m > ln
            price = getattr(r, price_over if over else price_under)
            price = price if price is not None and not math.isnan(price) else -110.0
            if a == ln:
                p += 1
                continue
            win = (a > ln) == over
            w += win
            l_ += not win
            units += profit(price) if win else -1
            cl = getattr(r, close)
            if cl is not None and not math.isnan(cl):
                clv.append((cl - ln) if over else (ln - cl))
        n = w + l_
        if n:
            wp = w / n
            rows.append(f"    {kind} |gap| >= {k:>3}: {n:>4} bets  {w}-{l_}-{p}  win {wp:.1%} "
                        f"(+/-{math.sqrt(wp * (1 - wp) / n):.1%})  ROI {units / n:+.1%}  "
                        f"avg line move our way {np.mean(clv):+.2f} pts" if clv else "")
    return rows


def evaluate(pred: pd.DataFrame, odds: dict, label: str) -> None:
    rows = []
    for r in pred.itertuples():
        o = odds.get(r.game_id)
        if not o or o.get("total_open") is None or o.get("total_close") is None:
            continue
        rows.append({**r._asdict(), **o})
    df = pd.DataFrame(rows)
    if df.empty:
        print(f"\n{label}: no games with lines")
        return
    df["mkt_margin_open"] = -df["home_spread_open"]
    df["mkt_margin_close"] = -df["home_spread_close"]
    print(f"\n=== {label}: {len(df)} games with DraftKings open + close ===")
    for what, model, op, cl, act in (("TOTALS", "model_total", "total_open", "total_close", "actual_total"),
                                     ("SPREADS (home margin)", "model_margin", "mkt_margin_open",
                                      "mkt_margin_close", "actual_margin")):
        d = df.dropna(subset=[op, cl])
        mae = lambda a, b: (d[a] - d[b]).abs().mean()      # noqa: E731
        print(f"  {what}: average miss vs actual — model {mae(model, act):.2f}, "
              f"opening line {mae(op, act):.2f}, closing line {mae(cl, act):.2f}")
        b1, s1 = slope(d[model] - d[op], d[cl] - d[op])
        b2, s2 = slope(d[model] - d[cl], d[act] - d[cl])
        print(f"    line moves toward us?        slope {b1:+.3f} +/- {s1:.3f}  (t {b1 / s1:+.1f})")
        print(f"    we know more than the close? slope {b2:+.3f} +/- {s2:.3f}  (t {b2 / s2:+.1f})")
    print("  Betting the model's side at the OPENING line (real DraftKings prices):")
    for line in bet_sim(df, "model_total", "total_open", "actual_total", "over_open", "under_open",
                        "total_close", "total ", (2, 4, 6, 8)):
        if line:
            print(line)
    # RE-LEVELLED, as the live tracker runs it (nba_team_model.LEVEL_DAYS):
    # minus the median (model - opener) over the previous 14 days of games.
    df = df.sort_values("date").reset_index(drop=True)
    off = []
    for r in df.itertuples():
        prior = df[(df.date < r.date) & (df.date >= r.date - timedelta(days=14))]
        off.append(float((prior.model_total - prior.total_open).median()) if len(prior) >= 20 else 0.0)
    df["model_total_lv"] = df.model_total - np.array(off)
    b3, s3 = slope(df.model_total_lv - df.total_open, df.total_close - df.total_open)
    print(f"  RE-LEVELLED (live tracker's version): line moves toward us slope {b3:+.3f} "
          f"+/- {s3:.3f} (t {b3 / s3:+.1f})")
    for line in bet_sim(df, "model_total_lv", "total_open", "actual_total", "over_open",
                        "under_open", "total_close", "total*", (3, 4, 5, 6)):
        if line:
            print(line)
    # (namedtuple fields cannot start with "_", so plain names)
    df["price_home_open"] = df["home_spread_odds_open"]
    df["price_away_open"] = df["away_spread_odds_open"]
    for line in bet_sim(df, "model_margin", "mkt_margin_open", "actual_margin", "price_home_open",
                        "price_away_open", "mkt_margin_close", "spread", (2, 3, 4, 6)):
        if line:
            print(line)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true", help="download / refresh inputs (free)")
    args = ap.parse_args()
    if args.fetch:
        fetch_inputs()
        return 0
    g = load_games()
    odds = load_odds()
    print(f"{len(g):,} games loaded ({g.date.min()} to {g.date.max()}); odds cached for {len(odds):,}")

    # Tune the two settings on 2025-26 ONLY (accuracy vs actual totals), then
    # freeze them for 2026-27.
    best = None
    for hl in (20, 45, 90, 180):
        for rg in (2.0, 8.0, 30.0):
            p = walk_forward(g, hl, rg, seasons=(2026,))
            mae = (p.model_total - p.actual_total).abs().mean()
            print(f"  tune 2025-26: half-life {hl:>3} days, shrink {rg:>4}: total miss {mae:.3f}")
            if best is None or mae < best[0]:
                best = (mae, hl, rg)
    _, hl, rg = best
    print(f"chosen on 2025-26: half-life {hl} days, shrink {rg}")
    pred = walk_forward(g, hl, rg, seasons=TEST_SEASONS)
    evaluate(pred[pred.season == 2026], odds, "2025-26 (settings tuned here)")
    evaluate(pred[pred.season == 2027], odds, "2026-27 to date (OUT OF SAMPLE)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
