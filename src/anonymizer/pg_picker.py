"""Modal PostgreSQL source selector. Network calls never run in Tk."""
import queue
import threading
import tkinter as tk
from tkinter import ttk

from . import pg_reader as pg, ds_tokens as ds
from .platform_grid import PlatformGrid, Column, Row
from .dialogs import actions, dialog
from .connectivity import load_profile
from .errors import AnonymizerError
from .metadata import Model


class SourceDialog:
    def __init__(self, app):
        self.app = app
        px = app.px
        w = self.window = dialog(app.root, "PostgreSQL · Источник данных",
                                 "PostgreSQL   /   Версия и таблицы", 1010, 850)
        w.minsize(min(px(740), w.winfo_screenwidth()-32), min(px(620), w.winfo_screenheight()-92))
        w.protocol("WM_DELETE_WINDOW", self.close)
        w.bind("<Escape>", lambda e: self.close())
        self.stop = threading.Event()
        self.timer = None
        self.busy = False
        self.tables, self.selected, self.missing, self.related = {}, set(), set(), set()
        self.model = Model()
        self.previous = app.pg_source
        try:
            self.profile = load_profile(app.connectivity_options())
        except (AnonymizerError, ValueError):
            self.profile = None
        self.values = {}
        self.inputs = []
        self.version = tk.StringVar(w)
        self.search = tk.StringVar(w)
        self.mode = tk.StringVar(w, "Все")
        self.status = tk.StringVar(w, "Подключитесь к базе Data для выбора версии.")
        self.summary = tk.StringVar(w)
        if w.winfo_screenheight() - 92 < px(620) or w.winfo_screenwidth() - 32 < px(740):
            # Preserve the table and action buttons on small high-DPI screens.
            viewport = tk.Canvas(w, background=ds.BG_CANVAS, highlightthickness=0)
            for axis, side, fill in (("x", "bottom", "x"), ("y", "right", "y")):
                scroll = ttk.Scrollbar(w, orient="horizontal" if axis == "x" else "vertical",
                                       command=getattr(viewport, axis + "view"))
                viewport.configure(**{axis + "scrollcommand": scroll.set})
                scroll.pack(side=side, fill=fill)
            viewport.pack(fill="both", expand=True)
            pane = ttk.Frame(viewport, padding=px(12), style="Card.TFrame")
            item = viewport.create_window(0, 0, anchor="nw", window=pane)

            def resize(event):
                width, height = max(event.width, px(720)), max(event.height, px(560))
                viewport.itemconfigure(item, width=width, height=height)
                viewport.configure(scrollregion=(0, 0, width, height))

            viewport.bind("<Configure>", resize)
        else:
            pane = ttk.Frame(w, padding=px(12), style="Card.TFrame")
            pane.pack(fill="both", expand=True, padx=px(12), pady=px(12))
        for col in (1, 3):
            pane.columnconfigure(col, weight=1, uniform="source_fields")
        for index, (key, title, default) in enumerate((
                ("host", "Хост", ""), ("port", "Порт", "5432"), ("dbname", "База", "Data"),
                ("user", "Пользователь", ""), ("password", "Пароль", ""))):
            row, col = index // 2, (index % 2)*2
            ttk.Label(pane, style="Card.TLabel", text=title).grid(row=row, column=col, sticky="w", padx=px(4))
            var = self.values[key] = tk.StringVar(w, str(getattr(self.previous, key, default)))
            entry = ttk.Entry(pane, textvariable=var, show="*" if key == "password" else "", font=app.font_field)
            entry.grid(row=row, column=col+1, sticky="ew", padx=px(4), pady=px(4))
            self.inputs.append(entry)
            var.trace_add("write", self.invalidate)
        connect = ttk.Button(pane, text="Подключиться", style="Primary.TButton", command=self.connect)
        connect.grid(row=2, column=3, sticky="w", padx=px(4))
        self.inputs.append(connect)
        ttk.Label(pane, style="Card.TLabel", text="Версия").grid(row=3, column=0, sticky="w", padx=px(4))
        self.combo = ttk.Combobox(pane, textvariable=self.version, state="disabled", font=app.font_field)
        self.combo.grid(row=3, column=1, sticky="ew", padx=px(4), pady=px(4))
        self.combo.bind("<<ComboboxSelected>>", self.load)
        ttk.Label(pane, style="Card.TLabel", text="Только физические таблицы версии").grid(row=3, column=3, sticky="w", padx=px(4))
        ttk.Label(pane, style="Hint.TLabel", textvariable=self.status, wraplength=px(640)).grid(
            row=4, column=0, columnspan=4, sticky="w", padx=px(4), pady=px(4))
        ttk.Label(pane, style="Card.TLabel", text="Поиск").grid(row=5, column=0, sticky="w", padx=px(4))
        ttk.Entry(pane, textvariable=self.search, font=app.font_field).grid(row=5, column=1, sticky="ew", padx=px(4))
        ttk.Label(pane, style="Card.TLabel", text="Фильтр").grid(row=5, column=2, sticky="w", padx=px(4))
        ttk.Combobox(pane, textvariable=self.mode, values=("Все", "Выбранные", "Отсутствующие"),
                     state="readonly", font=app.font_field).grid(row=5, column=3, sticky="ew", padx=px(4))
        for var in (self.search, self.mode):
            var.trace_add("write", self.render)
        self.grid = PlatformGrid(pane, (
            Column("Таблица", 190, stretch=True), Column("Описание", 260, stretch=True),
            Column("Строк ≈", 120, numeric=True), Column("Состояние", 165)),
            toggle=self.toggle, toggle_all=self.toggle_filtered)
        self.grid.grid(row=7, column=0, columnspan=4, sticky="nsew", padx=px(4))
        pane.rowconfigure(7, weight=1)
        line = ttk.Frame(pane, style="Card.TFrame")
        line.grid(row=6, column=0, columnspan=4, sticky="ew", pady=px(8))
        for text, action in (("Выбрать все", self.all), ("Снять выбор", self.clear),
                             ("Добавить связанные таблицы", self.include)):
            ttk.Button(line, text=text, style="Small.TButton", command=action).pack(side="left", padx=px(4))
        ttk.Label(pane, textvariable=self.summary, style="neutral.TLabel").grid(
            row=8, column=0, columnspan=4, sticky="ew", padx=px(4), pady=px(8))
        ttk.Button(pane, text="Отмена", command=self.close).grid(row=9, column=0, columnspan=2, sticky="w", padx=px(4))
        self.apply = ttk.Button(pane, text="Использовать выбранные", command=self.accept, style="Primary.TButton")
        self.apply.grid(row=9, column=2, columnspan=2, sticky="e", padx=px(4))
        self.render()
        w.grab_set()
        if self.previous:
            self.connect()

    def invalidate(self, *_):
        self.previous = None
        self.version.set("")
        self.combo.configure(values=(), state="disabled")
        self.tables.clear()
        self.clear()
        self.status.set("Подключитесь заново после изменения параметров.")

    def config(self):
        values = {k: v.get() if k == "password" else v.get().strip() for k, v in self.values.items()}
        if not values["port"].isascii() or not values["port"].isdigit() or len(values["port"]) > 5:
            raise AnonymizerError("Проверьте порт PostgreSQL.")
        values["port"] = int(values["port"])
        source = pg.PgSource(**values, schema=self.version.get(), tables=tuple(sorted(self.selected)))
        pg.validate(source, selection=False)
        return source

    def request(self, fn, done):
        if self.busy:
            return
        try:
            source = self.config()
        except AnonymizerError as error:
            self.status.set(str(error))
            return
        results = queue.Queue()
        self.busy = True
        self.status.set("Чтение каталога PostgreSQL…")
        self.combo.configure(state="disabled")
        for ctrl in self.inputs:
            ctrl.configure(state="disabled")

        def worker():
            try:
                results.put((fn(source, self.stop), None))
            except AnonymizerError as error:
                results.put((None, str(error)))
            except Exception:
                results.put((None, "Не удалось получить каталог PostgreSQL."))

        def poll():
            try:
                value, error = results.get_nowait()
            except queue.Empty:
                self.timer = self.window.after(80, poll)
                return
            self.timer = None
            self.busy = False
            for ctrl in self.inputs:
                ctrl.configure(state="normal")
            if self.combo["values"]:
                self.combo.configure(state="readonly")
            if error:
                self.status.set(error)
            else:
                done(value)

        threading.Thread(target=worker, daemon=True).start()
        poll()

    def connect(self):
        previous = self.previous
        self.invalidate()
        self.previous = previous

        def ready(versions):
            self.combo.configure(values=versions, state="readonly" if versions else "disabled")
            self.status.set("Выберите версию." if versions else "Нет доступных схем public_<ID>.")
            if previous and previous.schema in versions:
                self.version.set(previous.schema)
                self.load()

        self.request(pg.versions, ready)

    def load(self, *_):
        self.tables.clear()
        self.clear()

        def ready(tables):
            self.tables = tables
            if self.previous and self.previous.schema == self.version.get():
                self.selected.update(set(self.previous.tables) & tables.keys())
            self.previous = None
            self.status.set(f"Доступно таблиц: {len(tables)}. Оценка строк по статистике PostgreSQL.")
            self.refresh()

        self.request(pg.catalog, ready)

    def clear(self):
        self.selected.clear()
        self.refresh()

    def all(self):
        self.selected.update(self.tables)
        self.refresh()

    def toggle_filtered(self):
        names = {row.key for row in self.grid.rows if row.status != "missing"}
        if names <= self.selected:
            self.selected.difference_update(names)
        else:
            self.selected.update(names)
        self.refresh()

    def toggle(self, key):
        if key in self.tables:
            self.selected.symmetric_difference_update({key})
            self.refresh()
        return "break"

    def refresh(self):
        self.related, self.missing = pg.dependencies(self.tables, self.selected, self.model, self.profile)
        self.render()

    def include(self):
        try:
            self.profile = load_profile(self.app.connectivity_options())
        except (AnonymizerError, ValueError):
            self.status.set("Проверьте выбранный профиль связности.")
            return
        self.refresh()
        if not self.related:
            self.status.set("Нет доступных таблиц для добавления. Проверьте фильтр «Отсутствующие».")
            return
        preview = dialog(self.window, "Связанные таблицы", f"Добавить связанные таблицы · {len(self.related)}",
                         640, 480)
        preview.grab_set()
        footer = actions(preview)
        grid = PlatformGrid(preview, (Column("Таблица", 175, stretch=True),
                                      Column("Описание", 210, stretch=True), Column("Состояние", 155)))
        grid.pack(fill="both", expand=True, padx=self.app.px(16), pady=self.app.px(12))
        rows = [Row(name, (name, self.tables[name].title, "Добавится"), "related")
                for name in sorted(self.related)]
        rows.extend(Row(name, (name, "—", "Недоступна"), "missing") for name in sorted(self.missing))
        grid.set_rows(rows)

        def finish(add=False):
            if add:
                self.selected.update(self.related)
                self.refresh()
            preview.destroy()
            self.window.grab_set()

        preview.protocol("WM_DELETE_WINDOW", finish)
        preview.bind("<Escape>", lambda event: finish())
        ttk.Button(footer, text="Отмена", command=finish).pack(side="left")
        ttk.Button(footer, text="Добавить", style="Primary.TButton", command=lambda: finish(True)).pack(side="right")

    def render(self, *_):
        query, mode = self.search.get().strip().casefold(), self.mode.get()
        rows = []
        for name in sorted(self.tables.keys() | self.missing):
            info = self.tables.get(name)
            title = info.title if info else ""
            if (query not in (name + " " + title).casefold() or
                    (mode == "Выбранные" and name not in self.selected) or
                    (mode == "Отсутствующие" and info)):
                continue
            chosen = name in self.selected
            state = ("Отсутствует" if not info else "Выбрана" if chosen else
                     "Связана" if name in self.related else "Доступна")
            count = info.estimate if info and info.estimate >= 0 else None
            tag = ("missing" if not info else "chosen" if chosen else "related" if name in self.related else "")
            rows.append(Row(name, (name, title, count, state), tag))
        empty = "Нет совпадений" if self.tables else "Выберите версию для просмотра таблиц"
        self.grid.set_rows(rows, empty, reset=bool(_))
        estimates = [self.tables[t].estimate for t in self.selected]
        unknown = " + неизвестные" if -1 in estimates else ""
        self.summary.set(f"Выбрано: {len(estimates)} · строк ≈ {sum(max(0,n) for n in estimates):,}{unknown}"
                         f" · можно добавить: {len(self.related)} · отсутствует: {len(self.missing)}")
        self.apply.configure(state="normal" if estimates else "disabled")

    def accept(self):
        if self.selected and not self.busy:
            self.app.status.set("Источник PostgreSQL выбран. Укажите папку результата и проект.")
            self.app.pg_source = self.config()
            self.app.pg_summary.set(f"{self.version.get()} · таблиц: {len(self.selected)} · отсутствует: {len(self.missing)}")
            self.close()

    def close(self):
        self.stop.set()
        self.previous = None
        if self.timer:
            self.window.after_cancel(self.timer)
        self.window.destroy()


def confirm_target(app, pg, tables):
    window = dialog(app.root, "Подтверждение замены данных", "PostgreSQL   /   Замена данных", 680, 500)
    window.grab_set()
    confirmed = False

    def accept():
        nonlocal confirmed
        confirmed = True
        window.destroy()

    px = app.px
    ttk.Label(window, text=f"Получатель   {pg.host}:{pg.port} / {pg.dbname} / {pg.schema}",
              wraplength=px(490)).pack(anchor="w", padx=px(16), pady=px(12))
    ttk.Label(window, text=f"Будут очищены только перечисленные таблицы ({len(tables)}).",
              style="warning.TLabel", wraplength=px(480)).pack(fill="x", padx=px(16))
    footer = actions(window)
    grid = PlatformGrid(window, (Column("Схема", 160, stretch=True), Column("Таблица", 295, stretch=True)))
    grid.pack(fill="both", expand=True, padx=px(16), pady=px(12))
    grid.set_rows(Row(name, (pg.schema, name)) for name in tables)
    cancel = ttk.Button(footer, text="Отмена", command=window.destroy)
    cancel.pack(side="left")
    cancel.focus_set()
    ttk.Button(footer, text="Очистить и загрузить", style="Primary.TButton", command=accept).pack(side="right")
    app.root.wait_window(window)
    return confirmed
