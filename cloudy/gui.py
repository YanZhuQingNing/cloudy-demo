import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, font as tkfont, ttk
import webbrowser

from . import service
from . import transfers
from . import widgets
from . import widgets as messagebox
from .state import DEFAULT_COLD_DAYS, DEFAULT_MAX_UPLOADS, DEFAULT_SCAN_MINUTES, MAX_CHUNK_MIB, MAX_UPLOADS
from .directory_dialog import choose_directories
from .archive import restore, run_job
from .recovery import restore_tree
from .storage import KINDS
from .themes import DEFAULT_THEME, THEMES
from .artwork import PageHeader, blend, pixel_cloud


POLICIES = {"访问和修改均超期": "both", "仅修改时间超期": "mtime"}
GRANULARITIES = {"按文件": "file", "按一级子目录": "directory"}
TRANSFER_STATUS = {"running": "进行中", "cancelling": "中断中", "cancelled": "已中断",
                   "interrupted": "进程已退出", "failed": "有错误", "done": "已完成"}


def date_string(stamp):
    return time.strftime("%m-%d %H:%M", time.localtime(stamp))


def interval_label(minutes):
    if minutes % 1440 == 0:
        return "每天" if minutes == 1440 else f"每 {minutes // 1440} 天"
    if minutes % 60 == 0:
        return f"每 {minutes // 60} 小时"
    return f"每 {minutes} 分钟"


class DirectoryPicker(ttk.Frame):
    def __init__(self, parent, paths, source):
        super().__init__(parent)
        self.source = source
        self.paths = []
        self.columnconfigure(0, weight=1)
        c = widgets.palette(self)
        self.listbox = tk.Listbox(self, height=3, width=30, exportselection=False, selectmode="extended",
                                  bg=c.surface, fg=c.ink, relief="flat", highlightthickness=1, highlightbackground=c.soft)
        self.listbox.grid(row=0, column=0, rowspan=2, sticky="nsew")
        for path in paths:
            self.paths.append(Path(source()) / path)
            self.listbox.insert("end", path)
        widgets.button(self, "批量添加…", self.pick).grid(row=0, column=1, sticky="ew", padx=(6, 0))
        widgets.button(self, "移除", self.remove, "Quiet").grid(row=1, column=1, sticky="ew", padx=(6, 0))

    def get(self):
        return tuple(self.paths)

    def pick(self):
        root = self.source()
        if not root:
            messagebox.showinfo("跳过目录", "请先选择源目录。", parent=self)
            return
        try:
            root = Path(root).expanduser().resolve(strict=True)
            if not root.is_dir():
                raise ValueError("请选择有效的源目录。")
        except (OSError, RuntimeError, ValueError) as exc:
            messagebox.showerror("跳过目录", str(exc), parent=self)
            return

        def add(paths):
            for path in paths:
                if root / path not in self.paths:
                    self.paths.append(root / path)
                    self.listbox.insert("end", path.as_posix())

        choose_directories(self, root, self.paths, add)

    def remove(self):
        for index in reversed(self.listbox.curselection()):
            self.paths.pop(index)
            self.listbox.delete(index)


class TargetPicker(ttk.Frame):
    def __init__(self, parent, names, selected):
        super().__init__(parent)
        c = widgets.palette(self)
        self.names = list(dict.fromkeys([*selected, *names]))
        self.listbox = tk.Listbox(self, selectmode="multiple", exportselection=False,
                                  height=min(4, len(self.names)), bg=c.surface, fg=c.ink,
                                  selectbackground=c.selection, selectforeground=c.ink,
                                  relief="flat", highlightthickness=1, highlightbackground=c.soft)
        self.listbox.pack(side="left", fill="both", expand=True)
        if len(self.names) > 4:
            scroll = ttk.Scrollbar(self, command=self.listbox.yview)
            self.listbox.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
        for i, name in enumerate(self.names):
            self.listbox.insert("end", name)
            if name in selected:
                self.listbox.selection_set(i)

    def get(self):
        return [self.names[i] for i in self.listbox.curselection()]


class Console:
    def __init__(self, window, state):
        self.window, self.state = window, state
        self.results = queue.Queue()
        self.worker_feedback = queue.Queue()
        self.worker_starting = False
        self.busy = False
        self.page = ""
        self.rendered = None
        self.nav = {}
        self.font = "Microsoft YaHei UI" if os.name == "nt" else "sans-serif"
        families = set(tkfont.families(window))
        self.title_font = next((x for x in ("Noto Serif CJK SC", "Source Han Serif SC", "宋体", "SimSun", "Songti SC") if x in families), self.font)
        self.mono = next((x for x in ("IBM Plex Mono", "Cascadia Mono", "Consolas", "DejaVu Sans Mono") if x in families), "TkFixedFont")
        window.geometry("1060x672")
        window.minsize(800, 495)
        self.theme = ""
        self.build("归档任务")
        self.poll()

    def build(self, page):
        window = self.window
        if self.theme:
            self.shell.destroy()
        self.theme = self.state.setting("theme", DEFAULT_THEME)
        self.colors = THEMES.get(self.theme, THEMES[DEFAULT_THEME])
        c = self.colors
        window.title("Cloudy · 文件归档")
        window.configure(bg=self.colors.paper)
        window.option_add("*Background", c.paper)
        window.option_add("*Foreground", c.ink)
        window.option_add("*Text.background", c.surface)
        window.option_add("*selectBackground", c.selection)
        window.option_add("*selectForeground", c.ink)
        window.option_add("*Font", (self.font, 10))
        style = ttk.Style(window)
        style.theme_use("clam")
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("Treeview", background=c.surface, fieldbackground=c.surface, foreground=self.colors.ink,
                        rowheight=39, borderwidth=0, font=(self.font, 10))
        style.configure("Treeview.Heading", background=c.soft, foreground=self.colors.ink, relief="flat", padding=(9, 10))
        style.map("Treeview", background=[("selected", c.selection)], foreground=[("selected", self.colors.ink)])
        style.configure("TCombobox", padding=4, foreground=c.ink, fieldbackground=c.surface, background=c.soft)
        style.map("TCombobox", fieldbackground=[("readonly", c.surface), ("disabled", c.soft)],
                  foreground=[("readonly", c.ink), ("disabled", c.muted)])
        style.configure("TEntry", foreground=c.ink, fieldbackground=c.surface, insertcolor=c.ink)
        style.configure("TButton", background=c.soft, foreground=c.ink)
        style.configure("TCheckbutton", background=c.paper, foreground=c.ink)
        style.map("TCheckbutton", background=[("active", c.soft)])
        style.map("Treeview.Heading", background=[("active", c.selection)])
        widgets.install(window, c)
        self.shell = tk.Frame(window, bg=c.paper)
        self.shell.pack(fill="both", expand=True, padx=22, pady=(16, 10))
        line = blend(c.paper, c.ink, .20)
        top = tk.Frame(self.shell, bg=c.surface)
        top.pack(fill="x")
        mark = tk.Canvas(top, width=39, height=30, bg=c.surface, highlightthickness=0)
        mark.pack(side="left", padx=(16, 3), pady=10)
        pixel_cloud(mark, 1, 5, 3)
        tk.Label(top, text="Cloudy", font=("Georgia", 18, "bold italic"), bg=c.surface, fg=c.ink).pack(side="left", padx=(0, 22))
        self.nav_lines = {}
        for section in ("归档任务", "传输列表", "存储目标", "操作记录", "设置"):
            tab = tk.Frame(top, bg=c.surface)
            tab.pack(side="left", fill="y")
            btn = widgets.button(tab, section, lambda p=section: self.show(p), "Quiet")
            btn.pack(side="top", expand=True, padx=1)
            underline = tk.Frame(tab, height=2, bg=c.surface)
            underline.pack(side="bottom", fill="x")
            self.nav[section], self.nav_lines[section] = btn, underline
        restore_button = widgets.button(top, "恢复…", self.restore_options)
        restore_button.pack(side="right", padx=12)
        self.heading = PageHeader(self.shell, c, (self.title_font, 27), (self.font, 10))
        self.heading.pack(fill="x", pady=(12, 12))
        self.new_job_button = self.action(self.heading, "＋ 新建任务", self.job_form, True)
        window.bind("<Configure>", self.resize_header)
        self.bar = tk.Frame(self.shell, bg=c.paper)
        self.bar.pack(fill="x", pady=(0, 10))
        self.body = tk.Frame(self.shell, bg=c.surface, highlightthickness=1, highlightbackground=line)
        self.body.pack(fill="both", expand=True)
        footer = tk.Frame(self.shell, bg=c.paper)
        footer.pack(before=self.body, side="bottom", fill="x", pady=(10, 0))
        self.message = tk.StringVar(value="就绪")
        tk.Label(footer, textvariable=self.message, bg=c.paper, fg=c.muted, anchor="w").pack(side="left")
        self.sched = tk.StringVar()
        self.start_button = self.action(footer, "启动后台", self.start_worker)
        tk.Label(footer, textvariable=self.sched, bg=c.paper, fg=c.ink).pack(side="right")
        self.show(page)

    def action(self, parent, text, fn, primary=False):
        return widgets.button(parent, text, fn, "Primary" if primary else "Soft")

    def resize_header(self, event):
        if event.widget == self.window:
            height = 68 if event.height < 570 else 96
            if int(self.heading.cget("height")) != height:
                self.heading.configure(height=height)

    def show(self, page):
        self.page, self.rendered = page, None
        for p, b in self.nav.items():
            selected = page == p
            b.configure(style=widgets.button_style(b.master, "Primary" if selected else "Quiet"))
        for child in [*self.bar.winfo_children(), *self.body.winfo_children()]:
            child.destroy()
        self.new_job_button.place_forget()
        if page == "设置":
            self.bar.pack_forget()
            self.heading.show(page, "后台调度与界面偏好")
            self.settings_page()
            self.refresh()
            return
        if page == "归档任务":
            self.bar.pack_forget()
            self.new_job_button.place(relx=1, rely=.5, x=-12, anchor="e")
            actions = []
            columns = [("目录", 310), ("粒度", 84), ("目标", 88), ("冷却期", 56), ("依据", 67), ("运行间隔", 65),
                       ("下次执行", 126), ("排除数", 76), ("自动调度", 95)]
            self.jobs_by_id = {}
            self.active_transfers = []
            self.build_task_panel()
        elif page == "传输列表":
            actions = [("强制中断", self.cancel_transfer), ("详情", self.transfer_detail)]
            columns = [("编号", 45), ("操作", 50), ("状态", 70), ("阶段", 89),
                       ("已传输 ↑ / ↓ MiB", 134), ("当前文件或目录", 340)]
        elif page == "存储目标":
            actions = [("连接网盘", self.connect_form), ("已有目标", self.profile_form), ("测试读写", self.probe),
                       ("打开网关", self.launch_gateway)]
            columns = [("名称", 100), ("类型", 95), ("地址", 350), ("用户", 85)]
        else:
            actions = [("从记录恢复", self.event_restore)]
            columns = [("时间", 95), ("操作", 65), ("文件或目录", 310), ("结果", 140)]
        if page != "归档任务":
            self.bar.pack(before=self.body, fill="x", pady=(0, 10))
        self.item_actions = []
        for i, (label, fn) in enumerate(actions):
            button = self.action(self.bar, label, fn, i == 0)
            button.pack(side="left", padx=(0, 6))
            if label in ("预览", "立即归档", "跳过目录", "移除任务", "从记录恢复", "测试读写", "强制中断", "详情"):
                self.item_actions.append(button)
        self.tree = ttk.Treeview(self.body, columns=[c[0] for c in columns], show="headings", selectmode="browse")
        for label, w in columns:
            self.tree.heading(label, text=label, anchor="w")
            self.tree.column(label, width=w, minwidth=45, anchor="w")
        if page == "归档任务":
            self.tree.configure(displaycolumns=("目录", "目标", "自动调度", "下次执行", "排除数"), height=5)
            self.tree.heading("目录", text="扫描目录")
            self.tree.heading("排除数", text="跳过目录")
            self.tree.bind("<ButtonRelease-1>", self.task_cell)
        scroll = ttk.Scrollbar(self.body, command=self.tree.yview)
        def scroll_range(first, last):
            scroll.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                scroll.pack_forget()
            elif not scroll.winfo_manager():
                scroll.pack(before=self.tree, side="right", fill="y")
        self.tree.config(yscrollcommand=scroll_range)
        self.tree.pack(side="left", expand=True, fill="both")
        self.tree.tag_configure("alternate", background=blend(self.colors.surface, self.colors.paper, .52))
        self.tree.tag_configure("paused", foreground=self.colors.muted)
        self.tree.bind("<<TreeviewSelect>>", self.selection_changed)
        self.empty = tk.Frame(self.tree, bg=self.colors.surface)
        self.empty_title = tk.Label(self.empty, font=(self.title_font, 18, "bold"), bg=self.colors.surface, fg=self.colors.ink)
        self.empty_title.pack()
        self.empty_hint = tk.Label(self.empty, bg=self.colors.surface, fg=self.colors.muted)
        self.empty_hint.pack(pady=(6, 0))
        self.refresh()

    def build_task_panel(self):
        c = self.colors
        tint = blend(c.surface, c.selection, .20)
        self.task_panel = tk.Frame(self.body, bg=tint)
        tk.Frame(self.task_panel, height=1, bg=blend(c.soft, c.accent, .18)).pack(fill="x")
        inner = tk.Frame(self.task_panel, bg=tint)
        inner.pack(fill="x", padx=16, pady=(10, 12))
        inner.columnconfigure(0, weight=1)
        self.task_name = tk.Label(inner, anchor="w", bg=tint, fg=c.ink, font=(self.font, 13, "bold"))
        self.task_name.grid(row=0, column=0, sticky="ew")
        self.task_rule = tk.Label(inner, anchor="w", bg=tint, fg=c.muted, font=(self.font, 9))
        self.task_rule.grid(row=1, column=0, sticky="ew")
        self.action(inner, "备份设置", self.edit_delivery).grid(row=0, column=1, rowspan=2, sticky="e")
        self.schedule_button = self.action(inner, "", self.toggle, True)
        self.schedule_button.grid(row=0, column=2, rowspan=2, sticky="e", padx=(8, 0))
        bottom = tk.Frame(inner, bg=tint)
        bottom.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        self.exclusions_button = self.action(bottom, "", self.edit_exclusions)
        self.exclusions_button.pack(side="left", padx=(0, 8))
        for label, fn in (("预览", lambda: self.run(True)), ("立即归档", lambda: self.run(False)), ("移除任务", self.remove)):
            btn = self.action(bottom, label, fn)
            if label == "移除任务":
                btn.configure(style=widgets.button_style(bottom, "Quiet"))
            btn.pack(side="right" if label == "移除任务" else "left", padx=(0, 5))
        self.restore_button = widgets.button(bottom, "恢复…", self.restore_task_options)
        self.restore_button.pack(side="left", padx=(0,5))
        self.stop_button = widgets.button(bottom, "立即终止", self.stop_task, "Stop")
        self.stop_button.pack(side="left", padx=(0,5))
        self.exclusion_summary = tk.Label(bottom, width=1, bg=tint, fg=c.muted, anchor="w", font=(self.font, 9))
        self.exclusion_summary.pack(side="left", fill="x", expand=True, padx=7)

    def task_cell(self, event):
        tree = self.tree
        if tree.identify_region(event.x, event.y) != "cell":
            return
        key = tree.identify_row(event.y)
        if not key or key not in self.jobs_by_id:
            return
        column = tree.column(tree.identify_column(event.x), "id")
        if column in ("自动调度", "排除数"):
            tree.selection_set(key)
            self.selection_changed()
            if column == "自动调度":
                self.toggle()
            else:
                self.edit_exclusions()

    def selection_changed(self, _event=None):
        if self.page == "设置" or not self.tree.winfo_exists() or (_event and _event.widget != self.tree):
            return
        if self.page == "归档任务":
            selected = self.tree.selection()
            job = self.jobs_by_id.get(selected[0]) if selected else None
            if job is None:
                self.task_panel.pack_forget()
                return
            if not self.task_panel.winfo_manager():
                self.task_panel.pack(before=self.tree, side="bottom", fill="x")
            self.task_name.configure(text=f"{Path(job['root']).name or job['root']}   ·   #{job['id']}")
            rule = "未读且未修改" if job["policy"] == "both" else "未修改"
            mode = "按一级子目录" if job["granularity"] == "directory" else "按文件"
            summary = (f"{mode}  ·  {interval_label(job['minutes'])}扫描  ·  {job['days']} 天{rule}"
                       f"  ·  {job['chunk']} MiB/块  ·  每盘最多 {job['max_uploads']} 路上传")
            self.schedule_button.configure(text="暂停自动调度" if job["scheduled"] else "开启自动调度",
                                           style=widgets.button_style(self.schedule_button.master, "Soft" if job["scheduled"] else "Primary"))
            active = next((r for r in self.active_transfers if transfers.belongs_to(r, job)), None)
            self.task_rule.configure(text=f"{summary}  ·  当前{active['phase']}" if active else summary)
            self.stop_button.configure(text="正在终止…" if active and active["status"] == "cancelling" else "立即终止",
                                       state="normal" if active and active["status"] == "running" else "disabled")
            self.exclusions_button.configure(text=f"管理跳过目录（{len(job['exclusions'])}）")
            paths = job["exclusions"]
            self.exclusion_summary.configure(text="  ·  ".join(paths[:3]) + ("  …" if len(paths) > 3 else ""))
            return
        for button in self.item_actions:
            selected = self.tree.selection()
            enabled = bool(selected)
            if enabled and button.cget("text") == "强制中断":
                enabled = self.tree.item(selected[0], "values")[2] == "进行中"
            button.configure(state="normal" if enabled else "disabled")

    def refresh(self):
        if self.state.setting("theme", DEFAULT_THEME) != self.theme:
            self.build(self.page)
            return
        running = service.status(self.state)["running"]
        self.sched.set("● 后台运行中" if running else "○ 后台未启动")
        if running or self.page != "归档任务":
            self.start_button.pack_forget()
        if self.page == "设置":
            self.boot_option.set(self.state.setting("autostart") == "1")
            self.busy_option.set(self.state.setting("defer_busy") == "1")
            return
        if self.page == "归档任务":
            jobs = self.state.jobs()
            self.active_transfers = transfers.active_jobs(self.state)
            self.jobs_by_id = {str(j["id"]): j for j in jobs}
            rows = [(str(j["id"]), (j["root"], "一级子目录" if j["granularity"] == "directory" else "文件", "、".join(j["targets"]), f"{j['days']} 天", "读与写" if j["policy"] == "both" else "修改",
                                    interval_label(j["minutes"]), (date_string(j["next_run"]) if running else "等待后台") if j["scheduled"] else "—",
                                    f"{len(j['exclusions'])} 项  ›", "● 已开启" if j["scheduled"] else "○ 已暂停")) for j in jobs]
            title = "还没有归档任务"
            hint = "点击「新建任务」，选择要扫描的目录和网盘。"
            enabled = sum(j["scheduled"] for j in jobs)
            detail = f"{len(jobs)} 个任务    /    {enabled} 个已开启自动调度"
            if enabled and not running and not self.worker_starting:
                self.start_button.pack(side="right", padx=8)
            else:
                self.start_button.pack_forget()
        elif self.page == "传输列表":
            records = transfers.history(self.state)
            self.transfer_rows = {str(r["id"]): r for r in records}
            directions = {"archive": "归档", "preview": "预览", "restore": "恢复"}
            rows = [(str(r["id"]), (r["id"], directions[r["operation"]], TRANSFER_STATUS[r["status"]], r["phase"],
                                    f"{r['uploaded']/1048576:.2f} / {r['downloaded']/1048576:.2f}", r["item"])) for r in records]
            title, hint = "暂无传输", "运行归档、预览或恢复后，可在这里查看进度。"
            detail = f"进行中 {sum(r['status'] in ('running','cancelling') for r in records)} · 最近 {len(rows)} 条"
        elif self.page == "存储目标":
            rows = [(p["name"], (p["name"], KINDS[p["kind"]], p["endpoint"], p["user"])) for p in self.state.profiles()]
            title, hint = "还没有存储目标", "点击「连接网盘」接入百度或夸克，也可以添加已有目标。"
            detail = f"{len(rows)} 个已配置目标"
        else:
            events = self.state.rows("SELECT * FROM events ORDER BY id DESC LIMIT 150")
            labels = {"archive": "已归档", "restore": "已恢复", "schedule": "调度", "deferred": "已延后", "error": "失败", "cancelled": "已中断"}
            rows = [(str(e["id"]), (date_string(e["stamp"]), labels.get(e["action"], e["action"]), e["path"], e["detail"])) for e in events]
            title, hint = "暂无操作记录", "归档、恢复和自动调度的结果会显示在这里。"
            detail = f"最近 {len(rows)} 条记录"
        self.heading.show(self.page, detail)
        if self.rendered != rows:
            selected = self.tree.selection()
            self.tree.delete(*self.tree.get_children())
            for index, (key, values) in enumerate(rows):
                tags = ["alternate"] if index % 2 else []
                if self.page == "归档任务" and not self.jobs_by_id[key]["scheduled"]:
                    tags.append("paused")
                self.tree.insert("", "end", iid=key, values=values, tags=tags)
            if selected and self.tree.exists(selected[0]):
                self.tree.selection_set(selected[0])
            elif self.page == "归档任务" and rows:
                self.tree.selection_set(rows[0][0])
            self.rendered = rows
            self.selection_changed()
        if rows:
            self.empty.place_forget()
            if self.page == "归档任务":
                self.selection_changed()  # An edit can keep the same count but change the displayed paths.
        else:
            self.empty_title.configure(text=title)
            self.empty_hint.configure(text=hint)
            self.empty.place(relx=.5, rely=.55, anchor="center")

    def settings_page(self):
        from .autostart import configure
        self.boot_option = tk.BooleanVar()
        self.busy_option = tk.BooleanVar()
        try:
            configure(self.state, "status")
        except (OSError, RuntimeError) as exc:
            self.message.set(str(exc))
        c = self.colors
        style = ttk.Style(self.body)
        style.configure("Preference.TCheckbutton", background=c.surface, foreground=c.ink, font=(self.font, 11))
        style.map("Preference.TCheckbutton", background=[("active", c.soft)])
        for title, explanation, variable, callback in (
            ("开机自启后台调度", "重启后按已保存的间隔继续扫描。", self.boot_option, self.change_autostart),
            ("CPU 或硬盘繁忙时延后自动扫描", "利用率达到 80% 时暂停，5 分钟后重新检查。", self.busy_option,
             lambda: self.state.set("defer_busy", int(self.busy_option.get()))),
        ):
            ttk.Checkbutton(self.body, text=title, variable=variable, command=callback,
                            style="Preference.TCheckbutton").pack(anchor="w", padx=24, pady=(14, 0))
            tk.Label(self.body, text=explanation, fg=c.muted, bg=c.surface).pack(anchor="w", padx=46)
        tk.Frame(self.body, height=1, bg=c.soft).pack(fill="x", padx=24, pady=(16, 10))
        tk.Label(self.body, text="界面颜色", bg=c.surface, fg=c.ink,
                 font=(self.font, 11, "bold")).pack(anchor="w", padx=24)
        swatches = tk.Frame(self.body, bg=c.surface)
        swatches.pack(anchor="w", padx=24, pady=(8, 14))
        for key, palette in THEMES.items():
            sample = tk.PhotoImage(master=self.window, width=30, height=16)
            sample.put(palette.paper, to=(0, 0, 30, 16))
            sample.put(palette.accent, to=(2, 2, 12, 14))
            sample.put(palette.ink, to=(14, 2, 23, 14))
            sample.put(palette.selection, to=(25, 2, 29, 14))
            button = widgets.button(swatches, palette.label, lambda theme=key: self.select_theme(theme),
                                    "Primary" if key == self.theme else "Soft", image=sample, compound="left")
            button.image = sample
            button.pack(side="left", padx=(0, 6))

    def select_theme(self, theme):
        self.state.set("theme", theme)
        self.refresh()

    def change_autostart(self):
        from .autostart import configure
        enable = self.boot_option.get()
        password = None
        if enable and os.name == "nt":
            password = widgets.askstring("注册开机任务", "请输入当前 Windows 账户的登录密码（非 PIN）。"
                                              "\n系统任务计划程序将以此账户在开机时启动调度。", show="*", parent=self.window)
            if not password:
                self.refresh()
                return
        self.background("更新开机自启", lambda: configure(self.state, "on" if enable else "off", password))

    def selected(self):
        rows = self.tree.selection()
        if not rows:
            self.message.set("请先选择列表中的一项")
        return rows[0] if rows else None

    def cancel_transfer(self):
        key = self.selected()
        if key:
            status = transfers.cancel(self.state, int(key))
            self.message.set("已请求中断" if status == "cancelling" else TRANSFER_STATUS[status])
            self.refresh()

    def stop_task(self):
        job = self.jobs_by_id.get(self.selected())
        if not job:
            return
        row = next((r for r in self.active_transfers if transfers.belongs_to(r, job)), None)
        if row:
            stopped = transfers.cancel_job(self.state, job["id"], row["id"])
            self.message.set("正在安全终止此任务…" if stopped["status"] == "cancelling" else "本次操作已结束")
            self.refresh()

    def restore_task_options(self):
        job = self.jobs_by_id.get(self.selected())
        if job:
            self.restore_options(job)

    def restore_options(self, job=None):
        title = f"恢复任务 #{job['id']}" if job else "恢复归档"
        note = f"{job['root']}\n可恢复一个标记，或递归恢复此目录中的所有标记。" if job else "选择一个恢复标记，或递归恢复文件夹中的所有标记。"
        choice = widgets.prompt(title, note, [("恢复整个任务" if job else "选择文件夹…", "tree"),
                                               ("选择标记…", "marker"), ("取消", None)], self.window)
        if choice == "marker":
            self.pick_restore(job)
        elif choice == "tree":
            if job:
                self.background("恢复此任务", lambda: restore_tree(self.state, job["root"], job["id"]))
            else:
                self.pick_restore_tree()

    def transfer_detail(self):
        r = self.transfer_rows.get(self.selected())
        if r:
            lines = [r["path"], f"目标  {r['target']}", f"当前项  {r['item']}",
                     f"上传 {r['uploaded']:,} 字节，下载及回读 {r['downloaded']:,} 字节",
                     TRANSFER_STATUS[r["status"]], r["detail"]]
            messagebox.showinfo("传输详情", "\n".join(line for line in lines if line))

    def background(self, title, fn):
        if self.busy:
            self.message.set("请等待当前操作完成")
            return
        self.busy = True
        self.message.set(title + "…")
        def work():
            try:
                self.results.put((title, True, fn()))
            except transfers.Cancelled:
                self.results.put((title, None, None))
            except Exception as exc:
                self.results.put((title, False, str(exc)))
        threading.Thread(target=work, daemon=False).start()

    def poll(self):
        while not self.worker_feedback.empty():
            error = self.worker_feedback.get_nowait()
            self.worker_starting = False
            if error:
                messagebox.showerror("后台启动失败", error, parent=self.window)
        while not self.results.empty():
            title, ok, result = self.results.get_nowait()
            self.busy = False
            if ok is None:
                self.message.set(title + "已中断")
                continue
            self.message.set(title + ("完成" if ok else "失败"))
            if not ok:
                messagebox.showerror(title, result)
            elif isinstance(result, dict) and "restored" in result and "found" in result:
                issues = result["errors"] + result["warnings"]
                summary = f"发现 {result['found']} 个标记，已恢复 {result['restored']} 项。"
                self.message.set(summary)
                if issues:
                    self.show("操作记录")
                    messagebox.showwarning(title, summary + "\n\n" + "\n".join(issues[:5]))
                else:
                    messagebox.showinfo(title, summary)
            elif isinstance(result, dict) and "candidates" in result:
                self.report(title, result)
            elif isinstance(result, str):
                messagebox.showinfo(title, result)
        self.refresh()
        self.window.after(900, self.poll)

    def report(self, title, result):
        d = widgets.dialog(self.window, title)
        d.title(title)
        d.geometry("680x360")
        unit = "项" if result.get("unit") == "item" else "个文件"
        tk.Label(d, text=f"符合条件 {result['candidates']} {unit}  ·  已归档 {result['archived']} {unit}  ·  失败 {len(result['errors'])} 项",
                 bg=self.colors.surface, fg=self.colors.ink, font=(self.font, 12, "bold")).pack(anchor="w", padx=18, pady=15)
        widgets.button(d, "完成", d.destroy, "Primary").pack(side="bottom", anchor="e", padx=15, pady=8)
        box = tk.Text(d, wrap="word", padx=12, pady=8, relief="flat", bd=0, bg=self.colors.paper, fg=self.colors.ink)
        box.pack(expand=True, fill="both")
        skipped = [f"跳过 {s['directory']} · {s['reason']}" for s in result.get("skipped", [])]
        box.insert("1.0", "\n".join(result["errors"] + result["files"] + skipped) or "操作记录已更新。")
        box.config(state="disabled")

    def run(self, preview):
        selected = self.selected()
        if selected and (preview or messagebox.askyesno("立即归档", "远端回读校验成功后，原件将替换为 .cloudy 标记。继续？")):
            self.background("预览" if preview else "归档", lambda: run_job(self.state, selected, preview))

    def toggle(self):
        selected = self.tree.selection()
        job = self.jobs_by_id.get(selected[0]) if selected else None
        if job is None:
            return
        enabled = not job["scheduled"]
        if enabled and not messagebox.askyesno("开启此任务的自动调度",
                f"{job['root']}\n\n{interval_label(job['minutes'])}扫描。任务已到期时会立即归档。", parent=self.window):
            return
        try:
            self.state.set_job_schedule(job["id"], enabled, expected_root=job["root"])
        except (OSError, ValueError) as exc:
            messagebox.showerror("更新任务调度", str(exc), parent=self.window)
        else:
            if enabled:
                self.start_worker(job["id"])
            self.message.set(f"{job['root']} · 自动调度已{'开启' if enabled else '暂停'}")
        self.refresh()

    def start_worker(self, job_id=None):
        if self.worker_starting:
            return
        self.worker_starting = True
        def work():
            try:
                if job_id is None:
                    service.start(self.state)
                else:
                    service.start_for_job(self.state, job_id)
            except Exception as exc:
                self.worker_feedback.put(str(exc))
            else:
                self.worker_feedback.put(None)
        threading.Thread(target=work, daemon=False).start()

    def probe(self):
        selected = self.selected()
        if selected:
            def check():
                remote = self.state.target(selected)
                try:
                    return remote.probe()
                finally:
                    remote.close()
            self.background("测试网盘读写", check)

    def launch_gateway(self):
        from .gateway import launch
        def open_gateway():
            webbrowser.open(launch(self.state))
        self.background("准备 OpenList 网关", open_gateway)

    def remove(self):
        job = self.jobs_by_id.get(self.selected())
        if job and messagebox.askyesno("移除任务", f"移除任务 #{job['id']}？\n{job['root']}\n\n已有标记仍可恢复。", parent=self.window):
            self.background("移除任务", lambda: self.state.remove_job(job["id"], expected_root=job["root"]))

    def pick_restore(self, job=None):
        options = {"initialdir": job["root"]} if job else {}
        src = filedialog.askopenfilename(parent=self.window, title="选择恢复标记", filetypes=[("Cloudy 恢复标记", "*.cloudy")], **options)
        if src:
            self.background("恢复", lambda: restore(self.state, src, job["id"] if job else None))

    def pick_restore_tree(self):
        src = filedialog.askdirectory(parent=self.window, title="选择要递归恢复的文件夹", mustexist=True)
        if src:
            self.background("递归恢复", lambda: restore_tree(self.state, src))

    def event_restore(self):
        selected = self.selected()
        if selected:
            _, action, path, _ = self.tree.item(selected, "values")
            if action == "已归档" and Path(path).is_file():
                self.background("恢复", lambda: restore(self.state, path))
            else:
                self.message.set("请选择仍有标记文件的归档记录")

    def form(self, title, fields, submit, note="", change=None, source_root=None):
        d = widgets.dialog(self.window, title)
        d.title(title)
        d.transient(self.window)
        d.grab_set()
        d.columnconfigure(1, weight=1)
        d.configure(bg=self.colors.surface)
        values, controls = {}, {}
        tk.Label(d, text=title, font=(self.title_font, 17), bg=self.colors.surface,
                 fg=self.colors.ink).grid(row=0, columnspan=3, sticky="w", padx=16, pady=(14, 4))
        if note:
            tk.Label(d, text=note, wraplength=450, justify="left", anchor="w", bg=self.colors.surface,
                     fg=self.colors.muted).grid(row=1, columnspan=3, sticky="w", padx=16, pady=(0, 9))
        for i, (label, default, kind) in enumerate(fields, 2):
            tk.Label(d, text=label, bg=self.colors.surface, fg=self.colors.ink).grid(row=i, column=0, sticky="w", padx=14, pady=5)
            if kind == "directories":
                widget = DirectoryPicker(d, default, lambda: values["源目录"].get() if "源目录" in values else source_root)
                values[label] = widget
            elif kind == "targets":
                widget = TargetPicker(d, [p["name"] for p in self.state.profiles()], default)
                values[label] = widget
            else:
                var = values[label] = tk.StringVar(value=default)
                if isinstance(kind, list):
                    widget = ttk.Combobox(d, textvariable=var, values=kind, state="readonly", width=36)
                    if change:
                        widget.bind("<<ComboboxSelected>>", lambda e: change(values, controls))
                else:
                    widget = ttk.Entry(d, textvariable=var, width=39, show="*" if kind == "password" else "")
            controls[label] = widget
            widget.grid(row=i, column=1, padx=(0, 12), pady=5, sticky="ew")
            if kind == "folder":
                def pick(v=var):
                    folder = filedialog.askdirectory(parent=d)
                    if folder:
                        v.set(folder)
                widgets.button(d, "浏览…", pick).grid(row=i, column=2, padx=(0, 10))
        def save():
            try:
                created = submit({k: v.get() for k, v in values.items()})
            except Exception as exc:
                messagebox.showerror(title, str(exc), parent=d)
                return
            d.destroy()
            self.refresh()
            if created is not None and self.page == "归档任务" and self.tree.exists(str(created)):
                self.tree.selection_set(str(created))
                self.tree.see(str(created))
        self.action(d, "保存", save, True).grid(row=len(fields)+2, column=1, sticky="e", padx=12, pady=14)
        widgets.button(d, "取消", d.destroy, "Quiet").grid(row=len(fields)+2, column=0, sticky="w", padx=12, pady=14)
        d.bind("<Escape>", lambda _: d.destroy())

    def profile_form(self):
        endpoints = {"夸克网盘": "http://127.0.0.1:5244/dav/quark", "百度网盘": "http://127.0.0.1:5244/dav/baidu",
                     "其他 WebDAV": "https://", "本地演示": ""}
        def changed(v, _widgets):
            label = v["目标类型"].get()
            if v["地址"].get() in endpoints.values():
                v["地址"].set(endpoints[label])
        def save(v):
            kind = next(k for k, label in KINDS.items() if label == v["目标类型"])
            self.state.save_profile(v["名称"], kind, v["地址"], v["WebDAV 用户"], v["WebDAV 密码"])
        self.form("添加存储目标", [("目标类型", "夸克网盘", list(KINDS.values())), ("名称", "", None),
                   ("地址", endpoints["夸克网盘"], None), ("WebDAV 用户", "", None), ("WebDAV 密码", "", "password")],
                  save, "百度和夸克使用已挂载的 OpenList 目录。填写 OpenList 用户凭据；本地演示仅填写文件夹路径。", changed)

    def connect_form(self):
        from .gateway import connect
        def save(v):
            kind = "baidu" if v["网盘"] == "百度网盘" else "quark"
            self.background("连接并测试网盘", lambda: connect(self.state, v["名称"], kind, v["管理员"],
                            v["管理员密码"], v["网盘授权"], v["远端目录"], v["双重验证码"]))
        self.form("连接个人网盘", [("网盘", "夸克网盘", ["夸克网盘", "百度网盘"]), ("名称", "", None),
                  ("管理员", "admin", None), ("管理员密码", "", "password"), ("双重验证码", "", "password"),
                  ("网盘授权", "", "password"), ("远端目录", "", None)], save,
                  "首次使用请先点「打开网关」设置本机管理员。夸克填写 Cookie 和文件夹 ID；百度填写 OpenList 授权的 refresh token 和目录路径。目录留空使用云盘根目录。")

    def edit_exclusions(self):
        selected = self.selected()
        if not selected:
            return
        job = self.state.job(selected)
        original = {Path(job["root"]) / p for p in job["exclusions"]}
        def save(values):
            updated = set(values["跳过目录"])
            self.state.update_exclusions(selected, updated - original, original - updated, expected_root=job["root"])
        note = f"任务 #{job['id']}  ·  {job['root']}"
        if job["granularity"] == "directory":
            note += "\n包含跳过路径的一级子目录会整体保留。"
        note += "\n保存后从此任务的下一次扫描生效。"
        self.form(f"跳过目录 · 任务 #{job['id']}", [("跳过目录", job["exclusions"], "directories")], save, note,
                  source_root=job["root"])

    def edit_delivery(self):
        job = self.jobs_by_id.get(self.selected())
        if job:
            def save(v):
                self.state.set_delivery(job["id"], v["存储目标"], int(v["分块（MiB）"]), job["root"],
                                        max_uploads=int(v["最大同时上传数"]))
            self.form(f"备份设置 · 任务 #{job['id']}", [("存储目标", job["targets"], "targets"),
                      ("分块（MiB）", str(job["chunk"]), None),
                      ("最大同时上传数", str(job["max_uploads"]), None)], save,
                      f"点选一个或多个目标，每个目标保存完整副本。分块范围 1–{MAX_CHUNK_MIB} MiB。每个网盘的同时上传数可设为 1–{MAX_UPLOADS}，下一轮扫描生效。")

    def job_form(self):
        targets = [p["name"] for p in self.state.profiles()]
        if not targets:
            self.show("存储目标")
            self.profile_form()
            return
        def save(v):
            enabled = v["自动调度"] == "开启"
            job_id = self.state.add_job(v["源目录"], v["存储目标"], int(v["冷却天数"]), POLICIES[v["筛选规则"]],
                                       int(v["间隔（分钟）"]), int(v["分块（MiB）"]), GRANULARITIES[v["归档粒度"]],
                                       v["跳过目录"], scheduled=enabled, max_uploads=int(v["最大同时上传数"]))
            if enabled:
                self.start_worker(job_id)
            return job_id
        def changed(v, widgets):
            directory = v["归档粒度"].get() == "按一级子目录"
            if directory:
                v["筛选规则"].set("访问和修改均超期")
            widgets["筛选规则"].configure(state="disabled" if directory else "readonly")
        self.form("新建归档任务", [("源目录", "", "folder"), ("存储目标", targets[:1], "targets"), ("冷却天数", str(DEFAULT_COLD_DAYS), None),
                  ("归档粒度", "按文件", list(GRANULARITIES)), ("筛选规则", next(iter(POLICIES)), list(POLICIES)),
                  ("间隔（分钟）", str(DEFAULT_SCAN_MINUTES), None), ("分块（MiB）", "4", None),
                  ("最大同时上传数", str(DEFAULT_MAX_UPLOADS), None),
                  ("自动调度", "暂停", ["暂停", "开启"]), ("跳过目录", (), "directories")], save,
                  f"点选一个或多个存储目标。全部副本校验通过后释放本地原件。分块范围 1–{MAX_CHUNK_MIB} MiB，每个网盘可同时上传 1–{MAX_UPLOADS} 个对象。", changed)


def gui(state):
    root = tk.Tk()
    Console(root, state)
    root.mainloop()
