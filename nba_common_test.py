"""
Offline tests for nba_common.safe_rewrite — the one function every rewritten
tab (Bet History, Board, Performance, Pipeline Health, Totals) goes through.

    python nba_common_test.py

No network: a fake worksheet records what a real one would hold.
"""
import gspread

import nba_common as c


class FakeGrid:
    """Just enough of a gspread Worksheet for safe_rewrite. Writing "" blanks
    a cell, as it does in Google Sheets."""

    def __init__(self, rows, cols, fill=None, fail_update=False):
        self.row_count, self.col_count = rows, cols
        self.cells = {}
        self.calls = []
        self.fail_update = fail_update
        if fill is not None:
            for r in range(1, rows + 1):
                for col in range(1, cols + 1):
                    self.cells[(r, col)] = f"{fill}{r}.{col}"

    def resize(self, rows=None, cols=None):
        self.calls.append("resize")
        self.row_count = rows or self.row_count
        self.col_count = cols or self.col_count

    def update(self, grid, a1, value_input_option=None):
        self.calls.append("update")
        if self.fail_update:
            raise RuntimeError("simulated API failure")
        r0, c0 = gspread.utils.a1_to_rowcol(a1)
        for i, row in enumerate(grid):
            for j, v in enumerate(row):
                r, col = r0 + i, c0 + j
                assert r <= self.row_count and col <= self.col_count, f"write outside grid {r},{col}"
                if v == "":
                    self.cells.pop((r, col), None)
                else:
                    self.cells[(r, col)] = v

    def batch_clear(self, ranges):
        self.calls.append("batch_clear")
        for rng in ranges:
            a, b = rng.split(":")
            (r1, c1), (r2, c2) = gspread.utils.a1_to_rowcol(a), gspread.utils.a1_to_rowcol(b)
            for k in [k for k in self.cells if r1 <= k[0] <= r2 and c1 <= k[1] <= c2]:
                del self.cells[k]


def grid_of(rows, cols, tag):
    return [[f"{tag}{r}.{col}" for col in range(1, cols + 1)] for r in range(1, rows + 1)]


def test_narrower_layout_blanks_old_columns():
    # The Performance bug: a 16-column tab rewritten with a 14-column layout.
    ws = FakeGrid(20, 16, fill="old")
    c.safe_rewrite(ws, grid_of(5, 14, "new"))
    assert all(v.startswith("new") for v in ws.cells.values()), "an old cell survived"
    assert set(ws.cells) == {(r, col) for r in range(1, 6) for col in range(1, 15)}
    assert ws.calls == ["update", "batch_clear"], ws.calls      # no extra API call


def test_shorter_grid_blanks_old_rows():
    ws = FakeGrid(10, 5, fill="old")
    c.safe_rewrite(ws, grid_of(4, 5, "new"))
    assert set(ws.cells) == {(r, col) for r in range(1, 5) for col in range(1, 6)}
    assert all(v.startswith("new") for v in ws.cells.values())


def test_wider_grid_grows_the_tab():
    ws = FakeGrid(3, 4, fill="old")
    c.safe_rewrite(ws, grid_of(3, 6, "new"))
    assert ws.col_count == 6 and ws.calls[0] == "resize"
    assert set(ws.cells) == {(r, col) for r in range(1, 4) for col in range(1, 7)}


def test_ragged_rows_are_padded():
    ws = FakeGrid(4, 6, fill="old")
    c.safe_rewrite(ws, [["a", "b", "c"], ["d"]])
    assert ws.cells == {(1, 1): "a", (1, 2): "b", (1, 3): "c", (2, 1): "d"}


def test_failed_write_leaves_the_old_data():
    # Never clear-then-write: if the overwrite fails, nothing was blanked.
    ws = FakeGrid(6, 16, fill="old", fail_update=True)
    before = dict(ws.cells)
    try:
        c.safe_rewrite(ws, grid_of(3, 14, "new"))
    except RuntimeError:
        pass
    else:
        raise AssertionError("the failure should propagate")
    assert ws.cells == before and "batch_clear" not in ws.calls


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"{len(tests)} passed")
