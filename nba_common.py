"""
nba_common.py — shared constants and helpers for the NBA player-props model.

The NFL pipeline is the spec, but these helpers are COPIED, not imported from
nfl_*.py, so nothing the NBA code does can ever break NFL mid-season (agreed
with the owner 2026-11-29).

WHAT THE NBA MODEL IS (v1, approved 2026-12-01)
-----------------------------------------------
Player props — Points, Rebounds, Assists, Threes — priced off the
"Stats (model only)" tab of Joe's NBA Projections sheet, against real lines
from ten sportsbooks (five until 2026-12-02), in a 3-week UNPUBLISHED trial.

Why that tab and not his main "Stats" tab: the main tab blends the books' own
prop lines in at 50% (Joe confirmed 2026-11-29: "best for DFS"), so betting it
against the books is betting the books against themselves. Measured 2026-12-01
on TOR@HOU: the slope of (blended - model) on (market - model) was 0.51 +/- 0.02,
i.e. the model-only tab carries no prop information and the blend is exactly
half-way. Minutes are identical in both tabs (218/218) — the model's own.
"""

import math
import os
import re
import unicodedata
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import gspread
from google.oauth2.service_account import Credentials

HERE = os.path.dirname(os.path.abspath(__file__))
ET = ZoneInfo("America/New_York")

# ── Sheets ────────────────────────────────────────────────────────────────────
NBA_SHEET_ID = "1jLUtY5o4YK08Q66YORrU4c4-CNanE6bK5ip6UhYfmdM"   # "F6P NBA Betting Model"
# Where nba_archive.py moves old Line Log / Projection Log rows. The OWNER makes
# this sheet and shares it with the service account (Editor): the service
# account cannot create files itself (its Drive storage quota is 0, 2026-12-06).
# Blank = not set up yet; the archive job then does nothing and the audit says so.
NBA_ARCHIVE_SHEET_ID = "1oJPPi67muhsGUX8hZhYWilT3nO0etGZbI5GPlTkK_xc"   # "NBA Betting Model Archive", shared 2026-12-06
# Joe's "NBA Projections". We have edit rights on it, but the model must
# NEVER write to it — it is his DFS product. Read-only by convention.
JOE_SHEET_ID = "1n-TX4rcUubQ8TKWR5y5v1cs1KHKCc25l5y5idjaBH7M"
JOE_MODEL_TAB = "Stats (model only)"
JOE_BLEND_TAB = "Stats"
JOE_UPDATED_TAB = "Updated"

# ── Odds API ──────────────────────────────────────────────────────────────────
ODDS_BASE = "https://api.the-odds-api.com/v4"
SPORT = "basketball_nba"
# TEN books — the most that still bills as ONE region, so ten cost exactly what
# five did. Measured 2026-12-02 on SAC@PHX: a 10-book props pull cost 4 credits
# (the same as 5 books), all five added books posted all four prop markets, and
# an added book beat our original five on 9% of 96 shared prices, by ~1.1
# points of win probability each time (Caesars most often). Better prices for
# the bets and a steadier market average, free. Added on the owner's yes.
# (NFL keeps its own five-book list in nfl_fetch_odds.py — untouched.)
BOOKS = ("fanduel,draftkings,betmgm,betrivers,espnbet,"
         "williamhill_us,fanatics,hardrockbet,ballybet,betparx")
# What the owner and subscribers call them (the API's keys mean nothing to a
# reader: Caesars is "williamhill_us"). Used wherever a book name is shown.
BOOK_NAMES = {
    "fanduel": "FanDuel", "draftkings": "DraftKings", "betmgm": "BetMGM",
    "betrivers": "BetRivers", "espnbet": "ESPN BET", "williamhill_us": "Caesars",
    "fanatics": "Fanatics", "hardrockbet": "Hard Rock Bet", "ballybet": "Bally Bet",
    "betparx": "BetParx",
}


def book_name(key) -> str:
    """Readable sportsbook name for display; unknown keys pass through."""
    return BOOK_NAMES.get(str(key), str(key))
# Cost = markets returned x regions per event call. Measured: 5 markets = 5
# credits, so these four cost 4 per game per pass (8 per game: entry + close).
# Combined points+rebounds+assists is left out of v1 on purpose — it is a sum of
# three markets we already price, so it adds correlated bets, not information.
PROP_MARKETS = {
    "player_points": "Points",
    "player_rebounds": "Rebounds",
    "player_assists": "Assists",
    "player_threes": "Threes",
}
STAT_COL = {"Points": "PTS", "Rebounds": "REB", "Assists": "AST", "Threes": "3PM"}

# Bet History "Model" for new bets: v2 = public-style posting from 5 Dec (bets
# posted from 11:20 AM whenever they first qualify). v1 (2-4 Dec, posted only
# at the 85-minute entry) and v0 (1 Dec first night) are earlier cohorts —
# nba_tracking.cohort_for picks by game date, nba_grade shows each apart.
MODEL_COHORT = "nba-props-v2"

# The Odds API lists every NBA game 10 minutes AFTER its official tip
# (9 of 9 games matched on 2026-11-29). Guards and the closing-line cutoff use
# the OFFICIAL (listed) time, so a "closing" price can never be an in-play one.
COMMENCE_OFFSET_MIN = 10

# ── Teams ─────────────────────────────────────────────────────────────────────
# Canonical codes are the ones Joe's Stats tabs use (SAS/NYK/NOP/GSW style).
TEAMS = {
    "Atlanta Hawks": "ATL", "Boston Celtics": "BOS", "Brooklyn Nets": "BKN",
    "Charlotte Hornets": "CHA", "Chicago Bulls": "CHI", "Cleveland Cavaliers": "CLE",
    "Dallas Mavericks": "DAL", "Denver Nuggets": "DEN", "Detroit Pistons": "DET",
    "Golden State Warriors": "GSW", "Houston Rockets": "HOU", "Indiana Pacers": "IND",
    "Los Angeles Clippers": "LAC", "Los Angeles Lakers": "LAL", "Memphis Grizzlies": "MEM",
    "Miami Heat": "MIA", "Milwaukee Bucks": "MIL", "Minnesota Timberwolves": "MIN",
    "New Orleans Pelicans": "NOP", "New York Knicks": "NYK", "Oklahoma City Thunder": "OKC",
    "Orlando Magic": "ORL", "Philadelphia 76ers": "PHI", "Phoenix Suns": "PHX",
    "Portland Trail Blazers": "POR", "Sacramento Kings": "SAC", "San Antonio Spurs": "SAS",
    "Toronto Raptors": "TOR", "Utah Jazz": "UTA", "Washington Wizards": "WAS",
}
CANON = set(TEAMS.values())
# Every other spelling seen (or plausible) across ESPN, Joe's DK tab and books.
# An unmapped code silently drops a whole team, so the audit diffs Joe's codes
# against CANON every run rather than trusting this list to be complete.
TEAM_ALIASES = {
    "LA Clippers": "LAC", "GS": "GSW", "NY": "NYK", "NO": "NOP", "NOR": "NOP",
    "SA": "SAS", "UTAH": "UTA", "UTH": "UTA", "WSH": "WAS", "BRK": "BKN", "BKLYN": "BKN",
    "PHO": "PHX", "CHO": "CHA", "GOS": "GSW", "SAN": "SAS",
}


def team_code(name) -> str | None:
    """Any team spelling -> canonical code, or None if unknown."""
    s = str(name or "").strip()
    if not s:
        return None
    if s in TEAMS:
        return TEAMS[s]
    if s in TEAM_ALIASES:
        return TEAM_ALIASES[s]
    up = s.upper()
    if up in CANON:
        return up
    return TEAM_ALIASES.get(up)


# ── Numbers and names ─────────────────────────────────────────────────────────
def num(v, default=None):
    """
    Parse a number, treating NaN and infinity as MISSING.

    NaN is not falsy: `val or 0` lets it straight through, and one NaN in a sum
    turns a whole Performance row into NaN — then a Sheets write refuses it.
    That is exactly how the NFL Bet History was wiped on 2026-09-11.
    """
    if v is None or (isinstance(v, str) and not v.strip()):
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if math.isnan(f) or math.isinf(f):
        return default
    return f


def norm_name(n) -> str:
    """Join key for player names across the Odds API, ESPN and Joe's sheet:
    accents folded (Jokić -> jokic), punctuation and Jr/Sr/II/III/IV dropped."""
    s = unicodedata.normalize("NFKD", str(n or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[.'`’]", "", s)
    s = re.sub(r"\b(jr|sr|ii|iii|iv)\b", "", s)
    s = re.sub(r"[^a-z0-9 -]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def american_to_implied(price) -> float | None:
    p = num(price)
    if p is None or p == 0:
        return None
    return 100.0 / (p + 100.0) if p > 0 else -p / (-p + 100.0)


def profit_per_unit(price) -> float | None:
    """Profit on a 1-unit stake at American odds."""
    p = num(price)
    if p is None or p == 0:
        return None
    return p / 100.0 if p > 0 else 100.0 / -p


def fmt_line(line) -> str:
    """Canonical text for a line so 21.5 and '21.5' key identically."""
    f = num(line)
    return "" if f is None else f"{f:g}"


# ── Time ──────────────────────────────────────────────────────────────────────
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def parse_utc(v) -> datetime | None:
    """Any ISO-ish timestamp -> aware UTC datetime; naive values are taken as UTC."""
    s = str(v or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_et(dt: datetime | None) -> str:
    return "" if dt is None else dt.astimezone(ET).strftime("%Y-%m-%d %I:%M %p")


# ── Google Sheets ─────────────────────────────────────────────────────────────
def get_client(retry: bool = True):
    """Sheets client that RETRIES rate-limit (429) and server errors with
    backoff. Google allows 60 reads a minute per service account; the first live
    entry pass (2026-12-01) blew through that and crashed the loop mid-evening.

    retry=False is for a DELETE only (nba_archive): retrying a delete whose
    first attempt went through but reported an error would delete the NEXT rows."""
    from gspread.http_client import BackOffHTTPClient, HTTPClient
    path = os.path.join(HERE, "google_credentials.json")
    creds = Credentials.from_service_account_file(
        path, scopes=["https://www.googleapis.com/auth/spreadsheets",
                      "https://www.googleapis.com/auth/drive"])
    return gspread.authorize(creds, http_client=BackOffHTTPClient if retry else HTTPClient)


# One Spreadsheet object per sheet and one verified Worksheet per tab, per
# process: every sh.worksheet() is a metadata READ, and the loop runs for hours.
_SHEETS: dict = {}
_TABS: dict = {}


def spreadsheet(gc, sheet_id: str):
    if sheet_id not in _SHEETS:
        _SHEETS[sheet_id] = gc.open_by_key(sheet_id)
    return _SHEETS[sheet_id]


def fresh(ws):
    """Re-read a tab's grid size (row_count goes stale after appends)."""
    return ws.spreadsheet.worksheet(ws.title)


def odds_api_key() -> str:
    key = os.environ.get("ODDS_API_KEY")
    if key:
        return key
    from dotenv import dotenv_values
    return dotenv_values(os.path.join(HERE, ".env")).get("ODDS_API_KEY", "")


def _clean_cell(v):
    """A NaN or infinity cannot be sent to Sheets at all — blank it."""
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return ""
    return v


def safe_rewrite(worksheet, grid: list[list]) -> None:
    """
    Replace a tab's contents WITHOUT ever leaving it empty (copied from NFL).

    Never clear-then-write: on 2026-09-11 the NFL grader built a row holding a
    NaN, the write raised AFTER the clear had succeeded, and Bet History was
    left empty. Order here: sanitise -> grow the grid -> overwrite from A1 ->
    only then blank leftover rows. A failed overwrite leaves the old data.
    """
    grid = [[_clean_cell(c) for c in row] for row in grid]
    n_rows = len(grid)
    n_cols = max((len(r) for r in grid), default=0)
    if n_rows > worksheet.row_count or n_cols > worksheet.col_count:
        worksheet.resize(rows=max(n_rows, worksheet.row_count),
                         cols=max(n_cols, worksheet.col_count))
    # Pad every row out to the tab's FULL width, so leftover columns to the
    # right are blanked by this same write (no extra API call). Rows below are
    # blanked after. Without this, a layout that drops columns leaves the old
    # header and values on show: Performance kept two dead columns (O-P, "Avg
    # CLV Price (pts)", "Bets With CLV") after a06da74 cut its header from 16
    # to 14 — found 2026-12-08.
    width = max(n_cols, worksheet.col_count)
    grid = [r + [""] * (width - len(r)) for r in grid]
    worksheet.update(grid, "A1", value_input_option="RAW")
    if worksheet.row_count > n_rows:
        last_col = gspread.utils.rowcol_to_a1(1, max(n_cols, worksheet.col_count))
        last_col = "".join(ch for ch in last_col if ch.isalpha())
        worksheet.batch_clear([f"A{n_rows + 1}:{last_col}{worksheet.row_count}"])


def open_tab(gc, name: str, header: list[str], sheet_id: str = NBA_SHEET_ID):
    """
    Open (or create) a tab and GUARANTEE its header row, migrating by column
    NAME if the schema changed (copied from NFL's _tab). Appending against a
    stale or missing header silently misaligns every field.
    """
    cache_key = (sheet_id, name, tuple(header))
    if cache_key in _TABS:
        return _TABS[cache_key]
    sh = spreadsheet(gc, sheet_id)
    try:
        w = sh.worksheet(name)
    except gspread.WorksheetNotFound:
        w = sh.add_worksheet(title=name, rows=1000, cols=max(len(header), 10))
        w.update([header], "A1", value_input_option="RAW")
        _TABS[cache_key] = w
        return w
    # Check the header from ROW 1 ONLY. Line Log and Projection Log grow by
    # thousands of rows a week and are appended to on every pass; reading the
    # whole tab just to confirm its header would get slower every day.
    first = [str(x) for x in w.row_values(1)]
    if first[:len(header)] == header:
        _TABS[cache_key] = w
        return w
    values = w.get_all_values(value_render_option=gspread.utils.ValueRenderOption.unformatted)
    if not values or not any(any(str(c).strip() for c in r) for r in values):
        w.update([header], "A1", value_input_option="RAW")
        return w
    stored = [str(c) for c in values[0]]
    if stored[:len(header)] == header:
        return w
    old_ix = {h: i for i, h in enumerate(stored)}
    migrated = []
    for r in values[1:]:
        r = [str(c) if not isinstance(c, (int, float)) else c for c in r]
        if r and str(r[0]) == header[0]:
            continue                                  # stray header row
        if len(r) > len(stored):                      # already written in new shape
            migrated.append((list(r) + [""] * len(header))[:len(header)])
            continue
        r = list(r) + [""] * (len(stored) - len(r))
        migrated.append([r[old_ix[h]] if h in old_ix else "" for h in header])
    print(f"  [{name}] schema migrated: +{[h for h in header if h not in old_ix] or 'none'}"
          f" ({len(migrated)} rows remapped)")
    safe_rewrite(w, [header] + migrated)
    _TABS[cache_key] = w
    return w


def read_rows(ws) -> tuple[list[str], list[list]]:
    """Header + data rows, unformatted (so numbers come back as numbers)."""
    values = ws.get_all_values(value_render_option=gspread.utils.ValueRenderOption.unformatted)
    if not values:
        return [], []
    header = [str(c) for c in values[0]]
    return header, [list(r) + [""] * (len(header) - len(r)) for r in values[1:]]


# Display patterns for pinned number columns (2026-12-03). The old blanket
# "0.####" showed whole numbers with a dangling point ("3." stars, "27."
# minutes, "-1." units): Google Sheets keeps the decimal point even when no
# decimals follow it. Never use a pattern that ends in ".#". Each column now
# gets a pattern that fits what it holds, sized from the real values.
# DISPLAY ONLY: every read is UNFORMATTED (read_rows), so a pattern can never
# change a number the code sees.
FMT_INT = "0"                         # counts, stars, box-score stats, minutes played
FMT_ONE = "0.0"                       # Joe's projections and minutes (1 decimal at source)
FMT_DEC = "0.0#"                      # lines, totals (x.5, or medians like 207.75), units staked
FMT_TWO = "0.00"                      # market means, projections, edges, EV %, model totals
FMT_PROB = "0.0000"                   # probabilities
FMT_PRICE = "+0;-0;0"                 # American odds: +105 / -111
FMT_SIGNED_LINE = "+0.0#;-0.0#;0.0"   # CLV in points: + means we beat the close
FMT_SIGNED = "+0.00;-0.00;0.00"       # units won/lost, CLV price, model-minus-market gaps


def pin_formats(ws, header: list[str], number_cols=(),
                percent_cols=(), number_pattern: str = FMT_DEC,
                percent_pattern: str = "0.0%") -> None:
    """Pin whole columns' number formats on every write: appended rows inherit
    neighbours' formats, and a drifted column parses wrong later.
    number_cols / percent_cols: a list (every column gets the default pattern)
    or a dict {column: pattern}."""
    reqs = []
    for cols, kind, default in ((number_cols, "NUMBER", number_pattern),
                                (percent_cols, "PERCENT", percent_pattern)):
        for name in cols:
            if name not in header:
                continue
            pattern = cols[name] if isinstance(cols, dict) else default
            i = header.index(name)
            reqs.append({"repeatCell": {
                "range": {"sheetId": ws.id, "startColumnIndex": i, "endColumnIndex": i + 1,
                          "startRowIndex": 1},
                "cell": {"userEnteredFormat": {"numberFormat": {"type": kind, "pattern": pattern}}},
                "fields": "userEnteredFormat.numberFormat"}})
    if reqs:
        try:
            ws.spreadsheet.batch_update({"requests": reqs})
        except Exception as e:                           # noqa: BLE001
            print(f"  [warn] could not pin number formats on {ws.title}: {e}")


# ── Joe's projections ─────────────────────────────────────────────────────────
def read_joe(gc, attempts: int = 3) -> dict:
    """
    Joe's model-only and blended tabs, keyed by (norm_name, team code), plus his
    'Updated' stamp. Both tabs come from the SAME run, which is what lets
    2 x blended - model reproduce the market for free (measured 2026-12-01:
    within 0.09-0.27 of the books' market mean).

    NEVER PRICE OFF A HALF-WRITTEN SHEET (2 Dec). Joe's projections update every
    15 minutes (:12, :27, :42, :57) and a run takes a minute or three to land.
    A read that overlaps one can see a tab partly rewritten, or one tab from the
    new run and the other from the old — players missing, so bets silently
    skipped. So: read his Updated stamp before and after; if it moved, or the
    two tabs disagree badly on how many players they hold, wait and read again.
    """
    import time
    out = None
    for i in range(attempts):
        before = _joe_stamp(gc)
        out = _read_joe_once(gc)
        after = _joe_stamp(gc)
        m, b = len(out["model"]), len(out["blend"])
        sane = m >= 10 and b >= 10 and abs(m - b) <= 0.2 * max(m, b)
        if before == after and sane:
            return out
        why = "his update landed mid-read" if before != after else f"tabs disagree ({m} vs {b} players)"
        print(f"  [joe] {why} — re-reading in {20 if before != after else 60}s (attempt {i + 1}/{attempts})")
        time.sleep(20 if before != after else 60)
    print("  [warn] Joe's sheet still looked inconsistent after retries — using the last read")
    return out


def _joe_stamp(gc) -> str:
    try:
        sh = spreadsheet(gc, JOE_SHEET_ID)
        k = (JOE_SHEET_ID, JOE_UPDATED_TAB, ())
        if k not in _TABS:
            _TABS[k] = sh.worksheet(JOE_UPDATED_TAB)
        return str(_TABS[k].acell("A2").value)
    except Exception:                                    # noqa: BLE001
        return ""


def _read_joe_once(gc) -> dict:
    sh = spreadsheet(gc, JOE_SHEET_ID)
    out = {"updated": "", "model": {}, "blend": {}, "unknown_teams": set()}

    def tab(name):
        k = (JOE_SHEET_ID, name, ())
        if k not in _TABS:
            _TABS[k] = sh.worksheet(name)
        return _TABS[k]

    try:
        out["updated"] = str(tab(JOE_UPDATED_TAB).get_all_values()[1][0])
    except Exception:                                    # noqa: BLE001
        pass
    for tab_name, key in ((JOE_MODEL_TAB, "model"), (JOE_BLEND_TAB, "blend")):
        for r in tab(tab_name).get_all_records(value_render_option="UNFORMATTED_VALUE"):
            name = str(r.get("Player", "")).strip()
            if not name:
                continue
            code = team_code(r.get("Team"))
            if code is None:
                out["unknown_teams"].add(str(r.get("Team")))
                continue
            out[key][(norm_name(name), code)] = r
    return out
