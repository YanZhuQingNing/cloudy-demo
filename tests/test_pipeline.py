import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from cloudy import archive, transfers
from cloudy.recovery import restore_tree
from cloudy.state import State, lock
from cloudy.storage import Storage


class PipelineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "games"
        self.root.mkdir()
        self.state = State(self.base / "state")
        self.state.save_profile("disk", "local", str(self.base / "remote"))

    def populate(self, directory, count=6):
        directory.mkdir(exist_ok=True)
        files = {}
        for index in range(count):
            path = directory / f"文件 {index}"
            files[path] = bytes([index + 1]) * 32000
            path.write_bytes(files[path])
            os.utime(path, (1000000000, 1000000000))
        return files

    def test_real_overlap_scan_ahead_and_exact_roundtrip(self):
        files = self.populate(self.root)
        job = self.state.add_job(self.root, "disk", policy="mtime")
        entered, scanned = threading.Event(), threading.Event()
        barrier = threading.Barrier(3, timeout=6)
        real_put, candidates = Storage.put, archive.candidates
        def scan(*args):
            for i, item in enumerate(candidates(*args)):
                if i == 3:
                    self.assertTrue(entered.wait(6))
                    scanned.set()
                yield item
        def put(remote, name, data):
            if name.endswith("-0.bin") and any(name.startswith(p.name + "-") for p in list(files)[:3]):
                entered.set()
                barrier.wait()
                self.assertTrue(scanned.wait(6))
            return real_put(remote, name, data)
        with patch.object(Storage, "put", put), patch.object(archive, "candidates", scan):
            result = archive.run_job(self.state, job)
        self.assertEqual((result["archived"], result["errors"]), (6, []))
        row = transfers.history(self.state)[0]
        self.assertEqual(row["uploaded"], sum(p.stat().st_size for p in (self.base / "remote").iterdir()))
        self.assertEqual(row["uploaded"], row["downloaded"])
        self.assertEqual(restore_tree(self.state, self.root, job)["restored"], 6)
        for path, expected in files.items():
            self.assertEqual(path.read_bytes(), expected)

    def test_directory_parts_overlap_but_corruption_vetoes_whole_commit(self):
        files = self.populate(self.root / "game", 3)
        for path in files:
            files[path] *= 33
            path.write_bytes(files[path])
            os.utime(path, (1000000000, 1000000000))
        job = self.state.add_job(self.root, "disk", granularity="directory", chunk=1)
        barrier = threading.Barrier(3, timeout=6)
        real_put, real_get = Storage.put, Storage.get
        def put(remote, name, data):
            if name.endswith((".part00001.bin", ".part00002.bin", ".part00003.bin")):
                barrier.wait()
            return real_put(remote, name, data)
        def get(remote, name, size):
            data = real_get(remote, name, size)
            return data[:-1] if name.endswith(".part00002.bin") else data
        with patch("cloudy.folders.ensure_atime"), patch.object(Storage, "put", put), patch.object(Storage, "get", get):
            result = archive.run_job(self.state, job)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("校验失败", result["errors"][0])
        self.assertFalse(list(self.root.glob("*.cloudy")))
        self.assertFalse(list((self.base / "remote").iterdir()))
        for path, data in files.items():
            self.assertEqual(path.read_bytes(), data)

    def test_cancel_scanning_only_its_job_and_restore_scope(self):
        first = self.state.add_job(self.root, "disk", policy="mtime")
        other = self.base / "other"
        other.mkdir()
        second = self.state.add_job(other, "disk", policy="mtime")
        with lock(self.state.home / "work.lock"), transfers.tracking(self.state, "preview", self.root, "disk", first) as t:
            self.assertEqual(transfers.cancel_job(self.state, second)["status"], "idle")
            t.check(True)
            self.assertEqual(transfers.cancel_job(self.state, first)["transfer"], t.id)
            with self.assertRaises(transfers.Cancelled):
                t.check(True)
        with self.assertRaises(ValueError):
            restore_tree(self.state, other, first)

    def test_stop_during_local_commit_restores_original_and_keeps_earlier_marker(self):
        for mode in ("file", "directory"):
            with self.subTest(mode=mode), patch("cloudy.folders.ensure_atime"):
                root = self.root / mode
                first = root / "first"
                first.mkdir(parents=True)
                old = self.populate(first, 1)
                job = self.state.add_job(root, "disk", granularity=mode, policy="mtime" if mode == "file" else "both")
                self.assertEqual(archive.run_job(self.state, job)["archived"], 1)
                second = root / "second"
                new = self.populate(second, 1)
                real_digest = archive.file_digest
                def interrupt(f):
                    self.assertEqual(transfers.cancel_job(self.state, job)["status"], "cancelling")
                    transfers.checkpoint(True)
                    return real_digest(f)
                module = "cloudy.archive" if mode == "file" else "cloudy.folders"
                with patch(module + ".file_digest", side_effect=interrupt), self.assertRaises(transfers.Cancelled):
                    archive.run_job(self.state, job)
                self.assertFalse(list(root.rglob(".cloudy-hold-*")))
                self.assertTrue(all(p.read_bytes() == data for p, data in new.items()))
                self.assertEqual(restore_tree(self.state, root, job)["restored"], 1)
                self.assertTrue(all(p.read_bytes() == data for p, data in old.items()))
