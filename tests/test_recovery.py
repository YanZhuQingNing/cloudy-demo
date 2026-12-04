import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from cloudy import recovery, transfers
from cloudy.archive import run_job
from cloudy.state import State


class RecursiveRecoveryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.state = State(self.base / "state")
        self.root = self.base / "docs"
        self.root.mkdir()
        self.state.save_profile("a", "local", str(self.base / "cloud-a"))

    def cold(self, path):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(path.name.encode())
        old = time.time() - 45 * 86400
        os.utime(path, (old, old))
        return path

    def archive_files(self, folder):
        job = self.state.add_job(folder, "a", policy="mtime")
        result = run_job(self.state, job)
        self.assertEqual(result["errors"], [])
        return result["archived"]

    def test_mixed_nested_markers_multiple_targets_and_retry(self):
        individual = self.root / "loose"
        a = self.cold(individual / "bill")
        b = self.cold(individual / "older" / "tax.zip")
        self.assertEqual(self.archive_files(individual), 2)
        self.state.save_profile("b", "local", str(self.base / "cloud-b"))
        directory = self.root / "trips"
        c = self.cold(directory / "南京" / "invoices" / "a.pdf")
        (directory / "南京/empty").mkdir()
        job = self.state.add_job(directory, "b", granularity="directory")
        with patch("cloudy.folders.ensure_atime"):
            self.assertEqual(run_job(self.state, job)["archived"], 1)
        live = self.root / "live.docx"
        live.write_bytes(b"already here")
        with patch.object(self.state, "target", wraps=self.state.target) as target:
            result = recovery.restore_tree(self.state, self.root)
            self.assertEqual(target.call_count, 2)
        self.assertEqual((result["found"], result["restored"], result["errors"]), (3, 3, []))
        for p in [a, b, c]:
            self.assertEqual(p.read_bytes(), p.name.encode())
        self.assertTrue((directory / "南京/empty").is_dir())
        self.assertEqual(live.read_bytes(), b"already here")
        self.assertEqual(recovery.restore_tree(self.state, self.root)["found"], 0)

    def test_conflict_and_invalid_marker_preserve_data_and_continue(self):
        a = self.cold(self.root / "a")
        b = self.cold(self.root / "deep/b")
        self.archive_files(self.root)
        a.write_bytes(b"new version")
        bad = self.root / "bad.cloudy"
        bad.write_bytes(b"not an archive")
        hold = self.root / ".cloudy-hold-uncommitted"
        hold.mkdir()
        (hold / "hidden.cloudy").write_bytes(b"untouched")
        result = recovery.restore_tree(self.state, self.root)
        self.assertEqual((result["found"], result["restored"], len(result["errors"])), (3, 1, 2))
        self.assertEqual(a.read_bytes(), b"new version")
        self.assertTrue(a.with_suffix(".cloudy").is_file())
        self.assertEqual(b.read_bytes(), b"b")
        self.assertEqual(bad.read_bytes(), b"not an archive")
        self.assertEqual((hold / "hidden.cloudy").read_bytes(), b"untouched")
        self.assertEqual(transfers.history(self.state)[0]["status"], "failed")
        a.rename(self.root / "new-version")
        bad.rename(self.root / "bad.saved")
        self.assertEqual(recovery.restore_tree(self.state, self.root)["restored"], 1)
        self.assertEqual(a.read_bytes(), b"a")

    def test_cancel_between_markers_then_resume(self):
        a = self.cold(self.root / "a")
        b = self.cold(self.root / "b")
        self.archive_files(self.root)
        original = recovery._restore
        def stop_after_first(*args):
            detail = original(*args)
            transfers.cancel(self.state, transfers.current.get().id)
            return detail
        with patch.object(recovery, "_restore", side_effect=stop_after_first), self.assertRaises(transfers.Cancelled):
            recovery.restore_tree(self.state, self.root)
        self.assertEqual(a.read_bytes(), b"a")
        self.assertFalse(b.exists())
        self.assertTrue(b.with_suffix(".cloudy").exists())
        self.assertEqual(transfers.history(self.state)[0]["status"], "cancelled")
        self.assertEqual(recovery.restore_tree(self.state, self.root)["restored"], 1)
        self.assertEqual(b.read_bytes(), b"b")

    def test_skips_directory_links(self):
        outside = self.base / "outside"
        original = self.cold(outside / "private")
        self.archive_files(outside)
        link = self.root / "linked"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks unavailable")
        self.assertEqual(recovery.restore_tree(self.state, self.root)["found"], 0)
        with self.assertRaises(ValueError):
            recovery.restore_tree(self.state, link)
        self.assertFalse(original.exists())
        self.assertTrue(original.with_suffix(".cloudy").exists())
