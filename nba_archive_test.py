"""
Offline tests for nba_archive.py — no Google calls. A fake worksheet stands in
for the main tab and the archive tab, so the whole copy / read back / compare /
delete cycle runs here, including the failure paths that matter on a live
sheet: a crash between copy and delete, a delete that went through but reported
an error, rows that change under the job, and a corrupted copy.

    python nba_archive_test.py
"""
import re
import sys

import gspread

import nba_archive as ar
import nba_tracking as t


# ── A fake gspread Worksheet ─────────────────────────────────────────────────
def _col(letters: str) -> int:
    return gspread.utils.a1_to_rowcol(letters + "1")[1]


class FakeWS:
    def __init__(self, title, header, rows=()):
        self.title = title
        self.grid = [list(header)] + [list(r) for r in rows]
        self.before_get = None        # hook(self, a1) run before every get()
        self.deletes = 0

    def _trim(self, rows):
        rows = [list(r) for r in rows]
        for r in rows:
            while r and r[-1] in ("", None):
                r.pop()
        while rows and not rows[-1]:
            rows.pop()
        return rows

    def row_values(self, i):
        return self._trim([self.grid[i - 1]])[0] if i <= len(self.grid) and any(self.grid[i - 1]) else []

    def col_values(self, j):
        vals = [ar.cell_text(r[j - 1]) if len(r) >= j else "" for r in self.grid]
        while vals and vals[-1] == "":
            vals.pop()
        return vals

    def get(self, a1, value_render_option=None):
        if self.before_get:
            self.before_get(self, a1)
        m = re.fullmatch(r"([A-Z]+)(\d+)(?::([A-Z]+)(\d*))?", a1)
        c1, r1 = _col(m.group(1)), int(m.group(2))
        c2 = _col(m.group(3)) if m.group(3) else c1
        r2 = int(m.group(4)) if m.group(4) else (len(self.grid) if m.group(3) else r1)
        block = [(self.grid[r - 1] + [""] * c2)[c1 - 1:c2] if r <= len(self.grid) else []
                 for r in range(r1, r2 + 1)]
        return self._trim(block)

    def batch_get(self, ranges, **_):
        return [self.get(a1) for a1 in ranges]

    def append_rows(self, rows, value_input_option=None):
        while len(self.grid) > 1 and not any(str(v) for v in self.grid[-1]):
            self.grid.pop()
        self.grid.extend(list(r) for r in rows)

    def delete_rows(self, start, end):
        self.deletes += 1
        del self.grid[start - 1:end]

    def data(self):
        return [list(r) for r in self.grid[1:]]


H = list(t.LINE_LOG_HEADER)


def line_rows():
    """Three game dates; two games a day; two passes a game; three quotes a pass.
    Mixed types like the real tab: float lines, int prices, awkward text."""
    rows = []
    for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
        for g in range(2):
            for k, pass_name in enumerate(("entry", "close")):
                snap = f"{day}T2{g}:{k}5:00+00:00"
                for q in range(3):
                    rows.append([snap, pass_name, f"ev{day[-2:]}{g}", f'Team "A", {g} @ Team B',
                                 f"{day} 0{7 + g}:00 PM", f"{day}T2{g + 3}:00:00+00:00", f"Player {q} é",
                                 "Points", f"Player {q} Over", 10.5 + q, -110 - q, "DraftKings", 3 if q else 1])
    return rows


def fresh_pair(rows=None):
    main = FakeWS("Line Log", H, line_rows() if rows is None else rows)
    arch = FakeWS("Line Log", ar.ARCHIVE_HEADER)
    return main, arch


def text(rows):
    return [[ar.cell_text(v) for v in r] for r in rows]


def archived_rows(arch):
    """Decode every archive row in order (dedupe by checksum, like read_archive)."""
    seen, out = set(), []
    for r in arch.data():
        if r[ar.CHECKSUM_COL - 1] in seen:
            continue
        seen.add(r[ar.CHECKSUM_COL - 1])
        h, rows, cs = ar.decode(r[ar.DATA_COL - 1])
        assert h == H and cs == r[ar.CHECKSUM_COL - 1]
        out += rows
    return out


# ── Tests ─────────────────────────────────────────────────────────────────────
def test_cell_text():
    assert [ar.cell_text(v) for v in (5, 5.0, 4.5, -110, True, False, None, "x", 0.1)] == \
        ["5", "5", "4.5", "-110", "TRUE", "FALSE", "", "x", "0.1"]


def test_roundtrip():
    rows = [['a,b', 'he said "hi"', "line1\nline2", "é ü 中", "", "  space "], ["1", "", "", "", "", ""]]
    data, cs = ar.encode(["h1", "h2", "h3", "h4", "h5", "h6"], rows)
    h, back, cs2 = ar.decode(data)
    assert h == ["h1", "h2", "h3", "h4", "h5", "h6"] and back == rows and cs == cs2
    assert ar.encode(["h1", "h2", "h3", "h4", "h5", "h6"], rows) == (data, cs)   # deterministic


def test_old_prefix():
    assert ar.old_prefix(["2026-12-01 07:00 PM", "2026-12-02 x", "2026-12-03 y"], "2026-12-03") == 2
    assert ar.old_prefix(["2026-12-01", "", "2026-12-01"], "2026-12-03") == 1          # blank stops
    assert ar.old_prefix(["2026-12-01", "TBD", "2026-12-01"], "2026-12-03") == 1       # undatable stops
    assert ar.old_prefix(["2026-12-05"], "2026-12-03") == 0
    assert ar.old_prefix([], "2026-12-03") == 0


def test_group_bounds():
    rows = text(line_rows())
    b = ar.group_bounds(H, rows)
    assert len(b) == 12 and all(e - s == 3 for s, e in b) and b[0] == (0, 3) and b[-1] == (33, 36)


def test_pack_splits_long_groups():
    rows = text(line_rows())[:3]
    saved = ar.CELL_LIMIT
    try:
        ar.CELL_LIMIT = len(ar.encode(H, rows[:1])[0]) + 10      # room for one row per cell
        packed = ar.pack(H, rows, 0, 3, "now")
    finally:
        ar.CELL_LIMIT = saved
    assert len(packed) == 3
    back = [r for row, _, _ in packed for r in ar.decode(row[ar.DATA_COL - 1])[1]]
    assert back == rows and [p[0][5] for p in packed] == [1, 1, 1]


def test_full_cycle():
    main, arch = fresh_pair()
    before = text(main.data())
    res = ar.archive_log(main, main, arch, "2026-12-03", "2026-12-06 04:00 AM")
    assert res["moved"] == 24 and res["groups"] == 8 and res["from"] == "2026-12-01" and res["to"] == "2026-12-02"
    assert text(main.data()) == before[24:]                     # Dec 3 kept, in order, unchanged
    assert archived_rows(arch) == before[:24]                    # Dec 1-2 copied exactly
    idx = arch.data()[0]
    assert idx[1:6] == ["2026-12-01", 'Team "A", 0 @ Team B', "entry", "2026-12-01 03:05 PM", 3]
    assert main.deletes == 1
    again = ar.archive_log(main, main, arch, "2026-12-03", "later")   # nothing left to move
    assert again["moved"] == 0 and len(arch.data()) == 8 and main.deletes == 1


def test_crash_before_delete_then_rerun():
    main, arch = fresh_pair()
    before = text(main.data())

    class Boom(Exception):
        pass

    class NoDelete:
        def delete_rows(self, *_):
            raise Boom("network died before the delete reached Google")
    try:
        ar.archive_log(main, NoDelete(), arch, "2026-12-03", "t1")
        raise AssertionError("should have raised")
    except Boom:
        pass
    assert text(main.data()) == before and len(arch.data()) == 8          # copied, nothing deleted
    res = ar.archive_log(main, main, arch, "2026-12-03", "t2")           # next morning
    assert res["moved"] == 24 and len(arch.data()) == 8                  # no duplicate copies
    assert text(main.data()) == before[24:] and archived_rows(arch) == before[:24]


def test_delete_went_through_but_errored():
    main, arch = fresh_pair()
    before = text(main.data())

    class AppliedThenError:
        def delete_rows(self, a, b):
            main.delete_rows(a, b)
            raise RuntimeError("503 after the delete was applied")
    try:
        ar.archive_log(main, AppliedThenError(), arch, "2026-12-03", "t1")
        raise AssertionError("should have raised")
    except RuntimeError:
        pass
    assert main.deletes == 1                                             # never retried
    assert text(main.data()) == before[24:] and archived_rows(arch) == before[:24]
    res = ar.archive_log(main, main, arch, "2026-12-03", "t2")
    assert res["moved"] == 0 and text(main.data()) == before[24:]         # nothing else touched


def test_rows_change_before_delete():
    main, arch = fresh_pair()
    before = text(main.data())
    calls = {"n": 0}

    def sneak(ws, a1):
        calls["n"] += 1
        if calls["n"] == 2:                                   # the pre-delete re-read
            ws.grid.insert(1, ["2026-11-30T00:00:00+00:00", "entry", "x", "x", "2026-11-30 07:00 PM",
                               "", "Intruder", "Points", "Intruder Over", 1.5, 100, "FanDuel", 1])
    main.before_get = sneak
    try:
        ar.archive_log(main, main, arch, "2026-12-03", "t1")
        raise AssertionError("should have raised")
    except ar.ArchiveError as e:
        assert "changed before the delete" in str(e)
    assert main.deletes == 0 and text(main.data())[1:] == before


def test_corrupt_copy_blocks_delete():
    main, arch = fresh_pair()
    before = text(main.data())
    real_append = arch.append_rows

    def corrupting_append(rows, value_input_option=None):
        real_append(rows, value_input_option)
        good = ar.decode(arch.grid[1][ar.DATA_COL - 1])
        bad_rows = [list(r) for r in good[1]]
        bad_rows[0][9] = "99.5"                              # one line changed in the copy
        arch.grid[1][ar.DATA_COL - 1] = ar.encode(good[0], bad_rows)[0]
    arch.append_rows = corrupting_append
    try:
        ar.archive_log(main, main, arch, "2026-12-03", "t1")
        raise AssertionError("should have raised")
    except ar.ArchiveError as e:
        assert "does not match" in str(e)
    assert main.deletes == 0 and text(main.data()) == before


def test_newest_group_always_stays():
    main, arch = fresh_pair()
    before = text(main.data())
    res = ar.archive_log(main, main, arch, "2027-01-01", "t1")          # every row is "old"
    assert res["moved"] == 33 and text(main.data()) == before[33:]       # last group (3 rows) stays
    assert archived_rows(arch) == before[:33]


def test_chunks_cut_at_group_edges():
    main, arch = fresh_pair()
    before = text(main.data())
    saved = ar.CHUNK_ROWS, ar.MAX_CHUNKS
    try:
        ar.CHUNK_ROWS, ar.MAX_CHUNKS = 7, 50
        res = ar.archive_log(main, main, arch, "2026-12-03", "t1")
    finally:
        ar.CHUNK_ROWS, ar.MAX_CHUNKS = saved
    assert res["moved"] == 24 and text(main.data()) == before[24:]
    assert archived_rows(arch) == before[:24] and all(r[5] == 3 for r in arch.data())   # whole groups only


def test_chunk_edge_on_a_group_boundary_drops_nothing():
    main, arch = fresh_pair()
    before = text(main.data())
    saved = ar.CHUNK_ROWS, ar.MAX_CHUNKS
    try:
        ar.CHUNK_ROWS, ar.MAX_CHUNKS = 6, 50
        res = ar.archive_log(main, main, arch, "2026-12-03", "t1")
    finally:
        ar.CHUNK_ROWS, ar.MAX_CHUNKS = saved
    assert res["moved"] == 24 and main.deletes == 4 and text(main.data()) == before[24:]


def test_check_longer_than_a_chunk_moves_in_parts():
    rows = line_rows()
    for r in rows[:6]:                                         # Dec 1, game 0: one 6-row check
        r[0], r[1] = "2026-12-01T20:05:00+00:00", "entry"
    main, arch = fresh_pair(rows)
    before = text(main.data())
    saved = ar.CHUNK_ROWS, ar.MAX_CHUNKS
    try:
        ar.CHUNK_ROWS, ar.MAX_CHUNKS = 4, 50
        res = ar.archive_log(main, main, arch, "2026-12-03", "t1")
    finally:
        ar.CHUNK_ROWS, ar.MAX_CHUNKS = saved
    assert res["moved"] == 24 and text(main.data()) == before[24:] and archived_rows(arch) == before[:24]


def test_blank_date_stops_the_move():
    rows = line_rows()
    rows[7][4] = ""                                            # an undatable row in Dec 1
    main, arch = fresh_pair(rows)
    before = text(main.data())
    res = ar.archive_log(main, main, arch, "2026-12-03", "t1")
    assert res["moved"] == 6 and text(main.data()) == before[6:]       # only the 2 groups above it


def test_merge_logs_counts_interrupted_rows_once():
    rows = text(line_rows())
    ah = H
    arows = rows[:27]                       # archive holds Dec 1, Dec 2 and the first Dec 3 group
    mrows = rows[24:]                       # main still holds that Dec 3 group (delete never ran)
    header, merged = ar.merge_logs(ah, arows, H, mrows)
    assert header == H and merged == rows
    extra = H + ["New Col"]                 # a column added later: matched by name, blank before
    header, merged = ar.merge_logs(H, rows[:24], extra, [r + ["z"] for r in rows[24:]])
    assert header == extra and merged[0][-1] == "" and merged[-1][-1] == "z" and len(merged) == 36


def test_no_retry_client_exists():
    from gspread.http_client import BackOffHTTPClient, HTTPClient
    assert issubclass(BackOffHTTPClient, HTTPClient)


def main() -> int:
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ok   {name}")
        except Exception as e:                                # noqa: BLE001
            failed += 1
            print(f"  FAIL {name}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
