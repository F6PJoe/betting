"""
nba_archive.py — move old Line Log / Projection Log rows out of the main NBA
sheet into the archive sheet, so the main sheet stays far below Google's cap of
10,000,000 cells per spreadsheet.

WHY (measured 2026-12-06): public-style running logs about 3,400 cells per game
per check, ~150,000 cells a day on an average slate. Left alone, the main sheet
reaches Google's limit around early February.

WHAT MOVES: rows of games played more than RETAIN_DAYS days ago, oldest first.
Everything the pipeline reads stays in the main sheet:
  - level factors: entry passes of the last 7 days (nba_props.recent_level_pairs)
  - the audit's independence check: the last 3 days
  - closing-line capture: Line Log rows of games that have just tipped

WHERE: c.NBA_ARCHIVE_SHEET_ID, a sheet the OWNER made and shared with the
service account (Editor). The service account cannot create files: its Drive
storage quota is 0 (checked 2026-12-06). Blank ID = not set up: nothing happens.

HOW IT IS STORED: one archive row per game per check (pass). Readable index
columns (Game Date, Game, Pass, Logged, Rows, Checksum) plus the original rows,
header line first, as gzip-compressed CSV (base64 text) in the Data column.
~13,000 archive rows a season, so one archive sheet lasts for years.
read_full_log() gives archive + live rows back as one table (values as text).

SAFETY (this deletes rows from a live sheet):
  1. Copy, read back, compare, THEN delete: rows leave the main sheet only after
     their archive copy has been read back and matches row for row.
  2. Only a block at the TOP is ever deleted. The logs are appended in time
     order, so the oldest rows are rows 2..n+1, and those rows are re-read and
     compared again immediately before the delete.
  3. The delete goes through a client that NEVER retries: an automatic retry of
     a delete that had in fact gone through would remove rows never archived.
  4. Idempotent: a group already in the archive (same checksum) is not added
     again, so a run that dies half-way is finished by the next one.
  5. Runs inside nba_loop between 3 and 7 AM ET with no pass due. The loop is
     single-threaded, so nothing else writes these tabs meanwhile.

Usage (all safe while the GitHub loop runs; none of them deletes anything):
    python nba_archive.py --status
    python nba_archive.py --dry-run [--today 2026-12-12]
    python nba_archive.py --self-test        # full move on temporary tabs of the archive sheet
"""
from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import io
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta

import gspread

import nba_common as c
import nba_tracking as t

RETAIN_DAYS = 8             # game dates kept in the main sheet: today and the 8 before it
ARCHIVE_HOURS_ET = (3, 7)   # 3:00-6:59 AM ET: last night is graded, no pass before ~8 AM
CHUNK_ROWS = 10_000         # main-sheet rows per copy / check / delete cycle
MAX_CHUNKS = 6              # per log per run; a backlog clears over a few mornings
CELL_LIMIT = 45_000         # characters per archive cell (Google's cap is 50,000)
BATCH = 100                 # archive cells per read when checking copies
BLOCK = 400                 # archive rows per read in read_archive
ARCHIVE_FULL_AT = 8_000_000  # archive sheet cells: time for a second archive sheet

ARCHIVE_HEADER = ["Archived (ET)", "Game Date", "Game", "Pass", "Logged", "Rows", "Checksum", "Data"]
CHECKSUM_COL = ARCHIVE_HEADER.index("Checksum") + 1       # G
DATA_COL = ARCHIVE_HEADER.index("Data") + 1               # H
LOGS = ((t.LINE_LOG_TAB, t.LINE_LOG_HEADER), (t.PROJECTION_LOG_TAB, t.PROJECTION_LOG_HEADER))
RUNS_PASS = "archive"
README_TAB = "Read Me"
README = [
    ["F6P NBA Betting Model: archive of old log rows"],
    [""],
    [f"Every morning (3-7 AM ET) the NBA model moves Line Log and Projection Log rows here once their "
     f"games are more than {RETAIN_DAYS} days old. That keeps the main sheet far below Google's limit "
     f"of 10 million cells."],
    ["Each row is one check (pass) of one game: when it was logged, how many rows, and the original "
     "rows themselves, compressed, in the Data column. Nothing is lost: Claude can read it all back."],
    ["Every copy is read back and compared before anything is removed from the main sheet."],
    ["Please don't edit, sort or delete anything in these tabs."],
]
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class ArchiveError(RuntimeError):
    """A check failed: stop before deleting anything else."""


# ── Pure helpers (tested offline in nba_archive_test.py) ─────────────────────
def _letter(col: int) -> str:
    return "".join(ch for ch in gspread.utils.rowcol_to_a1(1, col) if ch.isalpha())


DATA_LETTER = _letter(DATA_COL)


def cell_text(v) -> str:
    """The one text form of a cell, used for the copy AND every comparison, so a
    number that reads back as 5 or as 5.0 compares equal to itself."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    return str(v)


def encode(header: list[str], rows: list[list[str]]) -> tuple[str, str]:
    """(Data, Checksum). Data = base64 of the gzipped CSV (header line first).
    Checksum = 16 hex of sha256 of the CSV text, so the same rows always give the
    same checksum, which is what lets a re-run skip groups it already copied."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    raw = buf.getvalue().encode("utf-8")
    return base64.b64encode(gzip.compress(raw, mtime=0)).decode("ascii"), hashlib.sha256(raw).hexdigest()[:16]


def decode(data: str) -> tuple[list[str], list[list[str]], str]:
    """(header, rows, checksum) back from a Data cell."""
    raw = gzip.decompress(base64.b64decode(data))
    table = list(csv.reader(io.StringIO(raw.decode("utf-8"), newline="")))
    return table[0], table[1:], hashlib.sha256(raw).hexdigest()[:16]


def game_date(tip_et) -> str:
    """'2026-12-06 07:00 PM' -> '2026-12-06'; '' when it is not a date."""
    d = str(tip_et)[:10]
    return d if _DATE.fullmatch(d) else ""


def old_prefix(tips: list, cutoff: str) -> int:
    """How many rows at the TOP belong to games before `cutoff` (YYYY-MM-DD).
    Stops at the first newer row, and at any row it cannot date: such a row is
    never moved, and nothing below it is either."""
    n = 0
    for tip in tips:
        d = game_date(tip)
        if not d or d >= cutoff:
            break
        n += 1
    return n


def _ix(header: list[str]) -> dict:
    return {h: i for i, h in enumerate(header)}


def group_key(header: list[str], row: list[str]) -> tuple:
    """What one check of one game shares: event, pass and when it was logged."""
    ix = _ix(header)
    return tuple(row[ix[k]] for k in ("Event ID", "Pass", "Snapshot", "Date", "Run") if k in ix)


def group_bounds(header: list[str], rows: list[list[str]]) -> list[tuple[int, int]]:
    """[start, end) of each run of consecutive rows written by one check of one game."""
    out, start = [], 0
    for i in range(1, len(rows) + 1):
        if i == len(rows) or group_key(header, rows[i]) != group_key(header, rows[start]):
            out.append((start, i))
            start = i
    return out


def logged_text(header: list[str], row: list[str]) -> str:
    """When a group was logged, in Eastern time, for the archive's index."""
    ix = _ix(header)
    if "Snapshot" in ix:
        ts = c.parse_utc(row[ix["Snapshot"]])
        return c.fmt_et(ts) if ts else str(row[ix["Snapshot"]])
    return " ".join(str(row[ix[k]]) for k in ("Date", "Run") if k in ix).strip()


def pack(header: list[str], rows: list[list[str]], start: int, end: int,
         archived_at: str) -> list[tuple[list, int, int]]:
    """Archive row(s) for rows[start:end], one group: [(archive_row, start, end)].
    Split in halves while the Data cell would be too long for Google."""
    data, checksum = encode(header, rows[start:end])
    if len(data) > CELL_LIMIT:
        if end - start == 1:
            raise ArchiveError(f"one log row encodes to {len(data):,} characters (limit {CELL_LIMIT:,})")
        mid = (start + end) // 2
        return pack(header, rows, start, mid, archived_at) + pack(header, rows, mid, end, archived_at)
    ix, first = _ix(header), rows[start]
    return [([archived_at, game_date(first[ix["Tip (ET)"]]), first[ix["Game"]], first[ix["Pass"]],
              logged_text(header, first), end - start, checksum, data], start, end)]


def movable(bounds: list[tuple[int, int]], took: int, prefix: int, total: int,
            continues: bool) -> list[tuple[int, int]]:
    """The groups to move this cycle: whole checks only.
    - Every row old: the tab's newest group stays (Google refuses to delete every
      data row; in practice today's rows are always there).
    - The block's last group runs on past the block (`continues`): it waits for
      the next cycle; if it is the ONLY group, it moves in parts when the rest of
      it is old too (a check longer than a whole chunk), else nothing moves —
      the row after it could not be dated, and that needs a look.
    """
    if not bounds:
        return []
    if prefix == total:
        return bounds[:-1]
    if continues:
        if len(bounds) > 1:
            return bounds[:-1]
        return bounds if took < prefix else []
    return bounds


# ── Sheet I/O ─────────────────────────────────────────────────────────────────
def read_block(ws, first_row: int, last_row: int, width: int) -> list[list[str]]:
    """Rows first_row..last_row as text, each padded to `width`. Trailing blank
    rows come back missing, so the result can be shorter than asked."""
    got = ws.get(f"A{first_row}:{_letter(width)}{last_row}",
                 value_render_option=gspread.utils.ValueRenderOption.unformatted)
    return [[cell_text(v) for v in list(r)[:width]] + [""] * (width - min(len(r), width)) for r in got]


def _checksum_rows(arch) -> dict:
    """{checksum: archive row number} (first copy wins)."""
    where = {}
    for i, cs in enumerate(arch.col_values(CHECKSUM_COL)):
        if i and cs and cs not in where:
            where[cs] = i + 1
    return where


def archive_log(main, delete_ws, arch, cutoff: str, archived_at: str) -> dict:
    """Move one log's rows of games before `cutoff`. `main` reads the main tab,
    `delete_ws` is the same tab through the never-retrying client, `arch` is the
    archive tab. Raises ArchiveError the moment any check fails."""
    header = [str(h) for h in main.row_values(1)]
    width = len(header)
    tip = header.index("Tip (ET)")
    moved = groups = chunks = 0
    dates: list[str] = []
    while chunks < MAX_CHUNKS:
        tips = main.col_values(tip + 1)[1:]
        prefix = old_prefix(tips, cutoff)
        if prefix == 0:
            break
        took = min(prefix, CHUNK_ROWS)
        block = read_block(main, 2, took + 2, width)          # one extra row: does a check run on?
        rows = block[:took]
        if len(rows) != took or old_prefix([r[tip] for r in rows], cutoff) != took:
            raise ArchiveError(f"{main.title}: rows 2-{took + 1} changed while being read; nothing deleted")
        continues = len(block) > took and group_key(header, block[took]) == group_key(header, rows[-1])
        bounds = movable(group_bounds(header, rows), took, prefix, len(tips), continues)
        if not bounds:
            break
        n = bounds[-1][1]
        packed = [x for s, e in bounds for x in pack(header, rows, s, e, archived_at)]

        # 1. Copy, skipping any group a half-finished earlier run already copied.
        have = set(_checksum_rows(arch))
        new = [row for row, _, _ in packed if row[CHECKSUM_COL - 1] not in have]
        for i in range(0, len(new), 200):
            arch.append_rows(new[i:i + 200], value_input_option="RAW")

        # 2. Read every copy back and compare it with the rows it holds.
        where = _checksum_rows(arch)
        lost = [row for row, _, _ in packed if row[CHECKSUM_COL - 1] not in where]
        if lost:
            raise ArchiveError(f"{main.title}: {len(lost)} group(s) missing from the archive after "
                               "copying; nothing deleted")
        for i in range(0, len(packed), BATCH):
            part = packed[i:i + BATCH]
            cells = arch.batch_get([f"{DATA_LETTER}{where[row[CHECKSUM_COL - 1]]}" for row, _, _ in part])
            for (row, s, e), got in zip(part, cells):
                data = got[0][0] if got and got[0] else ""
                if not data:
                    raise ArchiveError(f"{main.title}: an archive copy reads back empty; nothing deleted")
                h, back, cs = decode(data)
                if h != header or back != rows[s:e] or cs != row[CHECKSUM_COL - 1]:
                    raise ArchiveError(f"{main.title}: the archive copy of {row[2]} ({row[3]}, {row[4]}) "
                                       "does not match; nothing deleted")

        # 3. The rows about to go must still be exactly the rows copied.
        now_rows = read_block(main, 2, n + 2, width)
        if now_rows[:n] != rows[:n]:
            raise ArchiveError(f"{main.title}: rows 2-{n + 1} changed before the delete; nothing deleted")
        keep = now_rows[n] if len(now_rows) > n else None

        # 4. Delete: once, never retried.
        delete_ws.delete_rows(2, n + 1)

        # 5. The first kept row must now be row 2.
        after = read_block(main, 2, 2, width)
        if keep is not None and (not after or after[0] != keep):
            raise ArchiveError(f"{main.title}: after deleting rows 2-{n + 1}, row 2 is not the expected "
                               "row; check the sheet's version history")
        moved += n
        groups += len(bounds)
        chunks += 1
        dates += [game_date(rows[0][tip]), game_date(rows[n - 1][tip])]
    return {"moved": moved, "groups": groups,
            "from": min(dates) if dates else "", "to": max(dates) if dates else ""}


def sheet_cells(gc, sheet_id: str) -> int:
    meta = c.spreadsheet(gc, sheet_id).fetch_sheet_metadata()
    return sum(s["properties"]["gridProperties"]["rowCount"] * s["properties"]["gridProperties"]["columnCount"]
               for s in meta.get("sheets", []))


def open_archive(gc) -> dict:
    """The archive sheet's log tabs, created on first use (plus a Read Me)."""
    sh = c.spreadsheet(gc, c.NBA_ARCHIVE_SHEET_ID)
    tabs = sh.worksheets()
    titles = {w.title for w in tabs}
    if README_TAB not in titles:
        blank = len(tabs) == 1 and not any(str(x).strip() for r in tabs[0].get_all_values() for x in r)
        if blank:
            ws = tabs[0]                                 # the new sheet's blank first tab
            ws.update_title(README_TAB)
        else:
            ws = sh.add_worksheet(title=README_TAB, rows=20, cols=1)
        ws.update(README, "A1", value_input_option="RAW")
    out = {}
    for tab, _ in LOGS:
        out[tab] = c.open_tab(gc, tab, ARCHIVE_HEADER, sheet_id=c.NBA_ARCHIVE_SHEET_ID)
        if tab not in titles:                            # just created: easier on the eye
            try:
                out[tab].freeze(rows=1)
                out[tab].format(f"{DATA_LETTER}:{DATA_LETTER}", {"wrapStrategy": "CLIP"})
            except Exception:                            # noqa: BLE001 — looks only
                pass
    return out


def in_window(now_et: datetime) -> bool:
    return ARCHIVE_HOURS_ET[0] <= now_et.hour < ARCHIVE_HOURS_ET[1]


def cutoff_for(today: date) -> str:
    """Rows of games BEFORE this date move."""
    return (today - timedelta(days=RETAIN_DAYS)).isoformat()


def _runs_row(when: str, note: str) -> list:
    return [when, RUNS_PASS, "", "old log rows", "", 0, "", "", "", "", "", "", "", "", note]


def archive_logs(gc, now: datetime | None = None) -> dict:
    """Move both logs' old rows (nba_loop calls this once a morning). Writes a
    Runs row when rows moved or a check failed (the owner reads Runs)."""
    if not c.NBA_ARCHIVE_SHEET_ID:
        return {"skipped": "archive sheet not set up"}
    now = now or c.now_utc()
    cutoff = cutoff_for(now.astimezone(c.ET).date())
    when = c.fmt_et(now)
    out: dict = {"cutoff": cutoff}
    try:
        arch = open_archive(gc)
        plain = c.get_client(retry=False).open_by_key(c.NBA_SHEET_ID)   # for the delete only
        for tab, header in LOGS:
            out[tab] = archive_log(c.open_tab(gc, tab, header), plain.worksheet(tab), arch[tab], cutoff, when)
    except Exception as e:                               # noqa: BLE001
        done = ", ".join(f"{out[tab]['moved']:,} {tab} rows moved" for tab, _ in LOGS if tab in out)
        note = (f"archive FAILED: {type(e).__name__}: {e}" + (f" ({done} first)" if done else "")
                + ". Rows are only ever deleted after their copy was read back.")
        try:
            t.append_runs(gc, [_runs_row(when, note[:1000])])
        except Exception:                                # noqa: BLE001
            pass                                         # the loop still logs the original error
        raise e
    moved = {tab: out[tab]["moved"] for tab, _ in LOGS}
    if any(moved.values()):
        dates = [d for tab, _ in LOGS for d in (out[tab]["from"], out[tab]["to"]) if d]
        out["note"] = (f"moved {moved[t.LINE_LOG_TAB]:,} Line Log + {moved[t.PROJECTION_LOG_TAB]:,} "
                       f"Projection Log rows (games {min(dates)} to {max(dates)}) to the archive sheet; "
                       f"main sheet now {sheet_cells(gc, c.NBA_SHEET_ID):,} cells")
        t.append_runs(gc, [_runs_row(when, out["note"])])
    return out


# ── For the audit ─────────────────────────────────────────────────────────────
def status(gc, today: date | None = None) -> dict:
    """Is archiving keeping up? Oldest game left in each main log vs the cutoff."""
    today = today or c.now_utc().astimezone(c.ET).date()
    cutoff = cutoff_for(today)
    by_log = {}
    for tab, header in LOGS:
        col = _letter(header.index("Tip (ET)") + 1)
        got = c.open_tab(gc, tab, header).get(f"{col}2:{col}2")
        by_log[tab] = game_date(got[0][0]) if got and got[0] else ""
    dated = [d for d in by_log.values() if d]
    oldest = min(dated) if dated else ""
    waiting = (date.fromisoformat(cutoff) - date.fromisoformat(oldest)).days if oldest and oldest < cutoff else 0
    out = {"configured": bool(c.NBA_ARCHIVE_SHEET_ID), "cutoff": cutoff, "oldest": oldest,
           "days_waiting": waiting, "by_log": by_log,
           "first_move": ((date.fromisoformat(oldest) + timedelta(days=RETAIN_DAYS + 1)).isoformat()
                          if oldest else "")}
    if out["configured"]:
        out["archive_cells"] = sheet_cells(gc, c.NBA_ARCHIVE_SHEET_ID)
    return out


# ── Reading archived rows back ────────────────────────────────────────────────
def read_archive(gc, tab: str, since: str = "", until: str = "") -> tuple[list[str], list[list[str]]]:
    """Every archived row of one log for games from `since` to `until` (ET dates,
    inclusive; blank = no limit), oldest first, values as text. A group copied
    twice by an interrupted run comes back once."""
    if not c.NBA_ARCHIVE_SHEET_ID:
        return [], []
    try:
        ws = c.spreadsheet(gc, c.NBA_ARCHIVE_SHEET_ID).worksheet(tab)
    except gspread.WorksheetNotFound:
        return [], []
    index = ws.get(f"A2:{_letter(CHECKSUM_COL)}")
    wanted, seen = [], set()
    for i, r in enumerate(index):
        r = list(r) + [""] * (CHECKSUM_COL - len(r))
        gd, cs = str(r[1]), str(r[CHECKSUM_COL - 1])
        if not cs or cs in seen or (since and gd < since) or (until and gd > until):
            continue
        seen.add(cs)
        wanted.append((i + 2, cs))
    data = {}
    if wanted:
        lo, hi = wanted[0][0], wanted[-1][0]
        for a in range(lo, hi + 1, BLOCK):
            b = min(a + BLOCK - 1, hi)
            for k, r in enumerate(ws.get(f"{DATA_LETTER}{a}:{DATA_LETTER}{b}")):
                if r:
                    data[a + k] = r[0]
    parts = []
    for n, cs in wanted:
        if not data.get(n):
            raise ArchiveError(f"archive {tab} row {n}: Data cell is empty")
        h, rows, cs2 = decode(data[n])
        if cs2 != cs:
            raise ArchiveError(f"archive {tab} row {n}: checksum does not match its data")
        parts.append((h, rows))
    return combine(parts)


def combine(parts: list, base: list[str] | None = None) -> tuple[list[str], list[list[str]]]:
    """Tables whose headers may differ (columns are only ever ADDED) -> one table,
    matched by column NAME, in order."""
    header = list(base or [])
    for h, _ in parts:
        header += [x for x in h if x not in header]
    out = []
    for h, rows in parts:
        pos = [header.index(x) for x in h]
        for r in rows:
            full = [""] * len(header)
            for j, v in zip(pos, r):
                full[j] = v
            out.append(full)
    return header, out


def merge_logs(ah: list[str], arows: list[list[str]], mh: list[str],
               mrows: list[list[str]]) -> tuple[list[str], list[list[str]]]:
    """Archive rows then main-sheet rows, one header (the main sheet's first).
    Rows an interrupted run had copied but not yet deleted appear in both; they
    can only sit at the boundary, so archive rows from the main sheet's first
    game date on that also exist in the main sheet are dropped once each."""
    header, arch_rows = combine([(ah, arows)], base=mh)
    _, main_rows = combine([(mh, mrows)], base=header)
    if arch_rows and main_rows:
        tip = header.index("Tip (ET)")
        first_main = game_date(main_rows[0][tip])
        overlap = Counter(tuple(r) for r in main_rows if game_date(r[tip]) <= first_main)
        kept = []
        for r in arch_rows:
            key = tuple(r)
            if game_date(r[tip]) >= first_main and overlap[key] > 0:
                overlap[key] -= 1
                continue
            kept.append(r)
        arch_rows = kept
    return header, arch_rows + main_rows


def read_full_log(gc, tab: str, since: str = "") -> tuple[list[str], list[list[str]]]:
    """Archive + main-sheet rows of one log as one table (values as text), oldest
    first: the whole history, for analysis. Rows an interrupted run copied but
    had not yet deleted are counted once."""
    code_header = dict(LOGS)[tab]
    ah, arows = read_archive(gc, tab, since=since)
    vals = c.open_tab(gc, tab, code_header).get_all_values(
        value_render_option=gspread.utils.ValueRenderOption.unformatted)
    mh = [str(h) for h in vals[0]] if vals else list(code_header)
    mrows = [[cell_text(v) for v in r] + [""] * (len(mh) - len(r)) for r in vals[1:]]
    if since:
        mtip = mh.index("Tip (ET)")
        mrows = [r for r in mrows if game_date(r[mtip]) >= since]
    return merge_logs(ah, arows, mh, mrows)


# ── Checks that write nothing to the main sheet ──────────────────────────────
def dry_run(gc, today: date) -> dict:
    """What a real run on `today` would move, packed and decoded back in memory.
    Reads the main sheet only; writes nothing anywhere."""
    cutoff = cutoff_for(today)
    out: dict = {"cutoff": cutoff}
    for tab, code_header in LOGS:
        main = c.open_tab(gc, tab, code_header)
        header = [str(h) for h in main.row_values(1)]
        width, tip = len(header), header.index("Tip (ET)")
        tips = main.col_values(tip + 1)[1:]
        prefix = old_prefix(tips, cutoff)
        rows: list[list[str]] = []
        for s in range(0, prefix, CHUNK_ROWS):
            rows += read_block(main, 2 + s, 1 + min(prefix, s + CHUNK_ROWS), width)
        nxt = read_block(main, prefix + 2, prefix + 2, width) if prefix else []
        continues = bool(nxt) and bool(rows) and group_key(header, nxt[0]) == group_key(header, rows[-1])
        bounds = movable(group_bounds(header, rows), prefix, prefix, len(tips), continues)
        packed = [x for s, e in bounds for x in pack(header, rows, s, e, "dry run")]
        for row, s, e in packed:
            h, back, cs = decode(row[DATA_COL - 1])
            if h != header or back != rows[s:e] or cs != row[CHECKSUM_COL - 1]:
                raise ArchiveError(f"dry run: {tab} group at row {s + 2} does not round-trip")
        n = bounds[-1][1] if bounds else 0
        lens = [len(row[DATA_COL - 1]) for row, _, _ in packed]
        out[tab] = {"rows_to_move": n, "of_rows": len(tips), "groups": len(bounds), "archive_rows": len(packed),
                    "games": f"{game_date(rows[0][tip])} to {game_date(rows[n - 1][tip])}" if n else "",
                    "largest_cell": max(lens, default=0),
                    "average_cell": round(sum(lens) / len(lens)) if lens else 0,
                    "main_cells_freed": n * width, "archive_cells_used": len(packed) * len(ARCHIVE_HEADER)}
    return out


def self_test(gc) -> str:
    """Round trip on the archive sheet itself, in a temporary tab that is removed
    afterwards: pack realistic rows, write them, read them back the way a real
    run does, compare. Also proves a CELL_LIMIT-sized cell survives the trip."""
    if not c.NBA_ARCHIVE_SHEET_ID:
        return "archive sheet not set up"
    sh = c.spreadsheet(gc, c.NBA_ARCHIVE_SHEET_ID)
    header = list(t.PROJECTION_LOG_HEADER)
    rows = []
    for k in range(240):
        r = [f"v{k}-{j}" for j in range(len(header))]
        r[header.index("Date")], r[header.index("Run")] = "2026-12-01", f"1{k // 60}:00"
        r[header.index("Pass")], r[header.index("Event ID")] = "entry", f"ev{k // 60}"
        r[header.index("Tip (ET)")], r[header.index("Game")] = "2026-12-01 07:00 PM", 'Odd, "quoted"\ngame é'
        r[header.index("Model Mean")] = cell_text(12.25 + k)
        rows.append(r)
    packed = [x for s, e in group_bounds(header, rows) for x in pack(header, rows, s, e, "self-test")]
    big = "x" * CELL_LIMIT
    ws = sh.add_worksheet(title="Self-test", rows=50, cols=len(ARCHIVE_HEADER))
    try:
        ws.update([ARCHIVE_HEADER], "A1", value_input_option="RAW")
        ws.append_rows([row for row, _, _ in packed] + [["", "", "", "", "", 0, "big", big]],
                       value_input_option="RAW")
        where = _checksum_rows(ws)
        cells = ws.batch_get([f"{DATA_LETTER}{where[row[CHECKSUM_COL - 1]]}" for row, _, _ in packed]
                             + [f"{DATA_LETTER}{where['big']}"])
        for (row, s, e), got in zip(packed, cells):
            h, back, cs = decode(got[0][0])
            if h != header or back != rows[s:e] or cs != row[CHECKSUM_COL - 1]:
                raise ArchiveError("self-test: a copy did not read back identically")
        if cells[-1][0][0] != big:
            raise ArchiveError(f"self-test: a {CELL_LIMIT:,}-character cell did not survive")
    finally:
        sh.del_worksheet(ws)
    first = (f"round trip ok: {len(rows)} rows in {len(packed)} archive rows read back identically, "
             f"and a {CELL_LIMIT:,}-character cell survived")

    # The whole move on Google itself: copy, read back, compare, delete through
    # the never-retrying client, check — on a temporary "main" tab, never the
    # real one. Then once more, which must move nothing.
    header = list(t.LINE_LOG_HEADER)
    src = []
    for day in ("2026-11-01", "2026-11-02", "2026-11-03"):
        for g in range(2):
            for k, pass_name in enumerate(("entry", "close")):
                for q in range(3):
                    src.append([f"{day}T2{g}:{k}5:00+00:00", pass_name, f"selftest{day[-2:]}{g}",
                                f'Team "A", {g} @ Team B', f"{day} 0{7 + g}:00 PM",
                                f"{day}T2{g + 3}:00:00+00:00", f"Player {q} é", "Points",
                                f"Player {q} Over", 10.5 + q, -110 - q, "DraftKings", 3 if q else 1])
    expect = [[cell_text(v) for v in r] for r in src]
    main_ws = sh.add_worksheet(title="Self-test main", rows=len(src) + 10, cols=len(header))
    arch_ws = sh.add_worksheet(title="Self-test archive", rows=20, cols=len(ARCHIVE_HEADER))
    try:
        main_ws.update([header] + src, "A1", value_input_option="RAW")
        arch_ws.update([ARCHIVE_HEADER], "A1", value_input_option="RAW")
        plain = c.get_client(retry=False).open_by_key(c.NBA_ARCHIVE_SHEET_ID).worksheet(main_ws.title)
        res = archive_log(main_ws, plain, arch_ws, "2026-11-03", "self-test")
        left = read_block(main_ws, 2, len(src) + 1, len(header))
        back = []
        for r in arch_ws.get_all_values()[1:]:
            back += decode(r[DATA_COL - 1])[1]
        if res["moved"] != 24 or left != expect[24:] or back != expect[:24]:
            raise ArchiveError(f"self-test: the move did not come out exact ({res})")
        again = archive_log(main_ws, plain, arch_ws, "2026-11-03", "self-test")
        if again["moved"] or len(arch_ws.get_all_values()) != 1 + res["groups"]:
            raise ArchiveError("self-test: a second run moved or copied something")
    finally:
        sh.del_worksheet(main_ws)
        sh.del_worksheet(arch_ws)
    return (f"{first}; full move ok: {res['moved']} of {len(src)} rows moved as {res['groups']} checks, "
            "the rest untouched, a second run moved nothing; temporary tabs removed")


def main() -> int:
    ap = argparse.ArgumentParser(description="NBA log archive: status, dry run, self-test (never deletes)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--today", help="dry run as if today were this ET date (YYYY-MM-DD)")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    gc = c.get_client()
    if args.status:
        print(status(gc))
    if args.dry_run:
        today = date.fromisoformat(args.today) if args.today else c.now_utc().astimezone(c.ET).date()
        print(dry_run(gc, today))
    if args.self_test:
        print(self_test(gc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
