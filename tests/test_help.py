"""Help window content: complete sections, user-safe wording, no placeholders."""
from anonymizer import __version__
from anonymizer.help_text import HELP_TEXT, show_help


def test_help_covers_all_product_areas():
    for marker in ["НАЗНАЧЕНИЕ", "КАК ПОЛЬЗОВАТЬСЯ", "ПРОЕКТ .SNPANON", "ЧТО ЗАМЕНЯЕТСЯ",
                   "ПРОВЕРКИ", "РЕЗУЛЬТАТ", "ЗАГРУЗКА В POSTGRESQL", "БЕЗОПАСНОСТЬ",
                   "dump.sql", "inserts.sql", "manifest.json", "report.json", "sys_id",
                   "TRUNCATE", "F1"]:
        assert marker in HELP_TEXT, marker


def test_help_has_no_placeholder_or_sample_values():
    for forbidden in ["TODO", "FIXME", "SYN_", "XXX", "SECRET", "localhost", "54329"]:
        assert forbidden not in HELP_TEXT, forbidden


def test_window_title_carries_version(tk_root):
    window = show_help(tk_root, __version__)
    try:
        assert window.title() == f"Справка — SNP Anonymizer {__version__}"
    finally:
        window.destroy()


def test_search_navigation_and_single_instance(tk_root):
    import tkinter as tk
    from tkinter import ttk

    window = show_help(tk_root, __version__)
    try:
        tk_root.update()
        assert show_help(tk_root, __version__) is window
        children = [w for frame in window.winfo_children() for w in frame.winfo_children()]
        body = next(w for w in children if isinstance(w, tk.Text))
        sections = next(w for w in children if isinstance(w, ttk.Combobox))
        assert "Чтение из PostgreSQL" in sections["values"]
        assert "Загрузка в PostgreSQL" in sections["values"]
        field = next(w for w in children if type(w) is ttk.Entry)
        field.insert(0, "postgresql")
        first = body.tag_ranges("current")
        assert len(first) == 2 and body.get(*first).lower() == "postgresql"
        field.focus_force()
        tk_root.update()
        field.event_generate("<Return>")
        assert body.tag_ranges("current") != first
        field.event_generate("<Shift-Return>")
        assert body.tag_ranges("current") == first
        field.delete(0, "end")
        assert not body.tag_ranges("match")
        sections.current(sections["values"].index("Чтение из PostgreSQL"))
        sections.event_generate("<<ComboboxSelected>>")
        tk_root.update()
        assert body.yview()[0] > 0
    finally:
        window.destroy()
