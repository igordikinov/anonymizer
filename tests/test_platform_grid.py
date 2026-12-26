"""Native grid interactions on synthetic metadata only."""
import tkinter as tk

import pytest

from anonymizer.gui import Application
from anonymizer.pg_picker import SourceDialog
from anonymizer.pg_reader import Table
from anonymizer.platform_grid import Column, PlatformGrid, Row


@pytest.fixture
def picker(tk_root):
    for w in tk_root.winfo_children():
        w.destroy()
    app = Application(tk_root)
    dlg = SourceDialog(app)
    dlg.tables = {f"table_{i:04d}": Table(i, i, "Группа " + str(i % 2), frozenset(), frozenset())
                  for i in range(1000)}
    dlg.tables["child"] = Table(2000, -1, "Позиции", frozenset(["absent"]), frozenset())
    dlg.refresh()
    tk_root.update()
    yield dlg
    dlg.close()


def click(grid, x, y):
    grid.canvas.event_generate("<Button-1>", x=x, y=y)
    grid.canvas.event_generate("<ButtonRelease-1>", x=x, y=y)
    grid.update()


def test_header_all_including_offscreen_and_filter_isolation(picker):
    grid = picker.grid
    assert len(grid.canvas.find_all()) < (grid.page + 3) * 20
    click(grid, grid.check_width//2, grid.header+grid.step//2)
    assert picker.selected == {"child"} and picker.missing == {"absent"}
    assert grid.header_state == "partial"
    picker.search.set("Группа 1")
    grid.update()
    assert len(grid.rows) == 500 and grid.header_state == "none"
    click(grid, grid.check_width//2, grid.header//2)
    assert len(picker.selected) == 501 and "table_0999" in picker.selected
    assert grid.header_state == "all"
    grid.canvas.focus_force()
    grid.update()
    grid.canvas.event_generate("<Control-space>")
    grid.update()
    assert picker.selected == {"child"}
    picker.search.set("")
    click(grid, grid.check_width//2, grid.header//2)
    assert picker.selected == set(picker.tables)
    picker.mode.set("Отсутствующие")
    grid.update()
    assert grid.header_state == "disabled"
    click(grid, grid.check_width//2, grid.header+grid.step//2)
    assert picker.selected == set(picker.tables)


def test_sort_resize_navigation_and_space(picker):
    grid = picker.grid
    x = grid.check_width + sum(grid._layout()[:2])
    click(grid, x+grid.px(15), grid.header//2)
    assert grid.rows[1].values[2] == 0
    click(grid, x+grid.px(15), grid.header//2)
    assert grid.rows[0].values[2] == 999
    before = grid._layout()[0]
    edge = grid.check_width + before
    for event, pos in [("<Button-1>", edge), ("<B1-Motion>", edge+40), ("<ButtonRelease-1>", edge+40)]:
        grid.canvas.event_generate(event, x=pos, y=5)
    grid.update()
    assert grid._layout()[0] == before+40
    assert not picker.selected
    grid.canvas.focus_force()
    grid.update()
    grid.canvas.event_generate("<End>")
    grid.canvas.event_generate("<space>")
    grid.update()
    assert grid.top > 0 and picker.selected == {"child"}
    assert grid.rows[grid.index].key == "child"


def test_read_only_sort_keeps_target_and_long_names(tk_root):
    win = tk.Toplevel(tk_root)
    win.geometry("480x290")
    try:
        table = PlatformGrid(win, (Column("Схема", 160), Column("Таблица", 200, stretch=True)))
        table.pack(fill="both", expand=True)
        names = ("z" * 63, "item")
        table.set_rows(Row(n, ("public_1", n)) for n in names)
        win.update()
        assert table.clipped[0, 1] == names[0]
        click(table, table.px(190), 10)
        assert [r.key for r in table.rows] == sorted(names)
        click(table, 20, table.header + 5)
        assert len(table.rows) == 2 and not table.check_width
    finally:
        win.destroy()


def test_scroll_focus_does_not_toggle_hidden_row(picker):
    grid = picker.grid
    grid.canvas.focus_force()
    grid.update()
    grid._vertical("moveto", 0.6)
    grid.update()
    assert grid.top <= grid.index < grid.top + grid.page
    key = grid.rows[grid.index].key
    grid.canvas.event_generate("<space>")
    grid.update()
    assert picker.selected == {key}
    grid.sort(3)
    grid.update()
    grid._vertical("moveto", 1)
    grid.update()
    grid.canvas.event_generate("<space>")
    grid.update()
    assert grid.top <= grid.index < grid.top + grid.page


def test_copy_visible_cell_after_scrolling(picker, monkeypatch):
    grid = picker.grid
    grid.widths = [grid.px(620)] * 4
    grid._horizontal("moveto", 1)
    grid._vertical("moveto", 0.6)
    grid.canvas.focus_force()
    grid.update()
    assert grid.column > 0 and grid.index == 600
    copied = []
    monkeypatch.setattr(grid, "clipboard_clear", copied.clear)
    monkeypatch.setattr(grid, "clipboard_append", copied.append)
    if grid.tk.call("tk", "windowingsystem") == "win32":
        grid.canvas.event_generate("<KeyPress>", keycode=67, state=4)
    else:
        grid.canvas.event_generate("<<Copy>>")
    grid.update()
    assert copied == [str(grid.rows[grid.index].values[grid.column])]
