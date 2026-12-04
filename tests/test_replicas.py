import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from cloudy import archive, transfers
from cloudy.state import State, lock
from cloudy.storage import Storage


class ReplicationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = State(self.base / "state")
        self.root = self.base / "source"
        self.root.mkdir()
        self.names = ["夸克", "百度"]
        for name in self.names:
            self.state.save_profile(name, "local", str(self.base / name))

    def test_parallel_copies_and_recovery_from_other_target(self):
        for mode in ("file", "directory"):
            with self.subTest(mode=mode), patch("cloudy.folders.ensure_atime"):
                root = self.root / mode
                group = root / "A"
                group.mkdir(parents=True)
                path = group / "asset"
                data = os.urandom(1024**2 + 156)
                path.write_bytes(data)
                os.utime(path, (1000000000, 1000000000))
                job = self.state.add_job(root, self.names, chunk=1, granularity=mode, policy="mtime" if mode == "file" else "both")
                barrier = threading.Barrier(2, timeout=5)
                put = Storage.put
                def together(remote, name, value):
                    if name.endswith(("-0.bin", ".part00001.bin")):
                        barrier.wait()
                    put(remote, name, value)
                before = set((self.base / self.names[0]).iterdir())
                with patch.object(Storage, "put", together):
                    result = archive.run_job(self.state, job)
                self.assertEqual((result["archived"], result["errors"]), (1, []))
                objects = set((self.base / self.names[0]).iterdir()) - before
                for first in objects:
                    self.assertEqual(first.read_bytes(), (self.base / self.names[1] / first.name).read_bytes())
                row = transfers.history(self.state)[0]
                self.assertEqual(row["uploaded"], 2 * sum(p.stat().st_size for p in objects))
                self.assertEqual(row["downloaded"], row["uploaded"])
                marker = next(root.rglob("*.cloudy"))
                self.assertEqual(archive.read_marker(self.state, marker)[1]["targets"], self.names)
                self.state.set_delivery(job, self.names[1:], chunk=256)
                for first in objects:
                    if mode == "file":
                        first.unlink()
                    else:
                        first.write_bytes(b"corrupt")
                archive.restore(self.state, marker)
                self.assertEqual(path.read_bytes(), data)

    def test_second_target_fails_to_write_or_verify(self):
        put, get = Storage.put, Storage.get
        for failure in ("write", "verify"):
            with self.subTest(failure=failure):
                root = self.root / failure
                root.mkdir()
                path = root / "old"
                path.write_bytes(b"payload")
                os.utime(path, (1000000000, 1000000000))
                job = self.state.add_job(root, self.names, policy="mtime")
                def fail(remote, name, value):
                    if failure == "write" and Path(remote.endpoint).name == self.names[1] and "manifest" in name:
                        raise OSError("disk full")
                    put(remote, name, value)
                def corrupt(remote, name, limit):
                    value = get(remote, name, limit)
                    return value[:-1] if failure == "verify" and Path(remote.endpoint).name == self.names[1] else value
                with patch.object(Storage, "put", fail), patch.object(Storage, "get", corrupt):
                    result = archive.run_job(self.state, job)
                self.assertEqual(result["archived"], 0)
                self.assertIn(self.names[1], result["errors"][0])
                self.assertFalse(path.with_suffix(".cloudy").exists())
                self.assertEqual(path.read_bytes(), b"payload")
                for target in self.names:
                    self.assertFalse(list((self.base / target).iterdir()))

    def test_targets_reach_their_limits_independently(self):
        self.state.save_profile("第三盘", "local", str(self.base / "第三盘"))
        for mode, targets, limit in (("file", self.names, 1), ("file", self.names, 2),
                                     ("file", self.names[:1], 5), ("directory", [*self.names, "第三盘"], 4)):
            with self.subTest(mode=mode, limit=limit), patch("cloudy.folders.ensure_atime"):
                root = self.root / f"{mode}-{limit}"
                game = root / "game"
                game.mkdir(parents=True)
                for i in range(8):
                    path = game / str(i)
                    path.write_bytes(bytes(1024**2 if mode == "directory" else 256))
                    os.utime(path, (1000000000, 1000000000))
                job = self.state.add_job(root, targets, chunk=1 if mode == "directory" else 256, granularity=mode, max_uploads=limit,
                                         policy="mtime" if mode == "file" else "both")
                active = dict.fromkeys(targets, 0)
                peaks = active.copy()
                lock, reached = threading.Lock(), threading.Event()
                put = Storage.put
                def counted(remote, name, value):
                    target = Path(remote.endpoint).name
                    with lock:
                        active[target] += 1
                        peaks[target] = max(peaks[target], active[target])
                        if all(n >= limit for n in active.values()):
                            reached.set()
                    try:
                        if not reached.wait(5):
                            raise RuntimeError("configured concurrency was never reached")
                        time.sleep(.02)
                        put(remote, name, value)
                    finally:
                        with lock:
                            active[target] -= 1
                with patch.object(Storage, "put", counted):
                    result = archive.run_job(self.state, job)
                self.assertEqual(result["errors"], [])
                self.assertEqual(peaks, dict.fromkeys(targets, limit))

    def test_policy_transitions_and_legacy_scheduler(self):
        job = self.state.add_job(self.root, self.names[0], scheduled=True, exclusions=["ignore"])
        self.state.set_next_run(self.state.job(job), 12345)
        self.state.set_delivery(job, self.names, chunk=256)
        state = State(self.state.home)
        for enabled in (False, True):
            state.set_job_schedule(job, enabled)
            state.update_exclusions(job, add=["cache"])
            row = state.job(job)
            self.assertEqual((row["targets"], row["next_run"], row["scheduled"]), (self.names, 12345, enabled))
            self.assertEqual(row["exclusions"], ["cache", "ignore"])
            self.assertEqual(len(state.due_jobs(time.time())), int(enabled))
            legacy, = state.rows("SELECT target, next_run FROM task_jobs")
            self.assertIsNone(legacy["target"])
            self.assertGreater(legacy["next_run"], time.time())
        for args in (([], 4), (["missing"], 4), (self.names, 257), (self.names, 0)):
            with self.assertRaises(ValueError):
                state.set_delivery(job, *args)
            self.assertEqual(state.job(job)["chunk"], 256)
        state.set_delivery(job, self.names[1:], 64)
        self.assertEqual(state.job(job)["targets"], self.names[1:])
        self.assertEqual(state.rows("SELECT target FROM task_jobs")[0]["target"], self.names[1])
        with lock(state.home / "work.lock"):
            state.set_delivery(job, max_uploads=1)
        for value in (0, 17, 1.5):
            with self.assertRaises(ValueError):
                state.set_delivery(job, max_uploads=value)
        state.set_job_schedule(job, False)
        state.update_exclusions(job, remove=["cache"])
        self.assertEqual(State(state.home).job(job)["max_uploads"], 1)
        self.assertIsNone(state.rows("SELECT target FROM task_jobs")[0]["target"])
        state.remove_job(job)
        self.assertFalse(state.jobs())
