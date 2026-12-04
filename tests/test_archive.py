import hashlib
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from cloudy.archive import SUFFIX, read_marker, restore, run_job
from cloudy.service import worker
from cloudy.state import State, lock
from cloudy.storage import Storage


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "源目录"
        self.root.mkdir()
        self.state = State(self.base / "state")
        self.cloud = self.base / "remote"
        self.state.save_profile("target", "local", str(self.cloud))
        self.job = self.state.add_job(self.root, "target", days=10, chunk=1, policy="mtime")
        self.path = self.root / "旧文档.bin"
        self.marker = Path(str(self.path) + SUFFIX)
        self.data = os.urandom(1024**2 + 23)
        self.old = time.time() - 20 * 86400
        self.write(self.data)

    def write(self, data):
        self.path.write_bytes(data)
        os.utime(self.path, (self.old, self.old))

    def archive(self):
        r = run_job(self.state, self.job)
        self.assertEqual(r["errors"], [])
        self.assertEqual(r["archived"], 1)
        self.assertFalse(self.path.exists())
        self.assertTrue(self.marker.is_file())

    def test_roundtrip_and_preview(self):
        self.assertEqual(run_job(self.state, self.job, True)["files"], [str(self.path)])
        self.assertEqual(list(self.cloud.iterdir()), [])
        self.archive()
        self.assertEqual(len(list(self.cloud.iterdir())), 3)
        self.assertFalse(any(self.data[:32] in p.read_bytes() for p in self.cloud.iterdir()))
        self.assertEqual(run_job(self.state, self.job)["archived"], 0)
        restore(State(self.state.home), self.marker)
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertFalse(self.marker.exists())
        self.assertAlmostEqual(self.path.stat().st_mtime, self.old, places=3)

    def test_corrupt_readback_keeps_source(self):
        get = Storage.get
        def corrupt(remote, name, limit):
            data = get(remote, name, limit)
            return data[:-1] if name.endswith("-0.bin") else data
        with patch.object(Storage, "get", corrupt):
            r = run_job(self.state, self.job)
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertFalse(self.marker.exists())

    def test_failed_upload_keeps_source(self):
        with patch.object(Storage, "put", side_effect=OSError("quota")):
            r = run_job(self.state, self.job)
        self.assertEqual(r["archived"], 0)
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertFalse(self.marker.exists())

    def test_changed_file_kept(self):
        get = Storage.get
        def changed(remote, name, limit):
            self.path.write_bytes(b"editor update")
            return get(remote, name, limit)
        with patch.object(Storage, "get", changed):
            r = run_job(self.state, self.job)
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual(self.path.read_bytes(), b"editor update")
        self.assertFalse(self.marker.exists())

    def test_restore_missing_or_corrupt_chunk(self):
        self.archive()
        chunk = next(self.cloud.glob("*-0.bin"))
        encrypted = chunk.read_bytes()
        for corrupt in (b"", None):
            if corrupt is None:
                chunk.unlink()
            else:
                chunk.write_bytes(corrupt)
            with self.assertRaises((ValueError, FileNotFoundError)):
                restore(self.state, self.marker)
            self.assertTrue(self.marker.exists())
            self.assertFalse(self.path.exists())
        chunk.write_bytes(encrypted)
        restore(self.state, self.marker)
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_restore_collision(self):
        self.archive()
        self.path.write_bytes(b"new")
        with self.assertRaises(FileExistsError):
            restore(self.state, self.marker)
        self.assertEqual(self.path.read_bytes(), b"new")
        self.assertTrue(self.marker.exists())

    def test_crash_after_staging_original(self):
        unlink = Path.unlink
        def interrupted(path, *args, **kwargs):
            if path.name.startswith(".cloudy-hold-"):
                raise OSError("simulated interruption")
            return unlink(path, *args, **kwargs)
        with patch.object(Path, "unlink", interrupted):
            result = run_job(self.state, self.job)
        self.assertEqual(len(result["errors"]), 1)
        self.assertTrue(self.marker.exists())
        self.assertEqual(next(self.root.glob(".cloudy-hold-*")).read_bytes(), self.data)
        restore(self.state, self.marker)
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertFalse(self.marker.exists())

    def test_recover_with_key_and_target_on_new_state(self):
        self.archive()
        fresh = self.base / "new-state"
        fresh.mkdir()
        (fresh / "vault.key").write_bytes(self.state.key)
        new = State(fresh)
        new.save_profile("target", "local", str(self.cloud))
        restore(new, self.marker)
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_wrong_key_retains_marker(self):
        self.archive()
        with self.assertRaises(ValueError):
            restore(State(self.base / "other-state"), self.marker)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.path.exists())

    def test_zero_and_lock(self):
        self.write(b"")
        with lock(self.state.home / "work.lock"):
            with self.assertRaises(ValueError):
                run_job(self.state, self.job)
        self.archive()
        aid, meta = read_marker(self.state, self.marker)
        self.assertEqual(meta["sha256"], hashlib.sha256(b"").hexdigest())
        restore(self.state, self.marker)
        self.assertEqual(self.path.read_bytes(), b"")

    def test_no_recent_reads_or_writes(self):
        with self.state.conn() as db:
            db.execute("UPDATE jobs SET policy='both'")
        with patch("cloudy.archive.ensure_atime"):
            os.utime(self.path, (time.time(), self.old))
            self.assertEqual(run_job(self.state, self.job, True)["candidates"], 0)
            os.utime(self.path, (self.old, time.time()))
            self.assertEqual(run_job(self.state, self.job, True)["candidates"], 0)
            os.utime(self.path, (self.old, self.old))
            self.assertEqual(run_job(self.state, self.job, True)["candidates"], 1)
        with patch("cloudy.archive.ensure_atime", side_effect=ValueError("noatime")):
            with self.assertRaises(ValueError):
                run_job(self.state, self.job)
        self.assertTrue(self.path.exists())

    def test_do_not_archive_hardlinks_or_overlapping_roots(self):
        os.link(self.path, self.root / "link")
        self.assertEqual(run_job(self.state, self.job, True)["candidates"], 0)
        with self.assertRaises(ValueError):
            self.state.save_profile("recursive", "local", str(self.root / "remote"))
        with self.assertRaises(ValueError):
            self.state.add_job(self.base, "target")

    def test_scheduler_runs_due_jobs_once(self):
        self.state.set_job_schedule(self.job, True)
        self.assertTrue(worker(self.state, once=True)[0]["ok"])
        self.assertEqual(worker(self.state, once=True), [])
        self.assertTrue(self.marker.is_file())
