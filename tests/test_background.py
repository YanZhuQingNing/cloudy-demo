import os
from pathlib import Path
import tempfile
import time
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from cloudy import autostart, gateway, service
from cloudy.archive import run_job
from cloudy.load import LoadGate, ScanDeferred
from cloudy.state import State, lock


class BackgroundTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "Games"
        self.root.mkdir()
        self.state = State(self.root.parent / "state")
        self.state.save_profile("local", "local", str(self.root.parent / "cloud"))

    def test_busy_then_idle_retries_the_same_due_task(self):
        path = self.root / "old.txt"
        path.write_text("old")
        os.utime(path, (1000000000, 1000000000))
        job = self.state.add_job(self.root, "local", policy="mtime", scheduled=True)
        self.state.set("defer_busy", 1)
        for cpu, disk in [(80, 12), (8, 91)]:
            with patch("cloudy.load.utilization", return_value=(cpu, disk)):
                self.assertTrue(service.tick(self.state)[0]["ok"])
            self.assertTrue(path.exists())
            self.assertAlmostEqual(self.state.job(job)["next_run"] - time.time(), 300, delta=3)
            self.assertEqual(service.tick(self.state), [])
            self.state.set_next_run(self.state.job(job), 0)
        with patch("cloudy.load.utilization", return_value=(3, 2)):
            self.assertTrue(service.tick(self.state)[0]["ok"])
        self.assertTrue(path.with_suffix(".txt.cloudy").is_file())
        self.assertEqual(len(self.state.rows("SELECT id FROM events WHERE action='deferred'")), 2)

    def test_independent_schedule_and_filters_on_two_due_tasks(self):
        docs = self.root.parent / "Documents"
        docs.mkdir()
        for root in (docs, self.root):
            (root / "save").mkdir()
            for p in (root / "old", root / "save" / "old"):
                p.write_bytes(b"cold")
                os.utime(p, (1000000000, 1000000000))
        a, b = [self.state.add_job(root, "local", policy="mtime") for root in (docs, self.root)]
        self.assertEqual(service.worker(self.state, once=True), [])
        with lock(self.state.home / "work.lock"):
            self.state.update_exclusions(a, add=["save"])
            self.state.update_exclusions(b, add=["save"])
            self.state.update_exclusions(b, remove=["save"])
            self.state.set_job_schedule(a, True)
        fresh = State(self.state.home)
        self.assertEqual([r["id"] for r in service.worker(fresh, once=True)], [a])
        self.assertTrue((docs / "old.cloudy").is_file())
        self.assertTrue((docs / "save" / "old").is_file())
        self.assertTrue((self.root / "old").is_file())
        self.assertEqual(run_job(fresh, b, preview=True)["candidates"], 2)
        self.assertTrue(fresh.job(a)["scheduled"])
        self.assertEqual(fresh.job(b)["exclusions"], [])
        self.state.set_job_schedule(a, False)
        self.state.set_job_schedule(b, True)
        self.assertEqual([r["id"] for r in service.tick(fresh)], [b])
        self.assertTrue((self.root / "save" / "old.cloudy").is_file())

    def test_worker_rechecks_pause_after_collecting_due_jobs(self):
        job = self.state.add_job(self.root, "local", scheduled=True)
        with patch.object(gateway, "ensure_for_job", side_effect=lambda *_: self.state.set_job_schedule(job, False)):
            self.assertEqual(service.tick(self.state), [])
        self.assertEqual(self.state.rows("SELECT id FROM transfers"), [])
        legacy, = self.state.rows("SELECT target,next_run FROM archive_jobs")
        self.assertIsNone(legacy["target"])
        self.assertGreater(legacy["next_run"], time.time())

    def test_migrates_old_tasks_once_and_preserves_due_and_filters(self):
        for flag in (None, "enabled", "autostart"):
            with self.subTest(flag=flag):
                state = State(self.root.parent / ("old-" + str(flag)))
                state.save_profile("local", "local", str(self.root.parent / "cloud"))
                job = state.add_job(self.root, "local", granularity="directory", scheduled=True, exclusions=["save"])
                state.set_next_run(state.job(job), 12345)
                with state.conn() as db:
                    db.execute("DELETE FROM settings WHERE name='task_schedule_migrated'")
                if flag:
                    state.set(flag, 1)
                migrated = State(state.home)
                config = migrated.job(job)
                self.assertEqual((config["scheduled"], config["target"], config["exclusions"], config["next_run"]),
                                 (bool(flag), "local", ["save"], 12345))
                migrated.set_job_schedule(job, not bool(flag))
                self.assertEqual(State(state.home).job(job)["scheduled"], not bool(flag))
                migrated.remove_job(job)
                self.assertEqual(migrated.rows("SELECT root FROM paused_jobs"), [])

    def test_defer_during_directory_walk_preserves_source(self):
        game = self.root / "Game"
        game.mkdir()
        file = game / "old"
        file.write_text("content")
        os.utime(file, (1000000000, 1000000000))
        self.state.add_job(self.root, "local", granularity="directory", scheduled=True)
        self.state.set("defer_busy", 1)
        with patch.object(LoadGate, "check", side_effect=[None, None, ScanDeferred("磁盘忙")]):
            service.tick(self.state)
        self.assertTrue(file.exists())
        self.assertFalse(list((self.root.parent / "cloud").iterdir()))
        self.assertEqual(self.state.rows("SELECT action FROM events")[0]["action"], "deferred")

    def test_default_skips_metrics_and_boot_resumes_existing_state(self):
        self.state.add_job(self.root, "local", policy="mtime", scheduled=True)
        self.state.set("enabled", 0)
        with patch("cloudy.load.utilization", side_effect=AssertionError), patch(
                "cloudy.service.time.sleep", side_effect=lambda _: self.state.set("enabled", 0)):
            service.worker(self.state, boot=True)
        self.assertEqual(self.state.rows("SELECT action FROM events"), [{"action": "schedule"}])

    def test_gateway_resumed_for_existing_local_openlist_mount_only(self):
        data = self.state.home / "gateway/data"
        data.mkdir(parents=True)
        (data / "config.json").write_text("{}")
        self.state.save_profile("quark", "quark", "http://127.0.0.1:5244/dav/quark")
        self.state.save_profile("external", "webdav", "https://example.org/dav")
        with patch.object(gateway, "launch") as launch:
            for target in ("external", "local", "quark"):
                gateway.ensure_for_job(self.state, {"target": target})
            launch.assert_called_once_with(self.state)

    def test_registration_failure_does_not_report_enabled(self):
        backend = "windows_task" if os.name == "nt" else "linux_task"
        with patch.object(autostart, backend, side_effect=RuntimeError("denied")):
            with self.assertRaisesRegex(RuntimeError, "denied"):
                autostart.configure(self.state, "on")
        self.assertNotEqual(self.state.setting("autostart"), "1")

    def test_systemd_arguments_and_boot_target(self):
        self.assertEqual(autostart.systemd_quote('A "%$"'), '"A \\"%%$$\\""')
        unit = autostart.unit_contents(self.state)
        self.assertIn('"--state" ', unit)
        self.assertIn('"worker" "--boot"', unit)
        self.assertIn("WantedBy=default.target", unit)

    def test_systemd_enables_and_disables_only_its_unit_and_rolls_back(self):
        path = self.state.home / "units" / (autostart.name(self.state) + ".service")
        enabled, linger, deny = False, False, True
        def run(*args):
            nonlocal enabled, linger
            if "is-enabled" in args:
                return CompletedProcess(args, 0 if enabled else 1, "enabled" if enabled else "disabled", "")
            if "show-user" in args:
                return CompletedProcess(args, 0, "yes" if linger else "no", "")
            if "enable-linger" in args:
                if deny:
                    return CompletedProcess(args, 1, "", "not authorized")
                linger = True
            if "enable" in args:
                enabled = True
            if "disable" in args:
                enabled = False
            return CompletedProcess(args, 0, "", "")
        with patch.object(autostart, "linux_command", side_effect=run), patch.object(os, "getuid", return_value=1000, create=True):
            with self.assertRaisesRegex(RuntimeError, "authorized"):
                autostart.systemd_task(self.state, "on", path)
            self.assertFalse(path.exists())
            self.assertFalse(enabled)
            deny = False
            self.assertTrue(autostart.systemd_task(self.state, "on", path))
            self.assertTrue(autostart.systemd_task(self.state, "status", path))
            self.assertFalse(autostart.systemd_task(self.state, "off", path))
            self.assertFalse(path.exists())
            self.assertTrue(linger)
