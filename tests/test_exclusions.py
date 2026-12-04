import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from cloudy import folders
from cloudy.archive import restore, run_job
from cloudy.service import worker
from cloudy.state import State


class ExclusionsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "source"
        self.root.mkdir()
        self.state = State(self.base / "state")
        self.state.save_profile("disk", "local", str(self.base / "cloud"))

    def cold(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        old = time.time() - 60 * 86400
        os.utime(path, (old, old))
        return path

    def test_file_mode_prunes_only_selected_paths_including_future_directories(self):
        job = self.state.add_job(self.root, "disk", policy="mtime", scheduled=True,
                                 exclusions=[self.root / "游戏/save", "游戏/save", "future"])
        kept = [self.cold(name) for name in ("游戏/save/sub/hidden", "future/new")]
        eligible = [self.cold(name) for name in ("游戏/save2/public", "other/save/public", "loose")]
        fresh = State(self.state.home)
        self.assertCountEqual(fresh.job(job)["exclusions"], ["游戏/save", "future"])
        preview = run_job(fresh, job, True)
        self.assertCountEqual(preview["files"], list(map(str, eligible)))
        self.assertEqual(list((self.base / "cloud").iterdir()), [])
        self.assertTrue(worker(fresh, once=True)[0]["ok"])
        for p in kept:
            self.assertTrue(p.exists())
            self.assertFalse(Path(str(p) + ".cloudy").exists())
        for p in eligible:
            self.assertFalse(p.exists())
            restore(fresh, str(p) + ".cloudy")
            self.assertTrue(p.is_file())
        self.assertFalse(any("hidden" in p.name for p in (self.base / "cloud").iterdir()))

    def test_directory_mode_preserves_whole_unit_and_archives_other_units(self):
        for name in ("Game/levels/cold", "Game/save/slot", "GameTwo/data", "Manual.zip"):
            self.cold(name)
        job = self.state.add_job(self.root, "disk", granularity="directory", exclusions=["Game/save"])
        with patch("cloudy.folders.ensure_atime"), patch("cloudy.folders.snapshot", wraps=folders.snapshot) as snapshots:
            preview = run_job(self.state, job, True)
            self.assertCountEqual(preview["files"], [str(self.root / "GameTwo"), str(self.root / "Manual.zip")])
            self.assertIn(str(self.root / "Game/save"), preview["skipped"][0]["reason"])
            result = run_job(self.state, job)
            self.assertEqual((result["archived"], result["errors"]), (2, []))
            self.assertNotIn(self.root / "Game", [call.args[0] for call in snapshots.call_args_list])
        self.assertTrue((self.root / "Game/levels/cold").exists())
        self.assertTrue((self.root / "Game/save/slot").exists())

    def test_edit_existing_jobs_preserves_ids_schedule_and_legacy_protection(self):
        for mode, volume in [("file", None), ("directory", None), ("directory", "volume-id")]:
            with self.subTest(mode=mode, volume=volume), patch("cloudy.state.source_volume", return_value=volume):
                job = self.state.add_job(self.root, "disk", granularity=mode, scheduled=True)
                self.state.set_next_run(self.state.job(job), 123)
                self.state.update_exclusions(job, ["save"])
                config = self.state.job(job)
                self.assertEqual((config["target"], config["next_run"], config["volume"]), ("disk", 123, volume))
                legacy, = self.state.rows("SELECT * FROM scan_jobs")
                self.assertIsNone(legacy["target"])
                self.assertGreater(legacy["next_run"], time.time())
                with self.assertRaises(ValueError):
                    self.state.target(legacy["target"])
                self.state.set_next_run(config, 456)
                self.assertEqual(self.state.jobs()[0]["next_run"], 456)
                self.state.update_exclusions(job, remove=["save"])
                legacy, = self.state.rows("SELECT * FROM scan_jobs")
                self.assertEqual((legacy["id"], legacy["target"], legacy["next_run"]), (job, "disk", 456))
                self.state.update_exclusions(job, ["other"])
                self.state.remove_job(job)
                self.assertEqual(self.state.rows("SELECT * FROM job_filters"), [])

    def test_entire_root_and_atomic_validation(self):
        source = self.cold("old.txt")
        with self.assertRaises(ValueError):
            self.state.add_job(self.root, "disk", exclusions=["keep", "../other"])
        self.assertEqual(self.state.jobs(), [])
        job = self.state.add_job(self.root, "disk", policy="mtime", exclusions=["."])
        with self.assertRaises(ValueError):
            self.state.update_exclusions(job, ["valid", source], ["."])
        self.assertEqual(self.state.job(job)["exclusions"], ["."])
        with patch.object(self.state, "target", side_effect=AssertionError):
            self.assertEqual(run_job(self.state, job)["archived"], 0)
        self.assertTrue(source.exists())
        self.state.update_exclusions(job, remove=[self.root])
        self.assertEqual(run_job(self.state, job)["archived"], 1)
