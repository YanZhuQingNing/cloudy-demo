import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cloudy.archive import restore, run_job
from cloudy.state import State
from cloudy.volumes import source_volume


class VolumeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.state = State(base / "state")
        self.root = base / "drive"
        self.root.mkdir()
        self.remote = base / "remote"
        self.state.save_profile("local", "local", str(self.remote))

    def job(self, granularity):
        with patch("cloudy.state.source_volume", return_value="fixture-volume"):
            return self.state.add_job(self.root, "local", policy="both", granularity=granularity)

    def test_real_system_root_rejected_but_subfolder_allowed(self):
        system = Path(os.environ["SystemRoot"]).anchor if os.name == "nt" else "/"
        with self.assertRaisesRegex(ValueError, "系统盘"):
            self.state.add_job(system, "local")
        self.assertIsNone(source_volume(self.root))

    def test_changed_or_unmounted_volume_stops_preview_and_execution(self):
        job = self.job("file")
        for actual in (None, "another-volume"):
            with patch("cloudy.archive.source_volume", return_value=actual):
                for preview in (True, False):
                    with self.assertRaisesRegex(ValueError, "已更换"):
                        run_job(self.state, job, preview)
        self.assertEqual(list(self.remote.iterdir()), [])

    def test_both_modes_preserve_reserved_entries_and_restore(self):
        reserved = "$RECYCLE.BIN" if os.name == "nt" else ".Trash-1000"
        for mode in ("file", "directory"):
            with self.subTest(mode=mode):
                game = self.root / "Game"
                private = self.root / reserved
                loose = self.root / "manual.pdf"
                loose.write_bytes(b"manual")
                os.utime(loose, (1000000000, 1000000000))
                protected = self.root / ".cloudy-hold-test"
                protected.write_bytes(b"reserved")
                os.utime(protected, (1000000000, 1000000000))
                for folder in (game, private):
                    folder.mkdir(exist_ok=True)
                    path = folder / "asset"
                    path.write_bytes(b"verified")
                    os.utime(path, (1000000000, 1000000000))
                job = self.job(mode)
                with patch("cloudy.archive.source_volume", return_value="fixture-volume"), \
                     patch("cloudy.archive.ensure_atime"), patch("cloudy.folders.ensure_atime"):
                    preview = run_job(self.state, job, True)
                    self.assertCountEqual(preview["files"], [str(game / "asset" if mode == "file" else game), str(loose)])
                    result = run_job(self.state, job)
                    self.assertEqual((result["archived"], result["errors"]), (2, []))
                self.assertTrue(protected.is_file())
                restore(self.state, str(loose) + ".cloudy")
                self.assertEqual(loose.read_bytes(), b"manual")
                marker = game / "asset.cloudy" if mode == "file" else self.root / "Game.cloudy"
                restore(self.state, marker)
                self.assertEqual((game / "asset").read_bytes(), b"verified")
                self.assertTrue((private / "asset").is_file())
                self.assertFalse(self.state.rows("SELECT * FROM all_jobs"))
                self.state.set_next_run(self.state.job(job), 12345)
                self.assertEqual(self.state.job(job)["next_run"], 12345)
                self.state.remove_job(job)
                self.assertFalse(self.state.jobs())
