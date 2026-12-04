import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from cloudy import service
from cloudy.state import State


class InterfacesTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        # Dispose Tk cycles on their owning thread before upload workers run.
        gc.collect()

    def test_batch_directory_checkbox_and_range_selection(self):
        import tkinter as tk
        from cloudy.directory_dialog import DirectoryDialog
        try:
            window = tk.Tk()
        except tk.TclError:
            self.skipTest("no graphical display")
        self.addCleanup(window.destroy)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            a, b, c = [root / name for name in ("一", "二", "三")]
            for path in (a, b, c):
                path.mkdir()
            (root / "ordinary.txt").touch()
            added = []
            window.update()
            chooser = DirectoryDialog(window, root, (), added.extend)
            tree = chooser.tree
            chooser.update()
            tree.see(str(a))
            chooser.update()
            self.assertFalse(tree.exists(str(root / "ordinary.txt")))
            x, y, w, h = tree.bbox(str(a), "check")
            tree.event_generate("<Button-1>", x=x + w // 2, y=y + h // 2)
            self.assertEqual(chooser.checked, {a})
            tree.selection_set(str(b), str(c))
            chooser.toggle_selection(None)
            self.assertEqual(chooser.checked, {a, b, c})
            chooser.toggle_selection(None)
            self.assertEqual(chooser.checked, {a})
            chooser.toggle_selection(None)
            chooser.confirm_button.invoke()
            self.assertCountEqual(added, [p.relative_to(root) for p in (a, b, c)])

    def test_cli_worker_and_gui_share_changes(self):
        import tkinter as tk
        from cloudy.gui import Console
        try:
            window = tk.Tk()
        except tk.TclError:
            self.skipTest("no graphical display")
        self.addCleanup(window.destroy)
        window.withdraw()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            state = State(base / "state")
            ui = Console(window, state)
            self.assertEqual(ui.page, "归档任务")
            def cli(*args):
                env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
                cmd = [sys.executable, "-m", "cloudy.cli", "--state", str(state.home), *map(str, args)]
                result = subprocess.run(cmd, cwd=Path(__file__).resolve().parents[1], env=env,
                                        capture_output=True, text=True, encoding="utf-8", timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)
            cli("target", "add", "demo", "local", base / "cloud")
            ui.show("存储目标")
            self.assertTrue(ui.tree.exists("demo"))
            source = base / "source"
            source.mkdir()
            file = source / "同步.txt"
            file.write_text("archive", encoding="utf-8")
            then = time.time() - 91 * 86400
            os.utime(file, (then, then))
            job = cli("job", "add", source, "demo", "--policy", "mtime")["id"]
            ui.show("归档任务")
            self.assertTrue(ui.tree.exists(str(job)))
            self.assertEqual(ui.tree.set(str(job), "运行间隔"), "每 7 天")
            self.assertEqual(ui.tree.set(str(job), "冷却期"), "30 天")
            marker = Path(str(file) + ".cloudy")
            try:
                self.assertFalse(cli("job", "schedule", job, "status")["scheduled"])
                cli("job", "schedule", job, "on")
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and file.exists():
                    time.sleep(.05)
                self.assertTrue(marker.is_file())
            finally:
                cli("schedule", "stop")
                deadline = time.monotonic() + 8
                while service.status(state)["running"] and time.monotonic() < deadline:
                    time.sleep(.1)
            ui.show("操作记录")
            self.assertTrue(any(ui.tree.item(i, "values")[1] == "已归档" for i in ui.tree.get_children()))
            ui.tree.selection_set(next(i for i in ui.tree.get_children() if ui.tree.item(i, "values")[1] == "已归档"))
            ui.event_restore()
            _, success, result = ui.results.get(timeout=10)
            self.assertTrue(success, result)
            self.assertEqual(cli("events")[0]["action"], "restore")
            self.assertEqual(file.read_text(encoding="utf-8"), "archive")
            ui.busy = False
            self.assertEqual(cli("job", "run", job)["archived"], 1)
            with patch("cloudy.gui.filedialog.askdirectory", return_value=str(source)):
                ui.pick_restore_tree()
            _, success, result = ui.results.get(timeout=10)
            self.assertTrue(success, result)
            self.assertEqual(result["restored"], 1)
            self.assertEqual(file.read_text(encoding="utf-8"), "archive")
            self.assertEqual(cli("restore", "--recursive", source)["found"], 0)

            from cloudy import transfers
            from cloudy.state import lock
            ui.show("传输列表")
            last = cli("transfer", "list")[0]
            self.assertEqual(ui.tree.item(str(last["id"]), "values")[2], "已完成")
            with self.assertRaises(transfers.Cancelled), lock(state.home / "work.lock"):
                with transfers.tracking(state, "preview", source, "demo") as active:
                    ui.refresh()
                    ui.tree.selection_set(str(active.id))
                    ui.cancel_transfer()
                    self.assertEqual(cli("transfer", "list")[0]["status"], "cancelling")
                    active.check(force=True)
            ui.refresh()
            self.assertEqual(ui.tree.item(str(active.id), "values")[2], "已中断")

            games = base / "Games"
            games.mkdir()
            cli("target", "add", "second", "local", base / "cloud2")
            ui.show("归档任务")
            ui.job_form()
            dialog = next(w for w in window.winfo_children() if isinstance(w, tk.Toplevel))
            def field(label):
                row = next(w.grid_info()["row"] for w in dialog.winfo_children()
                           if isinstance(w, tk.Label) and w.cget("text") == label)
                return dialog.grid_slaves(row=row, column=1)[0]
            field("源目录").insert(0, str(games))
            field("存储目标").listbox.selection_set(1)
            self.assertEqual(field("最大同时上传数").get(), "3")
            active = games / "常玩游戏"
            active.mkdir()
            nested = games / "资料" / "本地 存档"
            nested.mkdir(parents=True)
            from cloudy.directory_dialog import DirectoryDialog
            picker = field("跳过目录")
            if os.name == "nt":
                with patch("cloudy.windows_folders.pick_batch",
                           side_effect=[([active], True), ([nested, active], False)]) as choose:
                    picker.pick()
                self.assertEqual([c.args[2] for c in choose.call_args_list], [0, 1])
            else:
                picker.pick()
                chooser = next(w for w in picker.winfo_children() if isinstance(w, DirectoryDialog))
                chooser.toggle((str(active),))
                chooser.expand(str(nested.parent))
                chooser.toggle((str(nested),))
                chooser.confirm_button.invoke()
            self.assertCountEqual(picker.get(), [active, nested])
            self.assertEqual(dialog.grab_current(), dialog)
            rule = field("筛选规则")
            rule.set("仅修改时间超期")
            granularity = field("归档粒度")
            self.assertEqual(granularity.get(), "按文件")
            granularity.set("按一级子目录")
            granularity.event_generate("<<ComboboxSelected>>")
            self.assertTrue(rule.instate(["disabled"]))
            self.assertEqual(rule.get(), "访问和修改均超期")
            next(w for w in dialog.winfo_children() if w.winfo_class() == "TButton" and w.cget("text") == "保存").invoke()
            saved, = [j for j in cli("job", "list") if j["root"] == str(games)]
            self.assertEqual(saved["granularity"], "directory")
            self.assertEqual(saved["targets"], ["demo", "second"])
            self.assertCountEqual(saved["exclusions"], ["常玩游戏", "资料/本地 存档"])
            self.assertEqual((saved["days"], saved["minutes"]), (30, 10080))
            self.assertEqual(cli("job", "preview", saved["id"])["unit"], "item")
            self.assertEqual(ui.tree.set(saved["id"], "粒度"), "一级子目录")
            ui.tree.selection_set(saved["id"])
            ui.edit_delivery()
            dialog = next(w for w in window.winfo_children() if isinstance(w, tk.Toplevel))
            field("分块（MiB）").delete(0, "end")
            field("分块（MiB）").insert(0, "128")
            field("最大同时上传数").delete(0, "end")
            field("最大同时上传数").insert(0, "5")
            next(w for w in dialog.winfo_children() if w.winfo_class() == "TButton" and w.cget("text") == "保存").invoke()
            self.assertEqual(cli("job", "backup", saved["id"])["chunk_mib"], 128)
            self.assertEqual(cli("job", "backup", saved["id"])["max_uploads"], 5)
            self.assertEqual(cli("job", "backup", saved["id"], "--targets", "second", "--max-uploads", "1")["targets"], ["second"])
            ui.edit_exclusions()
            dialog = next(w for w in window.winfo_children() if isinstance(w, tk.Toplevel))
            picker = field("跳过目录")
            self.assertCountEqual(picker.get(), (active, nested))
            if os.name == "nt":
                with patch("cloudy.windows_folders.pick_batch", side_effect=[([games], True), None]):
                    picker.pick()
                with patch("cloudy.windows_folders.pick_batch", side_effect=[([games, base], False), None]), \
                     patch("cloudy.directory_dialog.messagebox.showerror") as error:
                    picker.pick()
                error.assert_called_once()
            else:
                picker.pick()
                chooser = next(w for w in picker.winfo_children() if isinstance(w, DirectoryDialog))
                self.assertEqual(chooser.tree.set(str(active), "check"), "已添加")
                chooser.toggle((str(active), str(games)))
                self.assertEqual(chooser.checked, {games})
                chooser.close()
            self.assertCountEqual(picker.get(), (active, nested))
            cli("job", "exclude", saved["id"], "--add", "另一个游戏", "--add", "临时目录")
            picker.listbox.selection_set(picker.get().index(active))
            picker.remove()
            next(w for w in dialog.winfo_children() if w.winfo_class() == "TButton" and w.cget("text") == "保存").invoke()
            self.assertCountEqual(cli("job", "exclude", saved["id"])["exclusions"], ["资料/本地 存档", "另一个游戏", "临时目录"])
            self.assertEqual(ui.tree.set(saved["id"], "排除数"), "3 项  ›")
            self.assertFalse(cli("job", "schedule", saved["id"], "status")["scheduled"])
            self.assertEqual(cli("job", "exclude", job)["exclusions"], [])
            ui.tree.selection_set(str(job))
            ui.selection_changed()
            self.assertIn(f"#{job}", ui.task_name.cget("text"))
            self.assertEqual(ui.schedule_button.cget("text"), "暂停自动调度")
            ui.schedule_button.invoke()
            self.assertFalse(cli("job", "schedule", job, "status")["scheduled"])
            self.assertEqual(len(cli("job", "exclude", saved["id"])["exclusions"]), 3)
            ui.show("设置")
            cli("busy", "on")
            ui.refresh()
            self.assertTrue(ui.busy_option.get())
            from tkinter import ttk
            next(b for b in ui.body.winfo_children() if isinstance(b, ttk.Checkbutton) and "CPU" in b.cget("text")).invoke()
            self.assertFalse(cli("busy", "status")["defer_busy"])
            for theme in ("night", "ocean", "forest"):
                cli("theme", theme)
                ui.refresh()
                self.assertEqual(ui.page, "设置")
                self.assertEqual(ui.theme, theme)
                self.assertEqual(window.cget("bg"), ui.colors.paper)
