"""
nba_schedule.py — tonight's NBA games with their OFFICIAL tip times, matched to
Odds API events.

WHY THE OFFICIAL TIME MATTERS
-----------------------------
The Odds API lists every NBA game 10 minutes after its official tip. Using the
API's time for "has this game started?" would let a bet be created, and a
"closing" line be read, during the first minutes of play. Everything that guards
on the start of a game uses the time this module returns.

SOURCES, in order (all free, tried until one answers with the expected shape):
  1. ESPN scoreboard for the date — fresh, reflects schedule changes same day.
  2. sportsdataverse season schedule CSV — the nflverse-equivalent archive.
  3. Last resort for an unmatched Odds API event: its commence time minus 10
     minutes, flagged so the audit can count it.
"""

import io
from datetime import datetime, timedelta, timezone

import requests

import nba_common as c

ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
SDV_SCHEDULE = ("https://github.com/sportsdataverse/sportsdataverse-data/releases/download/"
                "espn_nba_schedules/nba_schedule_{season}.csv")
UA = {"User-Agent": "Mozilla/5.0 (compatible; nba-model)"}


def _espn_day(day_et) -> list[dict]:
    """ESPN games for one ET calendar date."""
    r = requests.get(ESPN_SCOREBOARD, params={"dates": day_et.strftime("%Y%m%d")},
                     headers=UA, timeout=20)
    r.raise_for_status()
    out = []
    for ev in r.json().get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        teams = {}
        for t in comp.get("competitors", []):
            team = t.get("team", {})
            code = c.team_code(team.get("displayName")) or c.team_code(team.get("abbreviation"))
            teams[t.get("homeAway")] = code
        tip = c.parse_utc(ev.get("date"))
        if not tip or not teams.get("home") or not teams.get("away"):
            continue
        st = (ev.get("status") or {}).get("type") or {}
        out.append({"espn_id": str(ev.get("id")), "home": teams["home"], "away": teams["away"],
                    "tip_utc": tip, "state": st.get("state", ""),
                    "completed": bool(st.get("completed")), "source": "espn"})
    return out


def _sdv_days(days_et) -> list[dict]:
    """Fallback: sportsdataverse season schedule, filtered to the given ET dates."""
    import pandas as pd                                  # only needed on fallback
    out = []
    seasons = {d.year + (1 if d.month >= 9 else 0) for d in days_et}
    for season in seasons:
        r = requests.get(SDV_SCHEDULE.format(season=season), headers=UA, timeout=60)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text), low_memory=False)
        need = {"id", "date", "home_display_name", "away_display_name"}
        if not need.issubset(df.columns):
            raise ValueError(f"sportsdataverse schedule missing {need - set(df.columns)}")
        for _, g in df.iterrows():
            tip = c.parse_utc(g["date"])
            if not tip or tip.astimezone(c.ET).date() not in days_et:
                continue
            out.append({"espn_id": str(g["id"]), "home": c.team_code(g["home_display_name"]),
                        "away": c.team_code(g["away_display_name"]), "tip_utc": tip,
                        "state": "", "completed": False, "source": "sportsdataverse"})
    return out


def games_for(days_et) -> list[dict]:
    """Official schedule for the given ET dates (ESPN first, then sportsdataverse)."""
    games, errors = [], []
    for d in days_et:
        try:
            games += _espn_day(d)
        except Exception as e:                           # noqa: BLE001
            errors.append(f"ESPN {d}: {type(e).__name__}: {e}")
    if errors and not games:
        try:
            games = _sdv_days(set(days_et))
        except Exception as e:                           # noqa: BLE001
            errors.append(f"sportsdataverse: {type(e).__name__}: {e}")
    for e in errors:
        print(f"  [schedule] {e}")
    return games


def odds_events(api_key: str) -> tuple[list[dict], dict]:
    """Odds API NBA events — a FREE call (no odds). Returns (events, headers)."""
    r = requests.get(f"{c.ODDS_BASE}/sports/{c.SPORT}/events",
                     params={"apiKey": api_key, "dateFormat": "iso"}, timeout=30)
    r.raise_for_status()
    hdr = {k: r.headers.get(k) for k in ("x-requests-used", "x-requests-remaining", "x-requests-last")}
    return r.json(), hdr


def slate(api_key: str, days_ahead: int = 1) -> tuple[list[dict], dict]:
    """
    Odds API events for today (and `days_ahead` more ET days) with the official
    tip attached. Each item: event_id, home, away, game, commence_utc, tip_utc,
    tip_source ('espn' | 'sportsdataverse' | 'commence-10'), espn_id.
    """
    events, hdr = odds_events(api_key)
    today = c.now_utc().astimezone(c.ET).date()
    days = [today + timedelta(days=i) for i in range(days_ahead + 1)]
    sched = games_for(days)
    by_pair = {}
    for g in sched:
        by_pair.setdefault((g["home"], g["away"]), []).append(g)

    out = []
    for e in events:
        commence = c.parse_utc(e.get("commence_time"))
        if commence is None or commence.astimezone(c.ET).date() not in days:
            continue
        home, away = c.team_code(e.get("home_team")), c.team_code(e.get("away_team"))
        cands = [g for g in by_pair.get((home, away), [])
                 if abs((g["tip_utc"] - commence).total_seconds()) <= 6 * 3600]
        g = min(cands, key=lambda g: abs((g["tip_utc"] - commence).total_seconds())) if cands else None
        if g:
            tip, src, espn_id = g["tip_utc"], g["source"], g["espn_id"]
        else:
            tip, src, espn_id = commence - timedelta(minutes=c.COMMENCE_OFFSET_MIN), "commence-10", ""
        out.append({"event_id": e["id"], "home": home, "away": away,
                    "game": f"{e.get('away_team')} @ {e.get('home_team')}",
                    "commence_utc": commence, "tip_utc": tip, "tip_source": src,
                    "espn_id": espn_id})
    out.sort(key=lambda x: x["tip_utc"])
    return out, hdr


if __name__ == "__main__":
    key = c.odds_api_key()
    games, hdr = slate(key)
    print(f"credits used {hdr.get('x-requests-used')} (this call {hdr.get('x-requests-last')})")
    for g in games:
        print(f"  {c.fmt_et(g['tip_utc'])}  {g['game']:<45} tip from {g['tip_source']:<15}"
              f" commence {c.fmt_et(g['commence_utc'])}  espn {g['espn_id']}")
