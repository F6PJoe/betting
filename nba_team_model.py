"""
nba_team_model.py — our own NBA team scoring model (game totals and margins).

The SAME model that nba_totals_backtest.py tested on 1,523 games (2026-12-01):
it never beat the closing line, but the OPENING total moved toward it (slope
+0.16 last season, +0.33 this season out of sample), so it is used live only
to measure that — the opening-totals tracker in nba_totals.py.

    points per possession = league + offence(team) - defence(opponent)
                            +/- home edge + back-to-back effects
    possessions per 48    = league pace + pace(team) + pace(opponent)

fitted by recency-weighted ridge regression on every game played BEFORE the
day being predicted (half-life 90 days, shrink 8 — tuned on 2025-26 accuracy
only). Team keys are the canonical codes in nba_common (Joe's SAS/NYK style).

Inputs are free sportsdataverse files, re-downloaded once a day into the
git-ignored .nba_cache/ (rebuilt upstream ~7:20 AM ET).
"""

import math
import os
import time
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests

import nba_common as c

CACHE = os.path.join(c.HERE, ".nba_cache")
SDV = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
UA = {"User-Agent": "Mozilla/5.0 (compatible; nba-model)"}
HALF_LIFE_DAYS = 90.0
RIDGE = 8.0


def current_season(d: date) -> int:
    """sportsdataverse names a season by the year it ends (2026-27 -> 2027)."""
    return d.year + 1 if d.month >= 9 else d.year


def download(seasons, max_age_hours: float = 12.0) -> None:
    """Fetch team box scores + schedules unless the cached copy is fresh."""
    os.makedirs(CACHE, exist_ok=True)
    for y in seasons:
        for tag, name in (("espn_nba_team_boxscores", f"team_box_{y}.csv"),
                          ("espn_nba_schedules", f"nba_schedule_{y}.csv")):
            path = os.path.join(CACHE, name)
            if os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age_hours * 3600:
                continue
            r = requests.get(f"{SDV}/{tag}/{name}", headers=UA, timeout=120)
            r.raise_for_status()
            with open(path, "wb") as f:
                f.write(r.content)


def load_games(seasons) -> pd.DataFrame:
    """One row per game: canonical team codes, points, possessions, minutes, date."""
    b = pd.concat([pd.read_csv(os.path.join(CACHE, f"team_box_{y}.csv"), low_memory=False)
                   for y in seasons])
    b = b[b.season_type.isin([2, 3])].copy()
    tov = b["total_turnovers"].fillna(b["turnovers"])
    b["poss"] = b.field_goals_attempted - b.offensive_rebounds + tov + 0.44 * b.free_throws_attempted
    b["code"] = b["team_display_name"].map(c.team_code).fillna(b["team_abbreviation"].map(c.team_code))
    home = b[b.team_home_away == "home"].set_index("game_id")
    away = b[b.team_home_away == "away"].set_index("game_id")
    g = home[["season", "season_type", "game_date", "code", "team_score", "poss"]].join(
        away[["code", "team_score", "poss"]], rsuffix="_a", how="inner")
    g = g.rename(columns={"code": "home", "team_score": "pts_h", "poss": "poss_h",
                          "code_a": "away", "team_score_a": "pts_a"})
    periods = {}
    for y in seasons:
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
    g = g.dropna(subset=["home", "away"])
    g = g[(g.pts_h > 0) & (g.pts_a > 0) & (g.poss > 50)].sort_values(["date", "game_id"])
    return g.reset_index(drop=True)


class TeamModel:
    """Ratings fitted on games strictly before `as_of`."""

    def __init__(self, games: pd.DataFrame, as_of: date,
                 half_life: float = HALF_LIFE_DAYS, ridge: float = RIDGE):
        past = games[games.date < as_of]
        self.as_of = as_of
        self.level, self.level_n = 0.0, 0          # set by build_today()
        self.teams = sorted(set(past.home) | set(past.away))
        self.tix = {t: i for i, t in enumerate(self.teams)}
        nt = len(self.teams)
        self.nt = nt
        played = {(r.home, r.date) for r in past.itertuples()} | {(r.away, r.date) for r in past.itertuples()}
        self.played = played
        n = len(past)
        hi = past.home.map(self.tix).to_numpy()
        ai = past.away.map(self.tix).to_numpy()
        b2b_h = np.array([(r.home, r.date - timedelta(days=1)) in played for r in past.itertuples()], float)
        b2b_a = np.array([(r.away, r.date - timedelta(days=1)) in played for r in past.itertuples()], float)
        k = 1 + 2 * nt + 3
        X = np.zeros((2 * n, k))
        X[:, 0] = 1
        X[np.arange(n), 1 + hi] = 1
        X[np.arange(n), 1 + nt + ai] = -1
        X[np.arange(n), 1 + 2 * nt] = 0.5
        X[np.arange(n), 2 + 2 * nt] = b2b_h
        X[np.arange(n), 3 + 2 * nt] = b2b_a
        X[n + np.arange(n), 1 + ai] = 1
        X[n + np.arange(n), 1 + nt + hi] = -1
        X[n + np.arange(n), 1 + 2 * nt] = -0.5
        X[n + np.arange(n), 2 + 2 * nt] = b2b_a
        X[n + np.arange(n), 3 + 2 * nt] = b2b_h
        y = np.concatenate([(past.pts_h / past.poss).to_numpy(), (past.pts_a / past.poss).to_numpy()])
        age = np.array([(as_of - d).days for d in past.date], float)
        w = 0.5 ** (age / half_life)
        w2 = np.concatenate([w, w])
        pen = np.full(k, ridge)
        pen[[0, 1 + 2 * nt, 2 + 2 * nt, 3 + 2 * nt]] = 0
        self.beta = np.linalg.solve(X.T @ (X * w2[:, None]) + np.diag(pen), X.T @ (w2 * y))
        P = np.zeros((n, 1 + nt))
        P[:, 0] = 1
        P[np.arange(n), 1 + hi] = 1
        P[np.arange(n), 1 + ai] = 1
        pace = (past.poss * 48 / past.minutes).to_numpy()
        pen_p = np.full(1 + nt, ridge)
        pen_p[0] = 0
        self.gamma = np.linalg.solve(P.T @ (P * w[:, None]) + np.diag(pen_p), P.T @ (w * pace))
        self.min_factor = float(np.average(past.minutes.to_numpy(), weights=w) / 48)
        self.last_game = max(past.date) if n else None

    def predict(self, home: str, away: str, game_date: date,
                extra_played: set | None = None) -> tuple[float, float] | None:
        """(total, home margin) for a game, or None if a team is unknown.
        `extra_played` adds (team, date) pairs not in the box scores yet —
        e.g. today's games when predicting tomorrow — for the back-to-back flags."""
        if home not in self.tix or away not in self.tix:
            return None
        played = self.played | (extra_played or set())
        yday = game_date - timedelta(days=1)
        bh, ba = float((home, yday) in played), float((away, yday) in played)
        nt, b = self.nt, self.beta
        h, a = self.tix[home], self.tix[away]
        ppp_h = b[0] + b[1 + h] - b[1 + nt + a] + 0.5 * b[1 + 2 * nt] + bh * b[2 + 2 * nt] + ba * b[3 + 2 * nt]
        ppp_a = b[0] + b[1 + a] - b[1 + nt + h] - 0.5 * b[1 + 2 * nt] + ba * b[2 + 2 * nt] + bh * b[3 + 2 * nt]
        poss = (self.gamma[0] + self.gamma[1 + h] + self.gamma[1 + a]) * self.min_factor
        total, margin = poss * (ppp_h + ppp_a), poss * (ppp_h - ppp_a)
        if math.isnan(total) or math.isnan(margin):
            return None
        return float(total), float(margin)


# ── Level: re-measured against the market at RUNTIME ─────────────────────────
# The model's overall scoring level drifts against the market by a couple of
# points month to month (backtest: -2.0 in Oct 2025, +3.0 in Feb 2026, +2.0 in
# Nov 2026), and on 1 Dec 2026 it sat ~5 points above every total on the board
# — 7 of 7 first shadow bets were Overs. That is level error, not opinion: in
# the backtest the level-driven Overs won 50.8% while the Unders won 63.2%.
# So, like every model here, it is re-levelled to the market at runtime: minus
# its median gap to DraftKings' OPENING total over the previous 14 days.
# Backtested (nba_totals_backtest.py): the opener-moves-toward-us slope rises
# to +0.17 / +0.34 (t 6.6 / 8.0). Win/loss at the open stays inside noise
# either way, so the tracker is judged on closing line value first.
LEVEL_DAYS = 14
LEVEL_MIN_GAMES = 20


def recent_level(games: pd.DataFrame, as_of: date) -> tuple[float, int]:
    """Median (model - DraftKings opening total) over games in the previous
    LEVEL_DAYS, each predicted as of its own day. (offset, games used)."""
    from nba_totals_backtest import ODDS_URL, parse_odds
    # Regular season AND playoffs (type 3): run through the playoffs (owner,
    # 2 Dec). Regular-season-only would leave no games in the window after
    # mid-April, and the model would run un-levelled exactly when playoff
    # scoring drops.
    window = games[(games.date < as_of) & (games.date >= as_of - timedelta(days=LEVEL_DAYS))
                   & (games.season_type.isin([2, 3]))]
    if len(window) < LEVEL_MIN_GAMES:
        return 0.0, len(window)
    cache_path = os.path.join(CACHE, "espn_dk_odds.jsonl")
    cache = {}
    if os.path.exists(cache_path):
        import json
        for line in open(cache_path, encoding="utf-8"):
            rec = json.loads(line)
            cache[int(rec["game_id"])] = rec["parsed"]
    missing = [int(x) for x in window.game_id if int(x) not in cache]
    if missing:
        import json
        with open(cache_path, "a", encoding="utf-8") as f:
            for gid in missing:
                try:
                    r = requests.get(ODDS_URL.format(gid=gid), headers=UA, timeout=20)
                    parsed = parse_odds(r.json() if r.ok else None)
                except Exception:                        # noqa: BLE001
                    parsed = None
                cache[gid] = parsed
                f.write(json.dumps({"game_id": gid, "parsed": parsed}) + "\n")
    gaps = []
    for d, day_games in window.groupby("date"):
        m = TeamModel(games, d)
        for r in day_games.itertuples():
            o = cache.get(int(r.game_id)) or {}
            pred = m.predict(r.home, r.away, d)
            if pred and o.get("total_open") is not None:
                gaps.append(pred[0] - o["total_open"])
    if len(gaps) < LEVEL_MIN_GAMES:
        return 0.0, len(gaps)
    return float(np.median(gaps)), len(gaps)


def build_today(today: date | None = None) -> TeamModel:
    """Download fresh inputs if needed, fit on everything before today, and
    measure today's level offset against recent DraftKings openers."""
    today = today or c.now_utc().astimezone(c.ET).date()
    season = current_season(today)
    # Three seasons, exactly as tested (nba_totals_backtest.py). Old games
    # carry almost no weight at a 90-day half-life, but "the model we run is
    # the model we tested" is worth one extra small download a day.
    seasons = (season - 2, season - 1, season)
    download(seasons)
    games = load_games(seasons)
    model = TeamModel(games, today)
    model.level, model.level_n = recent_level(games, today)
    return model
