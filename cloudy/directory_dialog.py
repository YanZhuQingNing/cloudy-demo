"""Batch selection of directories to exclude from a task."""
import os
from pathlib import Path
import stat
import tkinter as tk
from tkinter import ttk

from . import widgets as messagebox
from .widgets import button, palette

from .state import exclusion_path


def choose_directories(parent, root, existing, add):
    if os.name != "nt":
        DirectoryDialog(parent, root, existing, add)
        return

    from .windows_folders import pick_batch

    window = parent.winfo_toplevel()
    window.update_idletasks()
    owner = int(window.wm_frame(), 0)
    start = root
    pending = set()
    while True:
        try:
            result = pick_batch(owner, start, len(pending))
        except OSError as exc:
            messagebox.showerror("无法打开或读取系统目录选择器", str(exc), parent=window)
            return
        if result is None:
            return
        paths, more = result
        try:
            relative = [exclusion_path(root, path, True) for path in paths]
        except (OSError, RuntimeError, ValueError) as exc:
            messagebox.showerror("请选择任务源目录内的文件夹", str(exc), parent=window)
            start = root
            continue
        pending.update(relative)
        if not more:
            add(sorted(pending))
            return
        if relative:
            start = root / relative[-1].parent


class DirectoryDialog(tk.Toplevel):
    def __init__(self, parent, root, existing, add):
        super().__init__(parent)
        c = palette(parent)
        self.configure(bg=c.surface)
        self.root_path = root
        self.existing = set(existing)
        self.checked = set()
        self.add = add
        self.previous_grab = self.grab_current()
        self.title("批量添加跳过目录")
        self.transient(parent.winfo_toplevel())
        self.geometry("620x460")
        self.minsize(410, 290)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        tk.Label(self, text="点击方框勾选目录，展开其他文件夹可继续选择。", bg=c.surface, fg=c.ink).grid(
            row=0, column=0, sticky="w", padx=12, pady=8)
        body = ttk.Frame(self)
        body.grid(row=1, column=0, sticky="nsew", padx=12)
        self.tree = ttk.Treeview(body, columns=("check",), show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="目录", anchor="w")
        self.tree.heading("check", text="勾选")
        self.tree.column("#0", width=390, minwidth=120)
        self.tree.column("check", width=68, stretch=False, anchor="center")
        scroll = ttk.Scrollbar(body, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewOpen>>", lambda _: self.expand(self.tree.focus()))
        self.tree.bind("<Button-1>", self.click)
        self.tree.bind("<space>", self.toggle_selection)

        bar = ttk.Frame(self)
        bar.grid(row=2, column=0, sticky="ew", padx=12, pady=10)
        self.status = tk.StringVar(value="可用 Ctrl 或 Shift 多选行，再按空格勾选。")
        tk.Label(bar, textvariable=self.status, wraplength=280, justify="left", bg=c.surface, fg=c.muted).pack(side="left")
        self.confirm_button = button(bar, "添加选中", self.confirm, "Primary", state="disabled")
        self.confirm_button.pack(side="right")
        button(bar, "取消", self.close).pack(side="right", padx=5)
        self.insert_folder("", root, str(root), True)
        self.expand(str(root))
        self.tree.item(str(root), open=True)
        self.tree.focus(str(root))
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _: self.close())
        self.grab_set()
        self.tree.focus_set()

    def insert_folder(self, parent, path, name, expandable):
        self.tree.insert(parent, "end", iid=str(path), text=name,
                         values=("已添加" if path in self.existing else "☐",))
        if expandable:
            self.tree.insert(str(path), "end", tags=("pending",))

    def expand(self, item):
        if not item:
            return
        children = self.tree.get_children(item)
        if not children or not self.tree.tag_has("pending", children[0]):
            return
        path = Path(item)
        try:
            if path.resolve(strict=True) != path:
                raise ValueError("目录位置已变化")
            folders = []
            unreadable = 0
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir():
                            info = entry.stat(follow_symlinks=False)
                            link = entry.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            folders.append((entry.name, not link))
                    except OSError:
                        unreadable += 1
        except (OSError, RuntimeError, ValueError) as exc:
            self.status.set(f"无法展开 {path.name or path} · {exc}")
            return
        self.tree.delete(children[0])
        for name, expandable in sorted(folders, key=lambda entry: entry[0].casefold()):
            self.insert_folder(item, path / name, name, expandable)
        if unreadable:
            self.status.set(f"有 {unreadable} 项无法读取。")

    def toggle(self, items):
        paths = [Path(i) for i in items if i and not self.tree.tag_has("pending", i) and Path(i) not in self.existing]
        check = any(p not in self.checked for p in paths)
        for path in paths:
            if check:
                self.checked.add(path)
            else:
                self.checked.discard(path)
            self.tree.set(str(path), "check", "☑" if check else "☐")
        count = len(self.checked)
        self.confirm_button.configure(text=f"添加选中（{count}）", state="normal" if count else "disabled")

    def click(self, event):
        if self.tree.identify_region(event.x, event.y) == "cell" and self.tree.identify_column(event.x) == "#1":
            self.toggle((self.tree.identify_row(event.y),))
            return "break"

    def toggle_selection(self, _event):
        self.toggle(self.tree.selection())
        return "break"

    def confirm(self):
        if not self.checked:
            return
        try:
            relative = {exclusion_path(self.root_path, p, True) for p in self.checked}
        except (OSError, RuntimeError, ValueError) as exc:
            self.status.set(str(exc))
            return
        self.add(sorted(relative))
        self.close()

    def close(self):
        self.destroy()
        if self.previous_grab is not None and self.previous_grab.winfo_exists():
            self.previous_grab.grab_set()
