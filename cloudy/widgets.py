"""Shared Tk controls and modal dialogs for the desktop and folder browser."""
import math
import tkinter as tk
from tkinter import ttk

from .artwork import blend
from .themes import DEFAULT_THEME, THEMES


def palette(widget):
    return getattr(widget._root(), "cloudy_colors", THEMES[DEFAULT_THEME])


def _pill(master, fill, edge, backdrop):
    # Opaque antialiased corners match each parent instead of the platform button face.
    size = 29
    image = tk.PhotoImage(master=master, width=size, height=size)
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            dx, dy = abs(x - 14) - 1.5, abs(y - 14) - 1.5
            distance = math.hypot(max(dx, 0), max(dy, 0)) + min(max(dx, dy), 0) - 13
            outer = max(0, min(1, .5 - distance))
            inner = max(0, min(1, -.5 - distance))
            row.append(blend(blend(backdrop, edge, outer), fill, inner))
        rows.append("{" + " ".join(row) + "}")
    image.put(" ".join(rows))
    return image


def button_style(parent, role):
    root = parent._root()
    c = palette(parent)
    style = ttk.Style(root)
    backdrop = c.surface if isinstance(parent, ttk.Widget) else parent.cget("background")
    rgb = parent.winfo_rgb(backdrop)
    backdrop = "#" + "".join(f"{component // 257:02x}" for component in rgb)
    element = "cloudy" + c.accent[1:] + backdrop[1:] + role
    name = element + ".TButton"
    if element in root.button_images:
        return name
    fill, edge, ink = {
        "Primary": (c.accent, c.accent, "#ffffff"),
        "Soft": (c.surface, blend(c.surface, c.ink, .24), c.ink),
        "Quiet": (backdrop, backdrop, c.muted),
        "Stop": (c.surface, blend(c.surface, "#b14b39", .54), "#ecad9a" if c == THEMES["night"] else "#923a2b"),
    }[role]
    normal = _pill(root, fill, edge, backdrop)
    hover = _pill(root, blend(fill, c.ink, .08), c.accent, backdrop)
    focus = _pill(root, fill, c.accent if role != "Primary" else c.ink, backdrop)
    disabled = _pill(root, backdrop, blend(backdrop, c.muted, .20), backdrop)
    root.button_images[element] = (normal, hover, focus, disabled)
    style.element_create(element, "image", normal, ("disabled", disabled), ("pressed", hover),
                         ("active", hover), ("focus", focus), border=14, padding=0, sticky="nsew")
    layout = [(element, {"sticky": "nsew", "children": [
        ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nswe"})]})]})]
    style.layout(name, layout)
    style.configure(name, foreground=ink, background=backdrop, padding=(13, 7), width=0, anchor="center")
    style.map(name, foreground=[("disabled", c.muted)])
    return name


def install(master, colors):
    root = master._root()
    root.cloudy_colors = colors
    style = ttk.Style(root)
    if style.theme_use() != "clam":
        style.theme_use("clam")
    if not hasattr(root, "button_images"):
        root.button_images = {}
    c = colors
    line = blend(c.surface, c.ink, .23)
    style.configure("TFrame", background=c.surface)
    style.configure("TScrollbar", troughcolor=c.paper, background=c.selection, borderwidth=0, arrowsize=11)
    style.configure("TEntry", fieldbackground=c.surface, foreground=c.ink, bordercolor=line,
                    lightcolor=c.surface, darkcolor=c.surface, padding=(7, 4))
    style.configure("TCombobox", fieldbackground=c.surface, background=c.soft, bordercolor=line,
                    arrowcolor=c.muted, lightcolor=c.surface, darkcolor=c.surface, padding=(7, 4))
    style.map("TEntry", bordercolor=[("focus", c.accent)])
    style.map("TCombobox", bordercolor=[("focus", c.accent)], fieldbackground=[("readonly", c.surface), ("disabled", c.soft)])
    style.configure("TCheckbutton", background=c.surface, foreground=c.ink, indicatorbackground=c.surface)
    style.map("TCheckbutton", background=[("active", c.surface)], indicatorbackground=[("selected", c.selection)])


def button(parent, text, command, role="Soft", **kwargs):
    if not hasattr(parent._root(), "button_images"):
        install(parent, palette(parent))
    return ttk.Button(parent, text=text, command=command, style=button_style(parent, role), cursor="hand2", **kwargs)


def dialog(parent, title):
    c = palette(parent)
    d = tk.Toplevel(parent)
    d.title(title)
    d.configure(bg=c.surface)
    d.transient(parent.winfo_toplevel())
    return d


def prompt(title, message, choices, parent=None, password=False):
    parent = parent or tk._default_root
    owned = parent is None
    if owned:
        parent = tk.Tk()
        parent.withdraw()
    c = palette(parent)
    d = dialog(parent, title)
    if owned:
        d.transient("")
    previous = d.grab_current()
    result = None
    tk.Label(d, text=title, font=("TkDefaultFont", 14, "bold"), bg=c.surface, fg=c.ink).pack(anchor="w", padx=23, pady=(20, 7))
    tk.Label(d, text=message, wraplength=440, justify="left", bg=c.surface, fg=c.muted).pack(anchor="w", padx=23)
    entry = None
    if password:
        entry = ttk.Entry(d, show="•", width=38)
        entry.pack(fill="x", padx=23, pady=(12, 0))
    bar = tk.Frame(d, bg=c.surface)
    bar.pack(fill="x", padx=19, pady=(16, 18))
    def finish(value=None):
        nonlocal result
        result = entry.get() if entry is not None and value else value
        d.destroy()
    for index, (text, value) in enumerate(choices):
        btn = button(bar, text, lambda v=value: finish(v), "Primary" if index == 0 else "Soft")
        btn.pack(side="right", padx=3)
    d.protocol("WM_DELETE_WINDOW", finish)
    d.bind("<Escape>", lambda _: finish())
    d.bind("<Return>", lambda _: finish(choices[0][1]) if entry is not None or len(choices) == 1 else None)
    d.update_idletasks()
    x = parent.winfo_rootx() + (parent.winfo_width() - d.winfo_reqwidth()) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - d.winfo_reqheight()) // 2
    d.geometry(f"+{max(0,x)}+{max(0,y)}")
    d.grab_set()
    (entry or btn).focus_set()
    try:
        d.wait_window()
    finally:
        if previous is not None and previous.winfo_exists():
            previous.grab_set()
        if owned:
            parent.destroy()
    return result


def showinfo(title, message, parent=None):
    return prompt(title, message, [("知道了", True)], parent)


showerror = showwarning = showinfo


def askyesno(title, message, parent=None):
    return bool(prompt(title, message, [("继续", True), ("取消", False)], parent))


def askstring(title, message, show="*", parent=None):
    return prompt(title, message, [("确认", True), ("取消", None)], parent, password=True)
