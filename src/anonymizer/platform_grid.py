"""Read-only desktop grid matching the In.Plan grid-dom layout and selection states."""
from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass
from functools import lru_cache
from tkinter import font, ttk

from . import ds_tokens as ds
from .theme import install


@dataclass(frozen=True)
class Column:
    title: str
    width: int
    stretch: bool = False
    numeric: bool = False


@dataclass(frozen=True)
class Row:
    key: str
    values: tuple[str | int | None, ...]
    status: str = ""


class PlatformGrid(ttk.Frame):
    """Only paint the visible rows. Selection belongs to the source dialog."""

    def __init__(self, parent, columns, *, toggle=None, toggle_all=None):
        super().__init__(parent, style="Card.TFrame")
        theme = install(self._root())
        self.px = px = theme["px"]
        self.columns = columns
        self.widths = [px(c.width) for c in columns]
        self.header, self.step = px(ds.GRID_HEADER_HEIGHT), px(ds.GRID_ROW_HEIGHT)
        self.check_width = px(ds.GRID_CHECK_WIDTH) if toggle else 0
        self.toggle, self.toggle_all = toggle, toggle_all
        self.checks = theme["checks"]
        self.fonts = [font.Font(root=self, font=theme["fonts"][k]) for k in ("body", "button")]
        self.fit = lru_cache(maxsize=1024)(self._fit)
        self.rows = []
        self.top = self.left = self.index = self.column = 0
        self.clipped = {}
        self.tip = self.tip_timer = None
        self.order = self.drag = self.hover = None
        self.empty = "Нет данных"
        self.header_state = "none"
        self.canvas = c = tk.Canvas(self, highlightthickness=0, takefocus=True, bd=0,
                                    width=1, height=px(160), background=ds.BG_SURFACE)
        self.vertical = ttk.Scrollbar(self, orient="vertical", command=self._vertical)
        self.horizontal = ttk.Scrollbar(self, orient="horizontal", command=self._horizontal)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        c.grid(row=0, column=0, sticky="nsew")
        self.vertical.grid(row=0, column=1, sticky="ns")
        self.horizontal.grid(row=1, column=0, sticky="ew")
        for event in ("<Configure>", "<FocusIn>", "<FocusOut>"):
            c.bind(event, self._schedule)
        c.bind("<Button-1>", self._click)
        c.bind("<B1-Motion>", self._resize)
        c.bind("<ButtonRelease-1>", self._release)
        c.bind("<Motion>", self._motion)
        c.bind("<Leave>", self._leave)
        c.bind("<MouseWheel>", lambda e: self._vertical("scroll", -3 if e.delta > 0 else 3, "units"))
        for key in ("Up", "Down", "Left", "Right", "Prior", "Next", "Home", "End", "space", "Return"):
            c.bind(f"<{key}>", self._key)
        c.bind("<<Copy>>", self._copy)
        # WinTk may report an unknown keysym for Ctrl+C on a Cyrillic layout.
        if self.tk.call("tk", "windowingsystem") == "win32":
            c.bind("<Control-KeyPress>", self._windows_copy)
        if toggle_all:
            c.bind("<Control-space>", self._check_header)
        self.pending = None
        self.bind("<Destroy>", self._destroy)

    def _destroy(self, event):
        if self.pending:
            self.after_cancel(self.pending)
        self._hide_tip()
        self.fit.cache_clear()

    def _schedule(self, event=None):
        if not self.pending:
            self.pending = self.after_idle(self._paint)

    def _fit(self, text, width, heading):
        face = self.fonts[heading]
        if face.measure(text) <= width:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if face.measure(text[:mid] + "…") <= width:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + "…"

    def set_rows(self, rows, empty="Нет данных", reset=False):
        key = self.rows[self.index].key if self.rows and not reset else None
        self._hide_tip()
        self.rows, self.empty = list(rows), empty
        if reset:
            self.index = self.top = self.left = 0
        if self.toggle:
            available = sum(r.status != "missing" for r in self.rows)
            checked = sum(r.status == "chosen" for r in self.rows)
            self.header_state = ("disabled" if not available else "all" if checked == available
                                 else "partial" if checked else "none")
        self._sort()
        self.index = next((i for i, r in enumerate(self.rows) if r.key == key),
                          min(self.index, max(0, len(self.rows)-1)))
        if key is not None and self.rows and self.rows[self.index].key == key:
            self._reveal_row()
        self.hover = None
        self._schedule()

    def _reveal_row(self):
        self.top = max(self.index-self.page+1, min(self.top, self.index))

    def _visible_focus(self):
        # Wheel/scrollbar movement must never leave Space or Copy acting
        # on a row outside the visible viewport.
        if not self.rows:
            return
        self.index = min(len(self.rows)-1, max(self.top, min(self.index, self.top+self.page-1)))
        widths = self._layout()
        right = self.left + max(1, self.canvas.winfo_width()-self.check_width)
        x = sum(widths[:self.column])
        while x + widths[self.column] <= self.left and self.column < len(widths)-1:
            x += widths[self.column]
            self.column += 1
        while x >= right and self.column:
            self.column -= 1
            x -= widths[self.column]

    def _sort(self):
        if self.order is not None:
            col, reverse = self.order
            self.rows.sort(key=lambda r: (r.values[col] is not None, r.values[col]), reverse=reverse)

    def sort(self, col):
        self.order = (col, self.order == (col, False))
        self._sort()
        self.index = self.top = 0
        self._schedule()

    @property
    def page(self):
        return max(1, (self.canvas.winfo_height()-self.header) // self.step)

    def _layout(self):
        extra = max(0, self.canvas.winfo_width()-self.check_width-sum(self.widths))
        count = sum(c.stretch for c in self.columns)
        widths = self.widths.copy()
        for i, col in enumerate(self.columns):
            if col.stretch:
                widths[i] += extra // count
                extra -= extra // count
                count -= 1
        return widths

    def _vertical(self, action, value, units=None):
        move = int(float(value)*len(self.rows)) if action == "moveto" else (
            self.top + int(value)*(self.page if units == "pages" else 1))
        self._hide_tip()
        self.top = min(max(0, len(self.rows)-self.page), max(0, move))
        self._visible_focus()
        self.hover = None
        self._schedule()
        return "break"

    def _horizontal(self, action, value, units=None):
        total = sum(self._layout())
        view = self.canvas.winfo_width()-self.check_width
        move = int(float(value)*total) if action == "moveto" else (
            self.left + int(value)*(view if units == "pages" else self.step))
        self._hide_tip()
        self.left = max(0, min(total-view, move))
        self._visible_focus()
        self._schedule()

    def _cell(self, event):
        x = self.check_width-self.left
        row = self.top + (event.y-self.header)//self.step if event.y >= self.header else -1
        if event.x < self.check_width:
            return row, -1, False
        for col, width in enumerate(self._layout()):
            x += width
            edge = row == -1 and abs(event.x-x) < self.px(5)
            if edge or event.x < x:
                return row, col, edge
        return row, None, False

    def _hide_tip(self):
        if self.tip_timer:
            self.after_cancel(self.tip_timer)
            self.tip_timer = None
        if self.tip:
            self.tip.destroy()
            self.tip = None

    def _show_tip(self, text, x, y):
        self.tip_timer = None
        self.tip = tip = tk.Toplevel(self)
        tip.withdraw()
        tip.overrideredirect(True)
        ttk.Label(tip, text=text, style="Dialog.TLabel", font=self.fonts[0],
                  wraplength=self.px(480)).pack()
        tip.update_idletasks()
        x = max(0, min(x, tip.winfo_screenwidth()-tip.winfo_reqwidth()))
        if y + tip.winfo_reqheight() > tip.winfo_screenheight():
            y -= tip.winfo_reqheight() + self.px(32)
        tip.geometry(f"+{x}+{max(0,y)}")
        tip.deiconify()

    def _motion(self, event):
        row, col, edge = self._cell(event)
        self._hide_tip()
        text = self.clipped.get((row, col))
        if text and not edge:
            self.tip_timer = self.after(500, self._show_tip, text, event.x_root, event.y_root+self.px(18))
        self.canvas.configure(cursor="sb_h_double_arrow" if edge else "hand2" if row == -1 else "arrow")
        if self.hover != row:
            self.hover = row
            self._schedule()

    def _leave(self, event):
        self._hide_tip()
        self.hover = None
        self._schedule()

    def _check_header(self, event=None):
        if self.header_state != "disabled":
            self.toggle_all()
        return "break"

    def _click(self, event):
        self._hide_tip()
        self.canvas.focus_set()
        row, col, edge = self._cell(event)
        if col is None:
            return
        if edge:
            self.drag = col, event.x, self._layout()
        elif row == -1:
            if col == -1:
                self._check_header()
            else:
                self.sort(col)
        elif row < len(self.rows):
            self.index, self.column = row, max(0, col)
            self._reveal_row()
            if self.toggle and self.rows[row].status != "missing":
                self.toggle(self.rows[row].key)
            self._schedule()

    def _resize(self, event):
        if self.drag:
            col, x, widths = self.drag
            self.widths = widths.copy()
            self.widths[col] = max(self.px(76), widths[col]+event.x-x)
            # When shrinking, give the freed space to a neighbour so a
            # stretching column does not snap back under the pointer.
            if self.widths[col] < widths[col] and sum(widths)+self.check_width <= self.canvas.winfo_width():
                neighbour = col+1 if col+1 < len(widths) else col-1
                self.widths[neighbour] += widths[col] - self.widths[col]
            self._schedule()

    def _release(self, event):
        self.drag = None

    def _key(self, event):
        self._hide_tip()
        if not self.rows:
            return "break"
        key = event.keysym
        if key in ("space", "Return"):
            if self.toggle and self.rows[self.index].status != "missing":
                self.toggle(self.rows[self.index].key)
            return "break"
        step = {"Up": -1, "Down": 1, "Prior": -self.page, "Next": self.page,
                "Home": -len(self.rows), "End": len(self.rows)}.get(key, 0)
        self.index = max(0, min(len(self.rows)-1, self.index+step))
        self._reveal_row()
        self.column = min(len(self.columns)-1, max(0, self.column + (key == "Right") - (key == "Left")))
        widths = self._layout()
        x = sum(widths[:self.column])
        self.left = min(x, max(self.left, x+widths[self.column]-self.canvas.winfo_width()+self.check_width))
        self._schedule()
        return "break"

    def _windows_copy(self, event):
        if event.keycode in (0x43, 0x2D):  # VK_C, VK_INSERT
            return self._copy(event)

    def _copy(self, event):
        if self.rows:
            self._visible_focus()
            value = self.rows[self.index].values[self.column]
            self.clipboard_clear()
            self.clipboard_append(str(value) if value is not None else "—")
        return "break"

    def _check(self, y, state):
        c, px = self.canvas, self.px
        if state == "disabled":
            return
        x = self.check_width // 2
        c.create_image(x, y, image=self.checks[state == "all"])
        if state == "partial":
            c.create_line(x-px(5), y, x+px(5), y, fill=ds.BRAND, width=px(2))

    def _paint(self):
        self.pending = None
        c, px = self.canvas, self.px
        width, height = c.winfo_width(), c.winfo_height()
        if min(width, height) <= 1:
            return
        widths = self._layout()
        total, view = sum(widths), max(1, width-self.check_width)
        self.left = min(self.left, max(0, total-view))
        if total > view:
            self.horizontal.grid()
            self.horizontal.set(self.left/total, (self.left+view)/total)
        else:
            self.horizontal.grid_remove()
        n = len(self.rows)
        self.top = min(self.top, max(0, n-self.page))
        self._visible_focus()
        self.vertical.set(self.top/max(1,n), min(1, (self.top+self.page)/max(1,n)))
        c.delete("all")
        self.clipped.clear()
        focused = str(c.tk.call("focus")) == str(c)
        if not n:
            c.create_text(width//2, (height+self.header)//2, text=self.empty,
                          font=self.fonts[0], fill=ds.TEXT_SECONDARY)
        end = min(n, self.top+self.page+1)
        for i in range(self.top-1, end):
            heading = i == self.top-1
            row = None if heading else self.rows[i]
            y = 0 if heading else self.header + (i-self.top)*self.step
            h = self.header if heading else self.step
            if y >= height:
                break
            bg = (ds.GRID_HEADER if heading else ds.BG_DISABLED if row.status == "missing" else
                  ds.BRAND_50 if row.status == "chosen" else ds.GRID_HOVER if i == self.hover else ds.BG_SURFACE)
            c.create_rectangle(0, y, width, y+h, fill=bg, outline="")
            x = self.check_width-self.left
            for j, (col, size) in enumerate(zip(self.columns, widths)):
                right = x+size
                if right > self.check_width and x < width:
                    value = col.title if heading else row.values[j]
                    label = "—" if value is None else str(value)
                    if isinstance(value, int):
                        label = f"{value:,}".replace(",", " ")
                    color = ds.TEXT_PRIMARY
                    if not heading and j == len(widths)-1:
                        color = {"related": ds.SUCCESS, "missing": ds.WARNING_TEXT,
                                 "chosen": ds.BRAND_ACTIVE}.get(row.status, color)
                    sorted_col = heading and self.order and self.order[0] == j
                    reserve = px(20) if sorted_col else 0
                    tx = right-px(12)-reserve if col.numeric else x+px(12)
                    display = self.fit(label, size-px(24)-reserve, heading)
                    if display != label:
                        self.clipped[(-1 if heading else i, j)] = label
                    c.create_text(tx, y+h//2, anchor="e" if col.numeric else "w", text=display,
                                  font=self.fonts[heading], fill=color)
                    if sorted_col:
                        c.create_text(right-px(12), y+h//2, text="↓" if self.order[1] else "↑",
                                      font=self.fonts[1], fill=ds.BRAND)
                    c.create_line(right-1, y, right-1, y+h, fill=ds.GRID_LINE)
                    if not heading and i == self.index and j == self.column and focused:
                        c.create_rectangle(x+1, y+1, right-2, y+h-2, width=px(2), outline=ds.BRAND)
                x = right
            if self.check_width:
                c.create_rectangle(0, y, self.check_width, y+h, fill=bg, outline="")
                c.create_line(self.check_width-1, y, self.check_width-1, y+h, fill=ds.GRID_LINE)
                self._check(y+h//2, self.header_state if heading else
                            "disabled" if row.status == "missing" else "all" if row.status == "chosen" else "none")
            if not heading and row.status == "chosen":
                c.create_rectangle(0, y, px(ds.GRID_ACCENT_WIDTH), y+h, fill=ds.BRAND, outline="")
            c.create_line(0, y+h-1, width, y+h-1, fill=ds.GRID_LINE, width=px(2) if heading else 1)
        c.create_rectangle(0, 0, width-1, height-1, outline=ds.GRID_LINE)
