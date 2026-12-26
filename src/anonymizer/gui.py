from __future__ import annotations

import os
import json
import sys
import queue
import threading
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

from . import dialogs as messagebox
from uuid import uuid4

from . import __version__
from . import ds_tokens as ds
from . import theme
from .fonts import prepare_gui, selected_font_evidence
from .errors import AnonymizerError, Cancelled, PgCommitUncertain
from .help_text import show_help
from .mapping import INDUSTRIES
from .pipeline import Options, PgOptions, run
from .runlog import RunLog


PROGRESS_RANGES = {
    "import": (0, 25), "prevalidate": (25, 0), "connectivity": (25, 5), "transform": (30, 35),
    "verify_exports": (65, 30), "validate": (95, 2), "mapping": (97, 1),
    "pg": (98, 1), "done": (100, 0),
}


def _invoke_focused_ttk_button(event):
    """Complete WinTk's button keyboard bindings without a default action on entries."""
    widget = event.widget
    if isinstance(widget, ttk.Button) and widget.focus_get() is widget:
        if not widget.instate(["disabled"]):
            widget.invoke()
        return "break"


class Application:
    def __init__(self, root):
        self.root, self.events, self.cancel = root, queue.Queue(maxsize=20), threading.Event()
        self.running, self.pending_close = False, False
        root.title("SNP Anonymizer")
        root.configure(bg=ds.BG_CANVAS)
        self.theme = theme.install(root)
        # WinTk binds Space but leaves Return unbound for ttk buttons. Install
        # only missing class bindings; native bindings on other Tk platforms
        # remain intact, and Return in an Entry cannot start processing.
        if not root.bind_class("TButton", "<Return>"):
            root.bind_class("TButton", "<Return>", _invoke_focused_ttk_button)
        self.px = self.theme["px"]
        self.path_button_width = self.px(112)
        self.label_width = self.px(160)
        # Sizes are logical DS pixels; reserve room for native window chrome
        # and the taskbar when the scaled default exceeds the desktop.
        available_width = max(1, root.winfo_screenwidth() - self.px(48))
        available_height = max(1, root.winfo_screenheight() - self.px(80))
        width = min(self.px(1030), available_width)
        height = min(self.px(820), available_height)
        root.geometry(f"{width}x{height}")
        root.minsize(min(self.px(870), available_width), min(self.px(640), available_height))
        for name, font in self.theme["fonts"].items():
            setattr(self, "font_" + name, font)
        self._wrapped = []
        try:
            icon = tk.PhotoImage(file=Path(__file__).parent / "resources" / "ds" / "app-icon.png")
            self._logo = icon  # держим ссылку: Tk-изображения удаляются сборщиком
            root.iconphoto(True, icon)
        except tk.TclError:
            self._logo = None
        # Тёмно-синяя полоса сверху: надпись перенесена сюда, шрифт вдвое мельче титула.
        # Справка — заметная белая кнопка справа на тёмно-синем; доступна и во время обработки.
        bar = tk.Frame(root, height=self.px(44), bg=ds.RAIL)
        bar.pack(side="top", fill="x")
        bar.pack_propagate(False)
        self.caption = tk.Label(bar, text="SNP Anonymizer", bg=ds.RAIL, fg=ds.TEXT_ON_BRAND,
                                font=self.font_caption)
        self.caption.pack(side="left", padx=self.px(ds.SPACE_XL))
        self.help_button = tk.Button(bar, text="?  Справка   F1", bg=ds.RAIL, fg=ds.TEXT_ON_BRAND,
                                     activebackground=ds.HOVER_ON_DARK, activeforeground=ds.TEXT_ON_BRAND,
                                     highlightbackground=ds.RAIL, highlightcolor=ds.TEXT_ON_BRAND,
                                     highlightthickness=self.px(2), takefocus=True,
                                     relief="flat", bd=0, font=self.font_button, padx=self.px(ds.SPACE_M),
                                     pady=0, cursor="hand2",
                                     command=lambda: show_help(root, __version__))
        self.help_button.place(relx=1, rely=.5, anchor="e", x=-self.px(ds.SPACE_L),
                               height=self.px(ds.BUTTON_SM_HEIGHT))
        # Тёмный рельс канонического scp-shell (sidebar--closed: 69px) с белой иконкой In.
        rail = tk.Frame(root, width=self.px(69), bg=ds.RAIL)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)
        try:
            in_logo = tk.PhotoImage(file=Path(__file__).parent / "resources" / "ds" / "header-logo-in.png")
            self._rail_logo = in_logo
            self.rail_logo = tk.Label(rail, image=in_logo, bg=ds.RAIL)
            self.rail_logo.pack(anchor="nw", padx=self.px(ds.SPACE_L), pady=self.px(ds.SPACE_L))
        except tk.TclError:
            self.rail_logo = None
        self.rail = rail
        outer = ttk.Frame(root, padding=self.px(ds.SPACE_XL))
        outer.pack(side="left", fill="both", expand=True)
        root.bind("<F1>", lambda event: show_help(root, __version__))
        self.wrap_label(outer, text="Обезличенный набор клиентских данных для демо и анализа", style="Sub.TLabel").pack(fill="x", pady=(0, self.px(ds.SPACE_L)))
        self.source = tk.StringVar()
        self.output = tk.StringVar()
        self.project = tk.StringVar()
        self.industry = tk.StringVar(value=INDUSTRIES["food"]["title"])
        self.encoding = tk.StringVar(value="UTF-8")
        self.delimiter = tk.StringVar(value="Авто")
        self.schemas = tk.StringVar()
        self.pg_enabled = tk.BooleanVar(value=False)
        self.pg_host, self.pg_port = tk.StringVar(), tk.StringVar(value="5432")
        self.pg_db, self.pg_user = tk.StringVar(), tk.StringVar()
        self.pg_password, self.pg_schema = tk.StringVar(), tk.StringVar(value="public")
        self.mapping_xlsx = tk.StringVar()
        self.skip_error_tables = tk.BooleanVar(value=False)
        self.bypass_model = tk.BooleanVar(value=False)
        self.connectivity_choice = tk.StringVar(value="Без профиля")
        self.connectivity_file = tk.StringVar()
        self.require_integrity = tk.BooleanVar(value=False)
        self._profile_previous_choice = "Без профиля"
        self.runlog = RunLog()
        self.status = tk.StringVar(value="Выберите файл, папку или подключение к PostgreSQL")
        self.result = tk.StringVar(value="Результат включает выбранные форматы и отчёт report.json.")
        self.controls = []
        self.cards = []

        # Нижняя зона резервируется первой: кнопки запуска видны при любой высоте окна.
        self.wrap_label(outer, textvariable=self.result, style="Sub.TLabel").pack(side="bottom", fill="x", pady=self.px(ds.SPACE_XS))
        self.wrap_label(outer, textvariable=self.status).pack(side="bottom", fill="x")
        self.bar = ttk.Progressbar(outer, maximum=100)
        self.bar.pack(side="bottom", fill="x", pady=(self.px(ds.SPACE_L), self.px(ds.SPACE_S)))
        footer = ttk.Frame(outer)
        footer.pack(side="bottom", fill="x", pady=(self.px(ds.SPACE_XS), 0))
        self.start_button = ttk.Button(footer, text="Обезличить и экспортировать", style="Primary.TButton", command=self.start)

        self.cancel_button = ttk.Button(footer, text="Отмена", style="Secondary.TButton", command=self.cancel.set, state="disabled")

        self.open_button = ttk.Button(footer, text="Открыть результат", style="Secondary.TButton", command=self.open_result, state="disabled")

        self.export_button = ttk.Button(footer, text="Выгрузить журнал (CSV)", style="Secondary.TButton", command=self.export_log, state="disabled")
        self.footer = footer
        self._footer_buttons = [self.start_button, self.cancel_button, self.export_button, self.open_button]
        footer.bind("<Configure>", self.layout_footer)
        self.layout_footer()

        # Карточки — в прокручиваемой зоне: при нехватке высоты окна контент
        # доступен колесом/скроллбаром, а кнопки остаются на месте.
        self.canvas = canvas = tk.Canvas(outer, highlightthickness=0, background=ds.BG_CANVAS)
        vscroll = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vscroll.set)
        vscroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        cards_holder = ttk.Frame(canvas, style="TFrame")
        canvas_window = canvas.create_window((0, 0), window=cards_holder, anchor="nw")
        cards_holder.bind("<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(canvas_window, width=event.width))

        card = self.card(cards_holder, "1. Источник и результат")
        self._path_columns(card)
        self.pg_source = None
        self.source_mode = tk.StringVar(value="Файлы")
        self.pg_summary = tk.StringVar(value="Выберите версию и таблицы")
        source_box = ttk.Frame(card, style="Card.TFrame")
        source_box.grid(row=1, column=0, columnspan=4, sticky="ew")
        source_box.columnconfigure(0, weight=1)
        mode = ttk.Frame(source_box, style="Card.TFrame")
        mode.grid(row=0, column=0, sticky="w")
        self.source_toggle = ttk.Checkbutton(mode, style="Toggle.TCheckbutton", cursor="hand2",
                                             onvalue="PostgreSQL", offvalue="Файлы",
                                             variable=self.source_mode, command=self.switch_source)
        self.source_toggle.grid(row=0, column=1, padx=self.px(ds.SPACE_S), pady=self.px(ds.SPACE_XS))
        self.controls.append(self.source_toggle)
        self.source_labels = {}
        for column, value in ((0, "Файлы"), (2, "PostgreSQL")):
            label = ttk.Label(mode, text=value, style="Source.TLabel", cursor="hand2")
            label.grid(row=0, column=column)
            label.bind("<Button-1>", lambda event, name=value: self.choose_source(name))
            self.source_labels[value] = label
            self.controls.append(label)
        self.source_labels["Файлы"].state(["selected"])
        self.source_toggle.bind("<Left>", lambda event: self.choose_source("Файлы"))
        self.source_toggle.bind("<Right>", lambda event: self.choose_source("PostgreSQL"))
        self.file_box = ttk.Frame(source_box, style="Card.TFrame")
        self._path_columns(self.file_box)
        self.file_box.grid(row=1, column=0, sticky="ew")
        self.path_row(self.file_box, 1, "Исходные данные", self.source, self.pick_source, "Файл…", secondary=("Папка…", self.pick_csv))
        self.database_box = ttk.Frame(source_box, style="Card.TFrame")
        self._path_columns(self.database_box)
        ttk.Label(self.database_box, text="Версия и таблицы", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        summary = ttk.Entry(self.database_box, font=self.font_field, textvariable=self.pg_summary, state="readonly")
        summary.grid(row=0, column=1, sticky="ew", padx=self.px(ds.SPACE_L), pady=self.px(ds.SPACE_XS))
        button = ttk.Button(self.database_box, text="Подключение и таблицы…", command=self.pick_pg)
        button.grid(row=0, column=2, columnspan=2, sticky="ew", pady=self.px(ds.SPACE_XS))
        self.controls.append(button)
        self.path_row(card, 2, "Папка результата", self.output, self.pick_output, "Выбрать…")
        self.path_row(card, 3, "Локальный проект", self.project, self.pick_project, "Открыть…", secondary=("Новый…", self.new_project))
        self.wrap_label(card, text="Проект содержит исходные значения и карту замен. Храните его отдельно от выдаваемого пакета.", style="Hint.TLabel").grid(row=4, column=0, columnspan=4, sticky="ew", pady=(self.px(ds.SPACE_S), 0))
        self.path_row(card, 5, "Карта замен в Excel", self.mapping_xlsx, self.pick_mapping, "Файл…")
        self.wrap_label(card, text="Карта необязательна. Она содержит исходные значения. Храните её отдельно и не передавайте получателям данных.", style="Hint.TLabel").grid(row=6, column=0, columnspan=4, sticky="ew", pady=(self.px(ds.SPACE_S), 0))
        skip_check = self.wrap_check(card, text="Пропускать таблицы с ошибками входа (причины — в журнале; загрузка в базу всегда целиком)",
                                     variable=self.skip_error_tables)
        skip_check.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(self.px(ds.SPACE_S), 0))
        self.controls.append(skip_check.control)
        self.skip_check = skip_check
        ttk.Label(card, text="Форматы выдачи", style="Card.TLabel").grid(row=8, column=0, sticky="w")
        formats = ttk.Frame(card, style="Card.TFrame")
        formats.grid(row=8, column=1, columnspan=3, sticky="ew", padx=(self.px(ds.SPACE_L), 0), pady=self.px(ds.SPACE_S))
        self.export_formats = {}
        for index, (key, title) in enumerate((("csv", "CSV"), ("dump", "SQL COPY"), ("inserts", "SQL INSERT"))):
            variable = self.export_formats[key] = tk.BooleanVar(value=key != "inserts")
            control = self.wrap_check(formats, text=title, variable=variable)
            formats.columnconfigure(index, weight=1, uniform="format")
            control.grid(row=0, column=index, sticky="ew")
            self.controls.append(control.control)
            if key == "dump":
                self.dump_control = control.control

        card = self.card(cards_holder, "2. Настройки обезличивания")
        for row, (caption, variable, values) in enumerate([
            ("Отрасль", self.industry, [v["title"] for v in INDUSTRIES.values()]),
            ("Кодировка", self.encoding, ["UTF-8", "Windows-1251"]),
            ("Разделитель CSV", self.delimiter, ["Авто", ";", ",", "Табуляция", "|"]),
        ], start=1):
            ttk.Label(card, text=caption, style="Card.TLabel").grid(row=row, column=0, sticky="w", pady=self.px(ds.SPACE_XS))
            box = ttk.Combobox(card, font=self.font_field, textvariable=variable, values=values, state="readonly", width=35)
            box.grid(row=row, column=1, sticky="ew", padx=(self.px(ds.SPACE_L), 0), pady=self.px(ds.SPACE_XS))
            self.controls.append(box)
        ttk.Label(card, text="Схемы SQL", style="Card.TLabel").grid(row=4, column=0, sticky="w", pady=self.px(ds.SPACE_XS))
        entry = ttk.Entry(card, font=self.font_field, textvariable=self.schemas)
        entry.grid(row=4, column=1, sticky="ew", padx=(self.px(ds.SPACE_L), 0), pady=self.px(ds.SPACE_XS))
        self.controls.append(entry)
        self.wrap_label(card, text="Пусто — все схемы. Несколько схем — через запятую.", style="Hint.TLabel").grid(row=5, column=1, sticky="ew", padx=(self.px(ds.SPACE_L), 0))
        self.file_settings = [self.skip_check] + [widget for index in range(2, 6) for widget in card.grid_slaves(row=index)]
        self.wrap_label(card, text="Количества, цены и даты сохраняются, включая JSON. Тексты и бизнес-коды заменяются.\nsys_id очищается; change_author — snp. Системные поля не проверяются.", style="Hint.TLabel").grid(row=6, column=0, columnspan=2, sticky="ew", pady=(self.px(ds.SPACE_L), 0))
        bypass_check = self.wrap_check(card, text="Обрабатывать без эталонной модели", variable=self.bypass_model)
        bypass_check.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(self.px(ds.SPACE_S), 0))
        self.controls.append(bypass_check.control)
        self.wrap_label(card, text="Длина текстовых замен ограничена эталоном даже при отключённой модели. Во всех таблицах схемы действуют общие словари локаций (loc, locfr, locto, loc_from, loc_to, location, supplier), товаров (item, comp, product), потоков спроса (dmdstream, client), источников производства (prodsource, bomnum), версий производства (prodver), ресурсов (res, resource), транспорта (mot, transport_type), единиц измерения (uom, baseuom, unit), календарей, типов спроса и групп ресурсов. Без эталона и профиля связи не проверяются.", style="Hint.TLabel").grid(row=8, column=0, columnspan=2, sticky="ew", pady=(self.px(ds.SPACE_S), 0))
        ttk.Label(card, text="Профиль связности", style="Card.TLabel").grid(row=9, column=0, sticky="w", pady=self.px(ds.SPACE_XS))
        self.connectivity_selector = ttk.Combobox(card, font=self.font_field, textvariable=self.connectivity_choice,
                                                values=["Без профиля", "SNP v1", "Optimizer v2", "JSON-файл…"], state="readonly", width=35)
        self.connectivity_selector.grid(row=9, column=1, sticky="ew", padx=(self.px(ds.SPACE_L), 0), pady=self.px(ds.SPACE_XS))
        self.connectivity_selector.bind("<<ComboboxSelected>>", self.connectivity_selected)
        self.controls.append(self.connectivity_selector)
        self.profile_file_frame = ttk.Frame(card, style="Card.TFrame")
        self.profile_file_frame.columnconfigure(0, weight=1)
        self.profile_file_frame.columnconfigure(1, minsize=self.path_button_width + self.px(ds.SPACE_S))
        self.profile_file_entry = ttk.Entry(self.profile_file_frame, font=self.font_field, textvariable=self.connectivity_file)
        self.profile_file_entry.grid(row=0, column=0, sticky="ew")
        self.profile_file_button = ttk.Button(self.profile_file_frame, text="Файл…", command=self.pick_connectivity_profile)
        self.profile_file_button.grid(row=0, column=1, sticky="ew", padx=(self.px(ds.SPACE_S), 0))
        self.controls.extend([self.profile_file_entry, self.profile_file_button])
        require_check = self.wrap_check(card, text="Требовать проверку доступных связей", variable=self.require_integrity)
        require_check.grid(row=11, column=0, columnspan=2, sticky="ew", pady=(self.px(ds.SPACE_S), 0))
        self.require_integrity_check = require_check.control
        self.controls.append(require_check.control)
        self.wrap_label(card, text="Выбор профиля включает требование полного PASS. Его можно снять для неполного охвата; обнаруженная ошибка преобразования всегда блокирует выдачу.", style="Hint.TLabel").grid(row=12, column=0, columnspan=2, sticky="ew", pady=(self.px(ds.SPACE_S), 0))
        self.connectivity_toggle()

        card = self.card(cards_holder, "3. Загрузка в PostgreSQL (необязательно)")
        check = self.wrap_check(card, text="После проверок загрузить датасет в базу (TRUNCATE таблиц датасета + COPY)", variable=self.pg_enabled, command=self.pg_toggle)
        check.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, self.px(ds.SPACE_S)))
        self.controls.append(check.control)
        self.pg_frame = ttk.Frame(card, style="Card.TFrame")
        self.pg_frame.grid(row=2, column=0, columnspan=4, sticky="ew")
        self.pg_frame.columnconfigure(0, minsize=self.label_width + self.px(ds.SPACE_L))
        self.pg_frame.columnconfigure((1, 3), weight=1, uniform="pg_fields")
        pg_rows = [("Хост", self.pg_host, 0, 0), ("Порт", self.pg_port, 0, 2), ("База", self.pg_db, 1, 0),
                   ("Пользователь", self.pg_user, 1, 2), ("Пароль", self.pg_password, 2, 0), ("Целевая схема", self.pg_schema, 2, 2)]
        self.pg_entries = []
        for caption, variable, grid_row, grid_col in pg_rows:
            ttk.Label(self.pg_frame, text=caption, style="Card.TLabel").grid(row=grid_row, column=grid_col, sticky="w", pady=self.px(ds.SPACE_XS), padx=(self.px(ds.SPACE_XL) if grid_col else 0, self.px(ds.SPACE_L)))
            entry = ttk.Entry(self.pg_frame, font=self.font_field, textvariable=variable, show="*" if caption == "Пароль" else "")
            entry.grid(row=grid_row, column=grid_col + 1, sticky="ew", pady=self.px(ds.SPACE_XS))
            self.pg_entries.append(entry)
            self.controls.append(entry)
        self.wrap_label(self.pg_frame, text="Таблицы датасета должны существовать в целевой схеме. Ошибка до фиксации — откат всего набора.\nПри потере подтверждения фиксации нужно проверить базу. Пароль не сохраняется.", style="Hint.TLabel").grid(row=3, column=0, columnspan=4, sticky="ew", pady=(self.px(ds.SPACE_S), 0))
        self.pg_toggle()

        # Колесо мыши прокручивает зону карточек.
        def _wheel(event):
            canvas.yview_scroll(-1 * (event.delta // 120), "units")

        def bind_wheel(widget):
            widget.bind("<MouseWheel>", _wheel)
            for child in widget.winfo_children():
                bind_wheel(child)

        bind_wheel(cards_holder)
        # Tab navigation must reveal controls in the scrollable form, including
        # the profile fields when PostgreSQL makes the form taller.
        for control in self.controls:
            control.bind("<FocusIn>", self.reveal_control, add="+")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._poll_after = root.after(100, self.poll)

    def wrap_label(self, parent, **kwargs):
        # Width is supplied by the surrounding grid/canvas, not by long text.
        kwargs.setdefault("width", 1)
        label = ttk.Label(parent, **kwargs)
        def wrap(event):
            # Label's requested width includes its two one-pixel text margins.
            # Setting wraplength to the full width grows an unconstrained canvas
            # window by 2px on every idle layout, before its Configure can run.
            width = max(1, event.width - 2)
            if int(label.cget("wraplength") or 0) != width:
                label.configure(wraplength=width)
        label.bind("<Configure>", wrap)
        self._wrapped.append(label)
        return label

    def wrap_check(self, parent, text, variable, command=None):
        frame = ttk.Frame(parent, style="Card.TFrame")
        frame.columnconfigure(1, weight=1)
        check = ttk.Checkbutton(frame, variable=variable, command=command)
        check.grid(row=0, column=0, sticky="nw")
        label = self.wrap_label(frame, text=text, style="Card.TLabel")
        label.grid(row=0, column=1, sticky="ew", padx=(self.px(ds.SPACE_XS), 0))
        label.bind("<Button-1>", lambda event: check.invoke())
        frame.control = check
        return frame

    def layout_footer(self, event=None):
        buttons = self._footer_buttons
        width = event.width if event else self.footer.winfo_width()
        gap = self.px(ds.SPACE_S)
        # Reserve two rows at minimum width even if DPI rounding makes
        # the buttons appear to fit on one line.
        secondary = max(button.winfo_reqwidth() for button in buttons[1:])
        row_width = buttons[0].winfo_reqwidth() + (secondary + gap) * (len(buttons) - 1)
        two_rows = self.root.winfo_width() <= self.px(870) or width < row_width
        equal_width = two_rows or width >= max(b.winfo_reqwidth() for b in buttons) * len(buttons) + gap * (len(buttons) - 1)
        if getattr(self, "_footer_layout", None) == (two_rows, equal_width):
            return
        self._footer_layout = two_rows, equal_width
        self._footer_two_rows = two_rows
        for button in buttons:
            button.grid_forget()
        columns = 2 if two_rows else len(buttons)
        # Separate gap columns keep all secondary actions the same width.
        for column in range(len(buttons)):
            stretch = column < columns and (equal_width or column > 0)
            self.footer.columnconfigure(2 * column, weight=int(stretch), uniform="actions" if stretch else "")
            if column:
                self.footer.columnconfigure(2 * column - 1, minsize=gap if column < columns else 0)
        for index, button in enumerate(buttons):
            row, column = divmod(index, columns)
            button.grid(row=row, column=2 * column, sticky="ew", pady=(0, gap if two_rows and row == 0 else 0))

    def diagnostics(self):
        style = self.theme["style"]
        controls = [control for control in self.controls if isinstance(control, (ttk.Entry, ttk.Combobox))]
        actual = {name: tkfont.Font(root=self.root, font=font).actual() for name, font in self.theme["fonts"].items()}
        widget_fonts = {f"{'combo' if isinstance(control, ttk.Combobox) else 'entry'}:{index}":
                        tkfont.Font(root=self.root, font=control.cget("font")).actual()
                        for index, control in enumerate(controls)}
        popdown_fonts = {}
        for index, control in enumerate(controls):
            if isinstance(control, ttk.Combobox):
                popup = self.root.tk.call("ttk::combobox::PopdownWindow", str(control))
                font = self.root.tk.call(popup + ".f.l", "cget", "-font")
                popdown_fonts[str(index)] = tkfont.Font(root=self.root, font=font).actual()
        return {"fonts": {"resolved": self.theme["faces"], "actual": actual, "widgets": widget_fonts,
                          "popdowns": popdown_fonts,
                          "selected_faces": selected_font_evidence() if self.theme["faces"]["bundled"] else {},
                          "configured_pixels": {name: abs(font[1]) for name, font in self.theme["fonts"].items()}},
                "scale": self.theme["scale"],
                "heights": {"entry": next(control.winfo_reqheight() for control in controls if isinstance(control, ttk.Entry)),
                            "combo": next(control.winfo_reqheight() for control in controls if isinstance(control, ttk.Combobox)),
                            "button": self.start_button.winfo_reqheight()},
                "actual_heights": {"entry": next(control.winfo_height() for control in controls if isinstance(control, ttk.Entry)),
                                   "combo": next(control.winfo_height() for control in controls if isinstance(control, ttk.Combobox)),
                                   "button": self.start_button.winfo_height()},
                "layouts": {name: style.layout(name) for name in ("TEntry", "TCombobox", "Primary.TButton", "RoundedCard.TFrame")},
                "radii": {"button": ds.RADIUS_BUTTON, "input": ds.RADIUS_INPUT, "card": ds.RADIUS_CARD},
                "states": {name: {state: style.lookup(name, "background", tuple(state.split())) for state in ("disabled active pressed", "pressed active", "active", "!active")}
                           for name in ("Primary.TButton", "Secondary.TButton")}}

    def card(self, parent, title):
        surface = ttk.Frame(parent, style="RoundedCard.TFrame")
        surface.pack(fill="x", pady=(0, self.px(ds.SPACE_L)))
        for corner in ("nw", "ne", "sw", "se"):
            backdrop = ttk.Label(surface, style="CardCorner" + corner + ".TLabel")
            backdrop.place(relx=1 if "e" in corner else 0, rely=1 if "s" in corner else 0,
                           anchor=corner, width=self.px(ds.RADIUS_CARD), height=self.px(ds.RADIUS_CARD))
        frame = ttk.Frame(surface, style="Card.TFrame")
        frame.pack(fill="both", expand=True, padx=self.px(ds.SPACE_L), pady=self.px(ds.SPACE_L))
        self.cards.append(frame)
        frame.columnconfigure(0, minsize=self.label_width)
        frame.columnconfigure(1, weight=1)
        self.wrap_label(frame, text=title, style="Heading.TLabel").grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, self.px(ds.SPACE_S)))
        return frame

    def _path_columns(self, frame):
        frame.columnconfigure(0, minsize=self.label_width)
        frame.columnconfigure(1, weight=1)
        frame.columnconfigure(2, minsize=self.path_button_width)
        frame.columnconfigure(3, minsize=self.path_button_width + self.px(ds.SPACE_S))

    def path_row(self, parent, row, caption, variable, callback, button, secondary=None):
        ttk.Label(parent, text=caption, style="Card.TLabel").grid(row=row, column=0, sticky="w", pady=self.px(ds.SPACE_XS))
        entry = ttk.Entry(parent, font=self.font_field, textvariable=variable)
        entry.grid(row=row, column=1, sticky="ew", padx=self.px(ds.SPACE_L), pady=self.px(ds.SPACE_XS))
        control = ttk.Button(parent, text=button, command=callback)
        control.grid(row=row, column=2, sticky="ew", pady=self.px(ds.SPACE_XS))
        self.controls.extend([entry, control])
        if secondary:
            control = ttk.Button(parent, text=secondary[0], command=secondary[1])
            control.grid(row=row, column=3, sticky="ew", padx=(self.px(ds.SPACE_S), 0), pady=self.px(ds.SPACE_XS))
            self.controls.append(control)

    def choose_source(self, name):
        if self.source_toggle.instate(["!disabled"]) and self.source_mode.get() != name:
            self.source_toggle.invoke()
        return "break"

    def switch_source(self):
        for name, label in self.source_labels.items():
            label.state(["selected" if name == self.source_mode.get() else "!selected"])
        if self.source_mode.get() == "PostgreSQL":
            self.file_box.grid_remove()
            self.status.set(self.pg_summary.get())
            self.database_box.grid(row=1, column=0, sticky="ew")
            for widget in self.file_settings:
                widget.grid_remove()
        else:
            self.database_box.grid_remove()
            self.status.set("Выберите файл, папку или подключение к PostgreSQL")
            self.file_box.grid()
            for widget in self.file_settings:
                widget.grid()

    def pick_pg(self):
        from .pg_picker import SourceDialog
        SourceDialog(self)

    def select_source(self, path):
        if path:
            self.source.set(path)
            p = Path(path)
            parent = p.parent
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.output.set(str(parent / f"snp_anon_{stamp}"))
            if not self.project.get():
                self.project.set(str(parent / "client.snpanon"))

    def pick_source(self):
        self.select_source(filedialog.askopenfilename(filetypes=[
            ("Выгрузка данных", "*.sql *.zip *.xlsx"), ("Excel", "*.xlsx"), ("ZIP-архив", "*.zip"), ("PostgreSQL SQL", "*.sql")]))

    def pick_csv(self):
        self.select_source(filedialog.askdirectory(title="Папка с CSV/XLSX"))

    def pick_output(self):
        parent = filedialog.askdirectory(title="Родительская папка результата")
        if parent:
            self.output.set(str(Path(parent) / ("snp_anon_" + datetime.now().strftime("%Y%m%d_%H%M%S"))))

    def pick_project(self):
        path = filedialog.askopenfilename(filetypes=[("Проект SNP Anonymizer", "*.snpanon")])
        if path:
            self.project.set(path)
            try:
                import sqlite3
                with sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True) as db:
                    industry = db.execute("SELECT value FROM settings WHERE name='industry'").fetchone()[0]
                    self.industry.set(INDUSTRIES[industry]["title"])
            except Exception:
                messagebox.showerror("Проект", "Не удалось прочитать настройки проекта.")

    def new_project(self):
        parent = filedialog.askdirectory(parent=self.root, title="Папка для нового проекта (отдельно от входа и результата)", mustexist=True)
        if not parent:
            return
        # Only choose the path here: the pipeline creates the project after
        # validating the input and output locations. Never reuse an old map.
        try:
            for _ in range(10):
                path = Path(parent) / f"client_{uuid4().hex}.snpanon"
                if not path.exists() and not path.is_symlink():
                    self.project.set(str(path))
                    return
        except OSError:
            pass
        messagebox.showerror("Новый проект", "Не удалось выбрать имя нового проекта. Выберите другую папку.", parent=self.root)

    def pick_mapping(self):
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Книга Excel", "*.xlsx")])
        if path:
            self.mapping_xlsx.set(path)

    def connectivity_toggle(self):
        if self.connectivity_choice.get() == "JSON-файл…":
            self.profile_file_frame.grid(row=10, column=1, sticky="ew", padx=(self.px(ds.SPACE_L), 0), pady=self.px(ds.SPACE_XS))
        else:
            self.profile_file_frame.grid_remove()
        state = "normal" if not self.running and self.connectivity_choice.get() == "JSON-файл…" else "disabled"
        self.profile_file_entry.configure(state=state)
        self.profile_file_button.configure(state=state)

    def reveal_control(self, event):
        widget = event.widget
        bounds = self.canvas.bbox("all")
        if not bounds or not widget.winfo_ismapped():
            return
        top = self.canvas.winfo_rooty()
        bottom = top + self.canvas.winfo_height()
        widget_top = widget.winfo_rooty()
        widget_bottom = widget_top + widget.winfo_height()
        margin = self.px(ds.SPACE_S)
        delta = (widget_top - top - margin if widget_top < top + margin else
                 widget_bottom - bottom + margin if widget_bottom > bottom - margin else 0)
        if delta:
            height = max(1, bounds[3] - bounds[1])
            self.canvas.yview_moveto((self.canvas.canvasy(0) + delta) / height)

    def connectivity_selected(self, event=None):
        choice = self.connectivity_choice.get()
        if choice == "JSON-файл…":
            path = filedialog.askopenfilename(parent=self.root, title="Профиль связности", filetypes=[("JSON-профиль", "*.json")])
            if not path:
                self.connectivity_choice.set(self._profile_previous_choice)
                self.connectivity_toggle()
                return
            self.connectivity_file.set(path)
        self._profile_previous_choice = choice
        self.require_integrity.set(choice != "Без профиля")
        self.connectivity_toggle()

    def pick_connectivity_profile(self):
        path = filedialog.askopenfilename(parent=self.root, title="Профиль связности", filetypes=[("JSON-профиль", "*.json")])
        if path:
            self.connectivity_file.set(path)
            self.connectivity_choice.set("JSON-файл…")
            self._profile_previous_choice = "JSON-файл…"
            self.require_integrity.set(True)
            self.connectivity_toggle()

    def connectivity_options(self):
        choice = self.connectivity_choice.get()
        if choice == "Без профиля":
            return None
        if choice == "SNP v1":
            return "builtin:snp-v1"
        if choice == "Optimizer v2":
            return "builtin:optimizer-v2"
        if choice == "JSON-файл…" and self.connectivity_file.get().strip():
            return self.connectivity_file.get().strip()
        messagebox.showerror("Профиль связности", "Выберите JSON-файл профиля связности.", parent=self.root)
        raise ValueError("connectivity_profile")

    def export_log(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            written = self.runlog.write_csv(path)
            messagebox.showinfo("Журнал", f"Записано записей: {written}.")
        except (OSError, ValueError) as error:
            messagebox.showerror("Журнал", f"Не удалось записать файл ({type(error).__name__}).")

    def pg_toggle(self):
        if self.pg_enabled.get():
            self.export_formats["dump"].set(True)
        self.dump_control.configure(state="disabled" if self.pg_enabled.get() or self.running else "normal")
        state = "normal" if self.pg_enabled.get() else "disabled"
        for entry in self.pg_entries:
            entry.configure(state=state)
        # Поля подключения занимают ~10 строк; до включения флажка они скрыты.
        if self.pg_enabled.get():
            self.pg_frame.grid(row=2, column=0, columnspan=4, sticky="ew")
        else:
            self.pg_frame.grid_remove()

    def pg_options(self):
        if not self.pg_enabled.get():
            return None
        if not all(v.get().strip() for v in [self.pg_host, self.pg_db, self.pg_user]):
            messagebox.showerror("PostgreSQL", "Укажите хост, базу и пользователя для загрузки.")
            raise ValueError("pg")
        if not self.pg_port.get().strip().isdigit():
            messagebox.showerror("PostgreSQL", "Порт должен быть числом.")
            raise ValueError("pg")
        return PgOptions(self.pg_host.get().strip(), int(self.pg_port.get()), self.pg_db.get().strip(),
                         self.pg_user.get().strip(), self.pg_password.get(), self.pg_schema.get().strip() or "public")

    def start(self):
        database = self.source_mode.get() == "PostgreSQL"
        incoming = self.pg_source if database else None
        if database and not incoming:
            messagebox.showerror("PostgreSQL", "Подключитесь к базе и выберите таблицы версии.")
            return
        if not (database or self.source.get().strip()) or not self.output.get().strip() or not self.project.get().strip():
            messagebox.showerror("Параметры", "Выберите исходные данные, новую папку результата и файл проекта.")
            return
        industry = next(k for k, v in INDUSTRIES.items() if v["title"] == self.industry.get())
        try:
            pg = self.pg_options()
            connectivity_profile = self.connectivity_options()
        except ValueError:
            return
        formats = tuple(key for key, var in self.export_formats.items() if var.get())
        if not formats:
            messagebox.showerror("Форматы выдачи", "Выберите хотя бы один формат результата.")
            return
        if incoming and pg:
            if (incoming.dbname, incoming.schema) == (pg.dbname, pg.schema):
                messagebox.showerror("PostgreSQL", "Загрузка в исходную базу и схему запрещена.")
                return
        self.runlog = RunLog()
        def confirm_pg(target, tables):
            answer = queue.Queue(maxsize=1)
            self.events.put(("confirm_pg", (target, tables, answer)))
            while not self.cancel.is_set():
                try:
                    return answer.get(timeout=.1)
                except queue.Empty:
                    continue
            return False

        options = Options(None if database else Path(self.source.get()), Path(self.output.get()), Path(self.project.get()), industry,
                          "cp1251" if self.encoding.get() == "Windows-1251" else "utf-8-sig",
                          {"Авто": None, "Табуляция": "\t"}.get(self.delimiter.get(), self.delimiter.get()),
                          () if database else tuple(s.strip() for s in self.schemas.get().split(",") if s.strip()), "public", pg,
                          Path(self.mapping_xlsx.get()) if self.mapping_xlsx.get().strip() else None, True,
                          self.runlog, not database and self.skip_error_tables.get(), self.bypass_model.get(),
                          connectivity_profile=connectivity_profile, require_integrity=self.require_integrity.get(), formats=formats, source_pg=incoming,
                          confirm_pg=confirm_pg if pg else None)
        self.running = True
        self.cancel.clear()
        self.bar["value"] = 0
        self.start_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.open_button.configure(state="disabled")
        self.export_button.configure(state="disabled")
        for control in self.controls:
            control.configure(state="disabled")
        self.result.set("Обработка идёт локально." + (" После проверок датасет будет загружен в PostgreSQL." if pg else " Исходные файлы сохраняются."))

        def progress(stage, amount, message):
            try:
                self.events.put_nowait(("progress", (stage, amount, message)))
            except queue.Full:
                pass

        def worker():
            try:
                report = run(options, progress, self.cancel)
                self.events.put(("done", report))
            except PgCommitUncertain as error:
                self.events.put(("uncertain", str(error)))
            except AnonymizerError as error:
                report_path = getattr(error, "report_path", None)
                if report_path is not None:
                    self.events.put(("diagnostic", (str(error), str(report_path))))
                else:
                    self.events.put(("error", str(error)))
            except Exception:
                self.events.put(("error", "Внутренняя ошибка обработки. Клиентские значения не записаны в журнал."))
        threading.Thread(target=worker, daemon=False).start()

    def poll(self):
        if self._poll_after is not None:
            try:
                self.root.after_cancel(self._poll_after)
            except tk.TclError:
                pass
            self._poll_after = None
        if not self._window_alive():
            return
        try:
            self._poll_once()
        finally:
            # A malformed/new event must not strand the worker's terminal
            # event in the queue. Tk still reports unexpected callback errors.
            if self._window_alive():
                self._poll_after = self.root.after(100, self.poll)

    def _window_alive(self):
        try:
            return bool(self.root.winfo_exists() and self.canvas.winfo_exists())
        except tk.TclError:
            return False

    def _poll_once(self):
        while not self.events.empty():
            kind, data = self.events.get_nowait()
            if kind == "confirm_pg":
                from .pg_picker import confirm_target
                target, tables, answer = data
                accepted = False
                try:
                    if not self.cancel.is_set():
                        accepted = confirm_target(self, target, tables)
                finally:
                    answer.put(accepted)
            elif kind == "progress":
                stage, amount, message = data
                if stage in PROGRESS_RANGES:
                    base, scale = PROGRESS_RANGES[stage]
                    self.bar["value"] = base + min(1, max(0, amount)) * scale
                self.status.set(message)
            else:
                self.running = False
                self.start_button.configure(state="normal")
                self.export_button.configure(state="normal")
                self.cancel_button.configure(state="disabled")
                for control in self.controls:
                    control.configure(state="readonly" if isinstance(control, ttk.Combobox) else "normal")
                self.pg_toggle()
                self.connectivity_toggle()
                if kind == "done":
                    self.bar["value"] = 100
                    self.status.set(f"Готово: {data['tables']} таблиц, {data['rows']:,} строк")
                    missing = sum(f.get("status") == "target_not_in_input" or f.get("missing_after", 0) > 0 for f in data["validation"]["foreign_keys"])
                    loaded = f" В PostgreSQL загружено строк: {data['pg_load']['rows']:,} (схема {data['pg_load']['schema']})." if "pg_load" in data else ""
                    integrity = data.get("integrity_status")
                    coverage = data.get("coverage") or {}
                    checked, skipped, declared = (coverage.get(key) for key in ("checked", "skipped", "declared"))
                    has_counts = all(isinstance(value, int) and value >= 0 for value in (checked, skipped, declared))
                    if integrity == "PASSED":
                        scope = "Обязательные проверки связности пройдены."
                    elif integrity == "NOT_CHECKED":
                        scope = ("Набор опубликован. Связность проверена частично."
                                 if has_counts and checked else "Набор опубликован. Связность не подтверждена.")
                    else:
                        scope = "Проверки завершены; точный охват указан в отчёте."
                    if has_counts:
                        scope += f" Проверено: {checked} из {declared}; пропущено: {skipped}."
                    source_warning = " Есть исходные дефекты данных." if data.get("source_integrity_status") == "WARNINGS" else ""
                    self.result.set(f"{scope}{source_warning} Предупреждений по ссылкам: {missing}.{loaded} Причины пропусков — в report.json и журнале CSV.")
                    self.open_button.configure(state="normal")
                elif kind == "uncertain":
                    self.status.set("Результат COMMIT PostgreSQL не подтверждён")
                    self.result.set(data + " Подробности — в журнале прогона.")
                    self.open_button.configure(state="normal")
                    if not self.pending_close:
                        messagebox.showwarning("PostgreSQL", data)
                elif kind == "diagnostic":
                    self.status.set("Создан диагностический отчёт; набор данных не опубликован")
                    self.result.set(data[0] + " Диагностика — report.json в папке результата.")
                    self.open_button.configure(state="normal")
                    if not self.pending_close:
                        messagebox.showerror("Проверка связности", data[0])
                else:
                    self.status.set("Итоговый пакет не создан")
                    self.result.set(data + " Журнал прогона доступен кнопкой «Выгрузить журнал (CSV)».")
                    if not self.pending_close:
                        messagebox.showerror("Обработка", data)
                if self.pending_close:
                    self.root.destroy()
                    return

    def open_result(self):
        if Path(self.output.get()).is_dir():
            os.startfile(self.output.get())

    def on_close(self):
        if self.running:
            self.pending_close = True
            self.cancel.set()
            self.status.set("Отмена запрошена. Ожидаем завершения текущей операции…")
        else:
            self.root.destroy()


def launch(smoke=False, smoke_report=None):
    prepare_gui()
    root = tk.Tk()
    app = Application(root)
    if smoke:
        root.update_idletasks()
        root.update()
        report = app.diagnostics()
        # Exercise the same queue consumer as processing, not only static DS.
        # No data/pipeline run is implied by this small event-contract probe.
        stages = ("prevalidate", "connectivity", "verify_exports")
        for stage in stages:
            app.events.put_nowait(("progress", (stage, .5, "Проверка обработки событий")))
            app._poll_once()
            base, scale = PROGRESS_RANGES[stage]
            if float(app.bar["value"]) != base + .5 * scale:
                raise RuntimeError("Processing progress stage failed")
        saved = float(app.bar["value"])
        app.events.put_nowait(("progress", ("future-stage", .5, "Дополнительная стадия")))
        app.poll()
        progress_evidence = {
            "checked_stages": list(stages),
            "unknown_stage_keeps_value": float(app.bar["value"]) == saved,
            "queue_drained": app.events.empty(),
            "poll_scheduled": app._poll_after is not None,
        }
        if not all(progress_evidence[key] for key in ("unknown_stage_keeps_value", "queue_drained", "poll_scheduled")):
            raise RuntimeError("Processing event loop failed")
        report["processing_progress"] = progress_evidence
        if smoke_report is not None:
            Path(smoke_report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        root.destroy()
        faces = report["fonts"]["selected_faces"]
        if getattr(sys, "frozen", False) and (not report["fonts"]["resolved"]["bundled"]
                or len(faces) != 3 or not all(face["matches_bundled"] for face in faces.values())):
            raise RuntimeError("Bundled Manrope failed to load")
    else:
        root.mainloop()
