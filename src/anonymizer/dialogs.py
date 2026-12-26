"""Shared In.Plan windows. Keep OS file pickers native."""
import tkinter as tk
from tkinter import ttk

from . import ds_tokens as ds
from .theme import install


def dialog(parent, title, heading, width, height=None):
    window = tk.Toplevel(parent)
    root = window._root()
    theme = install(root)
    px = theme["px"]
    window.title(title)
    window.configure(background=ds.BG_CANVAS)
    window.transient(window.master.winfo_toplevel())
    ttk.Label(window, text=heading, style="Dialog.TLabel").pack(fill="x")

    def position():
        if not window.winfo_exists():
            return
        sw, sh = window.winfo_screenwidth(), window.winfo_screenheight()
        w = min(px(width), sw - 32)
        h = min(px(height) if height else window.winfo_reqheight(), sh - 92)
        owner = window.master.winfo_toplevel()
        x = owner.winfo_rootx() + (owner.winfo_width() - w) // 2
        y = owner.winfo_rooty() + (owner.winfo_height() - h) // 2
        window.geometry(f"{w}x{h}+{max(0, min(x, sw-w))}+{max(0, min(y, sh-h-92))}")
        if window.minsize()[0] < px(540):
            window.minsize(min(w, px(540)), min(h, px(340)))

    window.after_idle(position)
    window.bind("<Escape>", lambda event: window.destroy())
    return window


def document(window, height=10):
    theme = install(window._root())
    px = theme["px"]
    frame = ttk.Frame(window, style="Card.TFrame")
    frame.pack(fill="both", expand=True, padx=px(16), pady=px(12))
    text = tk.Text(frame, wrap="word", height=height, width=1, relief="flat", borderwidth=0,
                   background=ds.BG_SURFACE, foreground=ds.TEXT_PRIMARY, font=theme["fonts"]["body"],
                   highlightthickness=1, highlightbackground=ds.BORDER_TERTIARY,
                   highlightcolor=ds.BRAND, selectbackground=ds.BRAND_100, selectforeground=ds.TEXT_PRIMARY,
                   padx=px(16), pady=px(12), spacing2=px(3), spacing3=px(5))
    scroll = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    text.pack(fill="both", expand=True)
    return text


def actions(window):
    px = install(window._root())["px"]
    frame = ttk.Frame(window)
    frame.pack(side="bottom", fill="x", padx=px(16), pady=(0, px(12)))
    return frame


def _notice(title, message, kind, parent):
    window = dialog(parent, title, title, 540, 300)
    px = install(window._root())["px"]
    caption = {"problem": "Ошибка", "warning": "Внимание", "norm": "Готово"}[kind]
    ttk.Label(window, text=caption, style=kind + ".TLabel").pack(anchor="w", padx=px(16), pady=(px(12), 0))
    close = ttk.Button(actions(window), text="Закрыть", style="Primary.TButton", command=window.destroy)
    close.pack(side="right")
    body = document(window)
    body.insert("1.0", message)
    body.configure(state="disabled")
    window.grab_set()
    close.focus_set()
    window.wait_window()


def showerror(title, message, parent=None):
    _notice(title, message, "problem", parent)


def showinfo(title, message, parent=None):
    _notice(title, message, "norm", parent)


def showwarning(title, message, parent=None):
    _notice(title, message, "warning", parent)
