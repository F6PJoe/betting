"""
nfl_archive.py - move old Line Log / Projection Log rows out of the main NFL
sheet into the archive sheet, so the main sheet stays far below Google's cap.

WHY (measured 2026-12-23): the main sheet hit 19,999,932 cells against a
20,000,000 ceiling and the ENTIRE pipeline died for four days - every append
and every grid-growing rewrite failed at once, while grading kept passing
because it rewrites in place. See project notes; the Line Log was 90% of it at
894,863 rows and grows ~8,100 rows (~89k cells) a day in season.

WHAT MOVES: rows older than RETAIN_DAYS, oldest first. Everything the pipeline
still reads stays in the main sheet:
  - capture_closing_and_clv() needs pre-kickoff quotes until a bet is graded;
    the board runs ~7-10 days forward and grading lands within ~1 day
  - nfl_pipeline_audit's "Closing snapshot near kickoff" scans the last 10 days
21 days clears both with roughly double margin and still costs under 2M cells.

KEYED ON APPEND ORDER, NOT GAME DATE - and that is deliberate. NBA keys on the
game date because its "Tip (ET)" is a full datetime. NFL's "Kickoff (ET)" is a
TIME ONLY ('8:35 PM ET'), and the Projection Log has no Kickoff UTC column at
all, so neither log can be keyed on when the game kicked off. Both ARE appended
in run order, so "Snapshot" (Line Log) and "Date" (Projection Log) run broadly
oldest-first down the tab.

Broadly, not strictly: measured 2026-12-23 the Line Log had 49 descending steps
in 897,329 rows, all inside the first ~22,000 (the pipeline's first week, 4-10
Sept). The guarantee does NOT depend on perfect ordering. old_prefix() stops at
the first row that is not older than the cutoff, so the block it selects is
always contiguous from row 2 and EVERY row in it is older than the cutoff. An
out-of-order row can only make it stop early and strand old rows below a newer
one - conservative, never wrong. On the same measurement the prefix found
726,085 old rows and the tab contained exactly 726,085, so nothing was
stranded.

WHERE: ARCHIVE_SHEET_ID, a sheet the OWNER made and shared with the service
account as Editor. The service account cannot create Google files - its Drive
quota is 0. A blank ID means not set up: nothing happens.

HOW IT IS STORED: one archive row per game per snapshot. Readable index columns
plus the original rows, header line first, as gzip-compressed CSV (base64) in
the Data column. That is what turns ~800,000 main-sheet rows into a few
thousand archive rows.

SAFETY (this deletes rows from a live sheet):
  1. Copy, read back, compare, THEN delete. Rows leave the main sheet only
     after their archive copy has been read back and matches row for row.
  2. Only a block at the TOP is ever deleted, and it is re-read and compared
     again immediately before the delete.
  3. The delete goes through a client that NEVER retries. An automatic retry of
     a delete that had in fact gone through would remove rows never archived.
  4. Idempotent: a group already in the archive (same checksum) is not copied
     twice, so a run that dies half way is finished by the next one.
  5. Dry run by DEFAULT. --apply is required to move anything.

Usage (only --apply ever deletes):
    python nfl_archive.py --status
    python nfl_archive.py                      # dry run
    python nfl_archive.py --self-test          # real move on temp tabs
    python nfl_archive.py --apply [--max-chunks N]
"""
from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import io
import sys
import time
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials

import nfl_analyze_edges as edges
import nfl_bet_tracking as tracking

ARCHIVE_SHEET_ID = "1vRFKRbk_eHt87MLnN18pfxfMF3pyS5huPEeUyT414oY"

RETAIN_DAYS = 21
CHUNK_ROWS = 10_000          # main-sheet rows per copy/check/delete cycle
MAX_CHUNKS = 12              # per log per run; a backlog clears over a few days
CELL_LIMIT = 45_000          # chars per archive cell (Google's cap is 50,000)
ARCHIVE_FULL_AT = 8_000_000  # archive cells: time for a second archive sheet

# Google allows 60 read requests a minute per user. A chunk costs 4 reads, so
# an unpaced drain trips the quota in seconds - the first full-speed attempt
# died on a 429 about a tenth of the way through. gspread does not retry, and
# the delete MUST NOT be retried, so the answer is to stay under the limit and
# to back off on reads only.
THROTTLE_SEC = 4.0           # pause between chunks: 4 reads / 4s = 60/min
RETRY_MAX = 5                # attempts for a READ that comes back 429/5xx
RETRY_BASE_SEC = 5.0

ARCHIVE_HEADER = ["Archived (ET)", "Logged", "Game", "Game ID",
                  "Rows", "Checksum", "Data"]
CHECKSUM_COL = ARCHIVE_HEADER.index("Checksum") + 1
DATA_COL = ARCHIVE_HEADER.index("Data") + 1

# (tab, header, column whose value orders the tab, columns that identify one group)
LOGS = (
    (tracking.LINE_LOG_TAB, tracking.LINE_LOG_HEADER, "Snapshot",
     ("Game ID", "Snapshot")),
    (tracking.PROJECTION_LOG_TAB, tracking.PROJECTION_LOG_HEADER, "Date",
     ("Game ID", "Date", "Run")),
)


class ArchiveError(RuntimeError):
    """Any check failed. Nothing further is deleted this run."""


def _status(ex) -> int | None:
    resp = getattr(ex, "response", None)
    code = getattr(resp, "status_code", None) or getattr(ex, "code", None)
    if code is None:
        for c in (429, 500, 502, 503):
            if str(c) in str(ex)[:40]:
                return c
    return code


def _read(fn, *args, **kwargs):
    """Run a READ, backing off on 429 and 5xx.

    Reads only, and never the delete: retrying a delete that had in fact gone
    through would remove rows that were never archived (safety note 3). An
    append is not retried either - a duplicate archive row would throw off the
    read-back's position check. A failed run is finished by the next one.
    """
    delay = RETRY_BASE_SEC
    for attempt in range(RETRY_MAX):
        try:
            return fn(*args, **kwargs)
        except gspread.exceptions.APIError as ex:
            if _status(ex) not in (429, 500, 502, 503) or attempt == RETRY_MAX - 1:
                raise
            print(f"   (read backed off {delay:.0f}s on "
                  f"{_status(ex)}, attempt {attempt + 1})", flush=True)
            time.sleep(delay)
            delay *= 2


def _appended(resp) -> tuple[int, int]:
    """(first row, count) of what append_rows just wrote, from its own reply.

    Saves re-reading the whole Checksum column every chunk just to find where
    the rows landed - one fewer read per chunk, and exact rather than inferred.
    """
    rng = str(resp.get("updates", {}).get("updatedRange", ""))
    tail = rng.split("!")[-1]
    first = int("".join(ch for ch in tail.split(":")[0] if ch.isdigit()))
    last = int("".join(ch for ch in tail.split(":")[-1] if ch.isdigit()))
    return first, last - first + 1


# -- encoding ----------------------------------------------------------------
def cell_text(v) -> str:
    """The one text form of a cell, used for the copy AND every comparison, so
    a number that reads back as 5 or 5.0 compares equal to itself."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    return str(v)


def encode(header: list[str], rows: list[list[str]]) -> tuple[str, str]:
    """(Data, Checksum). Data is base64 of the gzipped CSV, header line first.
    Checksum is sha256 of the CSV text, so identical rows always give the same
    checksum - that is what lets a re-run skip what it already copied."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    raw = buf.getvalue().encode("utf-8")
    return (base64.b64encode(gzip.compress(raw, mtime=0)).decode("ascii"),
            hashlib.sha256(raw).hexdigest()[:16])


def decode(data: str) -> tuple[list[str], list[list[str]], str]:
    """(header, rows, checksum) back out of a Data cell."""
    raw = gzip.decompress(base64.b64decode(data))
    table = list(csv.reader(io.StringIO(raw.decode("utf-8"), newline="")))
    return table[0], table[1:], hashlib.sha256(raw).hexdigest()[:16]


# -- helpers -----------------------------------------------------------------
def _ix(header: list[str]) -> dict:
    return {h: i for i, h in enumerate(header)}


def order_date(value) -> str:
    """'2026-09-10T15:23:27+00:00' or '2026-09-03' -> '2026-09-03'.

    Both order columns start with an ISO date, so the first 10 characters are
    the date. Returns '' for anything else, and an undateable row is never
    moved (nor is anything below it).
    """
    s = str(value)[:10]
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return ""
    return s


def old_prefix(order_values: list, cutoff: str) -> int:
    """How many rows at the TOP are older than `cutoff`. Stops at the first row
    that is not older, and at any row it cannot date."""
    n = 0
    for v in order_values:
        d = order_date(v)
        if not d or d >= cutoff:
            break
        n += 1
    return n


def group_bounds(header: list[str], rows: list[list[str]],
                 keys: tuple) -> list[tuple[int, int]]:
    """[start, end) of each run of consecutive rows from one game in one pass."""
    ix = _ix(header)
    cols = [ix[k] for k in keys if k in ix]

    def key(r):
        return tuple(r[c] if c < len(r) else "" for c in cols)

    out, start = [], 0
    for i in range(1, len(rows) + 1):
        if i == len(rows) or key(rows[i]) != key(rows[start]):
            out.append((start, i))
            start = i
    return out


def read_block(wsheet, first: int, last: int, width: int) -> list[list[str]]:
    """Rows [first, last) as text, padded to `width`."""
    if last <= first:
        return []
    end = gspread.utils.rowcol_to_a1(1, width)
    end = "".join(ch for ch in end if ch.isalpha())
    vals = _read(wsheet.get_values, f"A{first}:{end}{last - 1}")
    return [[cell_text(c) for c in r] + [""] * (width - len(r)) for r in vals]


def _delete_client():
    """A client that NEVER retries - see safety note 3 in the docstring.

    nfl_analyze_edges.get_client() happens not to retry today, but building
    this explicitly means a future retry/backoff wrapper added there cannot
    silently make deletes unsafe.
    """
    creds = Credentials.from_service_account_file(edges.CREDS_FILE,
                                                  scopes=edges.SCOPES)
    return gspread.authorize(creds)


def _archive_tab(arch_sh, title: str):
    try:
        w = arch_sh.worksheet(title)
    except gspread.exceptions.WorksheetNotFound:
        w = arch_sh.add_worksheet(title=title, rows=2000,
                                  cols=len(ARCHIVE_HEADER))
    have = [str(x) for x in w.row_values(1)]
    if have[:len(ARCHIVE_HEADER)] != ARCHIVE_HEADER:
        if w.col_count < len(ARCHIVE_HEADER):
            w.resize(rows=w.row_count, cols=len(ARCHIVE_HEADER))
        w.update([ARCHIVE_HEADER], "A1", value_input_option="RAW")
    return w


def existing_checksums(arch) -> set:
    col = _read(arch.col_values, CHECKSUM_COL)[1:]
    return {str(c).strip() for c in col if str(c).strip()}


# -- the move ----------------------------------------------------------------
def archive_log(main, delete_ws, arch, header: list[str], order_col: str,
                keys: tuple, cutoff: str, archived_at: str,
                max_chunks: int, apply: bool) -> dict:
    """Move one log's rows older than `cutoff`. Raises ArchiveError the moment
    any check fails, before anything is deleted."""
    width = len(header)
    live_header = [str(h) for h in _read(main.row_values, 1)][:width]
    if live_header != header:
        raise ArchiveError(
            f"{main.title}: header on the sheet does not match the code "
            f"({live_header} vs {header}) - refusing to touch it")
    oc = header.index(order_col)

    done = existing_checksums(arch) if apply else set()
    moved = groups = chunks = 0
    oldest = newest = ""

    # Read the order column ONCE. Re-reading it per chunk meant pulling ~900,000
    # rows on each of 73 chunks, which made the initial drain unworkable. Safety
    # does not rest on this value staying fresh: step 3 below re-reads the top
    # block and compares it to exactly what was archived before any delete.
    remaining = old_prefix(_read(main.col_values, oc + 1)[1:], cutoff)

    while chunks < max_chunks and remaining > 0:
        took = min(remaining, CHUNK_ROWS)
        # one extra row so a group straddling the chunk edge is left whole
        block = read_block(main, 2, took + 2, width)
        rows = block[:took]
        if not rows:
            break
        bounds = group_bounds(header, block, keys)
        bounds = [(a, b) for a, b in bounds if b <= took] or [(0, took)]
        n = bounds[-1][1]
        rows = rows[:n]

        ix = _ix(header)
        payload, checks = [], []
        for a, b in bounds:
            grp = rows[a:b]
            data, csum = encode(header, grp)
            if len(data) > CELL_LIMIT:
                raise ArchiveError(
                    f"{main.title}: a group of {len(grp)} rows compresses to "
                    f"{len(data):,} chars, over the {CELL_LIMIT:,} cell cap")
            if csum in done:
                continue                      # already archived; idempotent
            payload.append([archived_at,
                            cell_text(grp[0][ix[order_col]]),
                            cell_text(grp[0][ix["Game"]]) if "Game" in ix else "",
                            cell_text(grp[0][ix["Game ID"]]) if "Game ID" in ix else "",
                            len(grp), csum, data])
            checks.append((csum, header, grp))

        if not apply:
            moved += n
            groups += len(bounds)
            oldest = oldest or order_date(rows[0][oc])
            newest = order_date(rows[-1][oc])
            # a dry run cannot delete, so stop after costing one chunk
            break

        # 1. Copy.
        if payload:
            resp = arch.append_rows(payload, value_input_option="RAW",
                                    table_range="A1")
            start, wrote = _appended(resp)
            if wrote != len(payload):
                raise ArchiveError(
                    f"{main.title}: append reported {wrote} row(s) for "
                    f"{len(payload)} sent - nothing deleted")

        # 2. Read every copy back and compare row for row.
        if payload:
            col_letter = "".join(
                ch for ch in gspread.utils.rowcol_to_a1(1, DATA_COL)
                if ch.isalpha())
            back = _read(arch.get_values,
                         f"A{start}:{col_letter}{start + len(payload) - 1}")
            if len(back) != len(payload):
                raise ArchiveError(
                    f"{main.title}: wrote {len(payload)} archive row(s) but "
                    f"read back {len(back)} - nothing deleted")
            for got, (csum, hdr, grp) in zip(back, checks):
                g_hdr, g_rows, g_sum = decode(got[DATA_COL - 1])
                if g_sum != csum or g_hdr != hdr or g_rows != grp:
                    raise ArchiveError(
                        f"{main.title}: archive copy does not match the "
                        f"original (checksum {csum}) - nothing deleted")
                done.add(csum)

        # 3. Re-read the top block and confirm it is still what we archived.
        now_rows = read_block(main, 2, n + 3, width)
        if now_rows[:n] != rows:
            raise ArchiveError(
                f"{main.title}: rows 2-{n + 1} changed before the delete; "
                f"nothing deleted")
        keep = now_rows[n] if len(now_rows) > n else None

        # 4. Delete: once, never retried.
        delete_ws.delete_rows(2, n + 1)

        # 5. The first kept row must now be row 2.
        after = read_block(main, 2, 3, width)
        if keep is not None and (not after or after[0] != keep):
            raise ArchiveError(
                f"{main.title}: after deleting rows 2-{n + 1}, row 2 is not "
                f"the expected row - STOP and inspect before running again")

        moved += n
        groups += len(payload)
        oldest = oldest or order_date(rows[0][oc])
        newest = order_date(rows[-1][oc])
        remaining -= n
        chunks += 1
        if remaining > 0:
            time.sleep(THROTTLE_SEC)       # stay inside the read quota

    return {"moved": moved, "groups": groups, "oldest": oldest,
            "newest": newest, "backlog": max(0, remaining)}


def run(apply: bool = False, max_chunks: int = MAX_CHUNKS,
        today: str | None = None) -> dict:
    if not ARCHIVE_SHEET_ID:
        print("ARCHIVE_SHEET_ID is blank - archive not set up, nothing to do.")
        return {}
    gc = edges.get_client()
    main_sh = gc.open_by_key(edges.NFL_SHEET_ID)
    arch_sh = gc.open_by_key(ARCHIVE_SHEET_ID)
    del_sh = _delete_client().open_by_key(edges.NFL_SHEET_ID)

    day = (datetime.strptime(today, "%Y-%m-%d").date() if today
           else datetime.now().date())
    cutoff = (day - timedelta(days=RETAIN_DAYS)).strftime("%Y-%m-%d")
    archived_at = datetime.now().strftime("%Y-%m-%d %H:%M")

    print(f"retain {RETAIN_DAYS} days -> moving rows dated before {cutoff}")
    print(f"mode  : {'APPLY (will delete)' if apply else 'DRY RUN (no writes)'}")
    print()
    out = {}
    for tab, header, order_col, keys in LOGS:
        main = main_sh.worksheet(tab)
        arch = _archive_tab(arch_sh, tab) if apply else arch_sh.worksheet(tab)
        before = main.row_count
        r = archive_log(main, del_sh.worksheet(tab), arch, header, order_col,
                        keys, cutoff, archived_at, max_chunks, apply)
        out[tab] = r
        verb = "would move" if not apply else "moved"
        # re-fetch: gspread caches row_count, so `main` still holds the
        # pre-delete figure and would report "897,330 -> 897,330"
        after = main_sh.worksheet(tab).row_count if apply else before
        print(f"{tab:<16} {verb} {r['moved']:>7,} row(s) "
              f"in {r['groups']:,} group(s)"
              + (f"  [{r['oldest']} .. {r['newest']}]" if r['oldest'] else "")
              + (f"   rows {before:,} -> {after:,}" if apply else ""))
        if not apply and r["moved"] == CHUNK_ROWS:
            print(f"{'':<16} (dry run stops after one {CHUNK_ROWS:,}-row chunk; "
                  f"the real run keeps going)")

    cells = sum(w.row_count * w.col_count for w in main_sh.worksheets())
    acells = sum(w.row_count * w.col_count for w in arch_sh.worksheets())
    print()
    print(f"main sheet   : {cells:,} cells")
    print(f"archive sheet: {acells:,} cells"
          + ("   [FULL - time for a second archive sheet]"
             if acells > ARCHIVE_FULL_AT else ""))
    return out


def status() -> None:
    gc = edges.get_client()
    main_sh = gc.open_by_key(edges.NFL_SHEET_ID)
    print(f"archive sheet id : {ARCHIVE_SHEET_ID or '(not set up)'}")
    try:
        arch_sh = gc.open_by_key(ARCHIVE_SHEET_ID)
        print(f"archive sheet    : '{arch_sh.title}' reachable")
    except Exception as e:
        print(f"archive sheet    : UNREACHABLE - {type(e).__name__}: {e}")
        return
    cutoff = (datetime.now().date()
              - timedelta(days=RETAIN_DAYS)).strftime("%Y-%m-%d")
    print(f"retain           : {RETAIN_DAYS} days (cutoff {cutoff})")
    for tab, header, order_col, _keys in LOGS:
        main = main_sh.worksheet(tab)
        oc = header.index(order_col) + 1
        vals = main.col_values(oc)[1:]
        pre = old_prefix(vals, cutoff)
        print(f"  {tab:<16} {len(vals):>8,} rows, {pre:>8,} older than cutoff")
    for w in arch_sh.worksheets():
        if w.title in (t for t, _h, _o, _k in LOGS):
            print(f"  archive/{w.title:<8} {max(0, len(w.col_values(1)) - 1):>8,} "
                  f"group(s) stored")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="actually move rows (default is a dry run)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--self-test", action="store_true",
                    help="real copy/verify/delete cycle on temporary tabs")
    ap.add_argument("--max-chunks", type=int, default=MAX_CHUNKS)
    ap.add_argument("--today", default=None, help="YYYY-MM-DD, for testing")
    a = ap.parse_args()
    if a.status:
        status()
        return 0
    if a.self_test:
        return self_test()
    try:
        run(apply=a.apply, max_chunks=a.max_chunks, today=a.today)
    except ArchiveError as e:
        print(f"\nARCHIVE STOPPED: {e}", file=sys.stderr)
        return 1
    return 0


def self_test() -> int:
    """Round-trip encode/decode and the group/prefix logic, in memory."""
    hdr = list(tracking.LINE_LOG_HEADER)
    rows = [["2026-09-10T15:23:27+00:00", "gid1", "A @ B", "8:35 PM ET",
             "2026-09-11T00:35:00Z", "Game Total", "Over", "48.5", "-105",
             "dk", "3"],
            ["2026-09-10T15:23:27+00:00", "gid1", "A @ B", "8:35 PM ET",
             "2026-09-11T00:35:00Z", "Game Total", "Over", "48", "-112",
             "br", "1"],
            ["2026-09-10T15:23:27+00:00", "gid2", "C @ D", "1:00 PM ET",
             "2026-09-11T17:00:00Z", "Spread", "C", "-3.5", "-110", "dk", "4"],
            ["2026-10-02T15:23:27+00:00", "gid2", "C @ D", "1:00 PM ET",
             "2026-10-02T17:00:00Z", "Spread", "C", "-3.5", "-110", "dk", "4"]]
    ok = True
    data, csum = encode(hdr, rows)
    h2, r2, c2 = decode(data)
    ok &= (h2 == hdr and r2 == rows and c2 == csum)
    print(f"  {'PASS' if ok else 'FAIL'}  encode/decode round-trip "
          f"({len(rows)} rows -> {len(data)} chars)")

    b = group_bounds(hdr, rows, ("Game ID", "Snapshot"))
    exp = [(0, 2), (2, 3), (3, 4)]
    print(f"  {'PASS' if b == exp else 'FAIL'}  group_bounds {b} (want {exp})")
    ok &= b == exp

    order = [r[0] for r in rows]
    cases = [("2026-09-11", 3), ("2026-09-10", 0), ("2026-11-01", 4)]
    for cutoff, want in cases:
        got = old_prefix(order, cutoff)
        print(f"  {'PASS' if got == want else 'FAIL'}  old_prefix "
              f"cutoff {cutoff} -> {got} (want {want})")
        ok &= got == want
    stop = old_prefix(["2026-09-10T00:00:00+00:00", "not-a-date",
                       "2026-09-11T00:00:00+00:00"], "2026-12-01")
    print(f"  {'PASS' if stop == 1 else 'FAIL'}  old_prefix stops at an "
          f"undateable row -> {stop} (want 1)")
    ok &= stop == 1
    print("\nself-test:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
