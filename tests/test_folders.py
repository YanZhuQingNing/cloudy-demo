import json
import io
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from cloudy.archive import MIB, encode, read_marker, restore, run_job, upload_stream, verified_marker
from cloudy.service import worker
from cloudy.state import State
from cloudy.storage import Storage


class FolderArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "Games"
        self.root.mkdir()
        self.remote = self.base / "remote"
        self.state = State(self.base / "state")
        self.state.save_profile("local", "local", str(self.remote))
        self.job = self.state.add_job(self.root, "local", days=7, chunk=1, granularity="directory", scheduled=True)
        self.old = time.time_ns() - 15 * 86400 * 10**9
        # Explicit timestamps make these tests independent of machine-wide atime settings.
        times = patch("cloudy.folders.ensure_atime")
        times.start()
        self.addCleanup(times.stop)

    def file(self, name, data=b"sample", recent=None):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        now = time.time_ns()
        os.utime(path, ns=(now if recent == "read" else self.old, now if recent == "write" else self.old))
        return path

    def test_late_nested_read_or_write_vetoes_every_upload(self):
        for directory, recent in [("Playing", "read"), ("Updating", "write")]:
            self.file(directory + "/a.pak")
            self.file(directory + "/z/nested/save.dat", recent=recent)
        self.file("loose.iso", recent="read")
        self.file("fresh.save", recent="write")
        with patch.object(Storage, "put", side_effect=AssertionError("unexpected upload")):
            for preview in [True, False]:
                result = run_job(self.state, self.job, preview)
                self.assertEqual(result["candidates"], 0)
                self.assertEqual(result["errors"], [])
                self.assertEqual(len(result["skipped"]), 2)
        self.assertEqual(list(self.remote.iterdir()), [])
        self.assertTrue((self.root / "Playing/a.pak").exists())
        self.assertFalse(list(self.root.rglob("*.cloudy")))

    def test_directory_roundtrip_one_marker_and_independent_sibling(self):
        content = os.urandom(1024**2 + 25)
        executable = self.file("归档游戏/game.bin", content)
        original_mtime = executable.stat().st_mtime_ns
        self.file("归档游戏/assets/zero", b"")
        empty = self.root / "归档游戏/empty"
        empty.mkdir()
        self.file("正在玩/a.pak")
        self.file("正在玩/z.bin", recent="read")
        loose = self.file("launcher")
        preview = run_job(self.state, self.job, True)
        self.assertCountEqual(preview["files"], [str(executable.parent), str(loose)])
        self.assertEqual(preview["bytes"], len(content) + loose.stat().st_size)
        self.assertFalse(list(self.remote.iterdir()))
        result = run_job(self.state, self.job)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["archived"], 2)
        marker = self.root / "归档游戏.cloudy"
        self.assertEqual(json.loads(marker.read_bytes())["format"], "cloudy/directory-3")
        self.assertFalse(executable.parent.exists())
        self.assertFalse(loose.exists())
        loose_marker = Path(str(loose) + ".cloudy")
        self.assertEqual(json.loads(loose_marker.read_bytes())["format"], "cloudy/2")
        restore(self.state, loose_marker)
        self.assertEqual(loose.read_bytes(), b"sample")
        self.assertTrue(marker.is_file())
        self.assertTrue((self.root / "正在玩/a.pak").is_file())
        executable.parent.mkdir()
        with self.assertRaises(FileExistsError):
            restore(self.state, marker)
        executable.parent.rmdir()
        restore(self.state, marker)
        self.assertEqual(executable.read_bytes(), content)
        self.assertEqual(executable.stat().st_mtime_ns, original_mtime)
        self.assertTrue(empty.is_dir())
        self.assertEqual((executable.parent / "assets/zero").read_bytes(), b"")
        self.assertFalse(marker.exists())
        self.assertEqual(run_job(self.state, self.job, True)["candidates"], 0)

    def test_default_cold_boundary_and_weekly_schedule(self):
        self.state.remove_job(self.job)
        job = self.state.add_job(self.root, "local", granularity="directory", scheduled=True)
        config = self.state.job(job)
        self.assertEqual((config["days"], config["minutes"]), (30, 10080))
        # Whole seconds are exactly representable on both NTFS and POSIX filesystems.
        now = int(time.time()) * 10**9
        cutoff = now - 30 * 86400 * 10**9
        for name, age in [("old.iso", -1), ("exact.iso", 0), ("recent.iso", 1),
                          ("ExactGame/a", 0), ("RecentGame/a", 1), ("OldGame/a", -1)]:
            path = self.file(name)
            stamp = cutoff + age * 10**9
            os.utime(path, ns=(stamp, stamp))
        with patch("cloudy.folders.time.time_ns", return_value=now):
            result = run_job(self.state, job, preview=True)
            self.assertCountEqual(result["files"], [str(self.root / "OldGame"), str(self.root / "old.iso")])
            self.assertTrue(all(r["ok"] for r in worker(self.state, once=True)))
        self.assertTrue((self.root / "old.iso.cloudy").is_file())
        self.assertTrue((self.root / "OldGame.cloudy").is_file())
        self.assertTrue((self.root / "exact.iso").is_file())
        self.assertTrue((self.root / "ExactGame/a").is_file())
        self.assertAlmostEqual(self.state.job(job)["next_run"], time.time() + 7 * 86400, delta=3)
        self.assertEqual(worker(self.state, once=True), [])

    def test_incomplete_scan_and_unsupported_entries_protect_whole_group(self):
        cold = self.file("Game/level")
        other = self.file("Game/z")
        os.link(other, self.root / "hardlink")
        for missing_times in (False, True):
            if missing_times:
                (self.root / "hardlink").unlink()
            with patch("cloudy.folders.ensure_atime", side_effect=ValueError("noatime") if missing_times else None):
                result = run_job(self.state, self.job)
            self.assertTrue(result["errors"])
            self.assertTrue(cold.exists())
            self.assertFalse(list(self.remote.iterdir()))

    def test_change_while_uploading_keeps_tree(self):
        first = self.file("Game/a")
        last = self.file("Game/z")
        put = Storage.put
        def touch_other(remote, name, data):
            os.utime(last, ns=(time.time_ns(), self.old))
            return put(remote, name, data)
        with patch.object(Storage, "put", touch_other):
            result = run_job(self.state, self.job)
        self.assertEqual(result["archived"], 0)
        self.assertTrue(result["skipped"])
        self.assertFalse(list(self.remote.iterdir()))
        self.assertTrue(first.exists())
        self.assertFalse((self.root / "Game.cloudy").exists())

    def test_bad_remote_restore_never_publishes_partial_directory(self):
        self.file("Game/a")
        self.file("Game/sub/z", b"second")
        result = run_job(self.state, self.job)
        self.assertEqual(result["errors"], [])
        blob, = self.remote.iterdir()
        blob.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            restore(self.state, self.root / "Game.cloudy")
        self.assertFalse((self.root / "Game").exists())
        self.assertTrue((self.root / "Game.cloudy").is_file())
        self.assertFalse(list(self.root.glob(".cloudy-restore-*")))

    def test_many_small_members_share_one_remote_object_per_top_directory(self):
        expected = {}
        for name in ("游戏 A", "游戏 B"):
            for i in range(100):
                data = bytes([i]) * i
                expected[self.file(f"{name}/assets/{i}", data)] = data
        result = run_job(self.state, self.job)
        self.assertEqual((result["archived"], result["errors"]), (2, []))
        self.assertEqual(len(list(self.remote.iterdir())), 2)
        for name in ("游戏 A", "游戏 B"):
            blob, = self.remote.glob(name + "--*.part00001.bin")
            self.assertLess(blob.stat().st_size, MIB)
            restore(self.state, self.root / (name + ".cloudy"))
        for path, data in expected.items():
            self.assertEqual(path.read_bytes(), data)

    def test_split_member_and_index_across_volumes(self):
        contents = [b"", b"a" * (MIB - 5), b"b" * (MIB + 21), b"end"]
        paths = [self.file(f"Split/{i}", data) for i, data in enumerate(contents)]
        def long_index(value):
            data = encode(value)
            return data + bytes([32]) * (2 * MIB) if "directories" in value else data
        with patch("cloudy.packed.encode", side_effect=long_index):
            self.assertEqual(run_job(self.state, self.job)["errors"], [])
        marker = self.root / "Split.cloudy"
        _, meta = read_marker(self.state, marker)
        self.assertEqual(meta["index_offset"], sum(map(len, contents)))
        blobs = sorted(self.remote.iterdir())
        self.assertEqual(len(blobs), 5)
        good = blobs[1].read_bytes()
        blobs[1].write_bytes(blobs[0].read_bytes())
        with self.assertRaises(ValueError):
            restore(self.state, marker)
        self.assertFalse((self.root / "Split").exists())
        self.assertTrue(marker.exists())
        blobs[1].write_bytes(good)
        restore(self.state, marker)
        self.assertEqual([p.read_bytes() for p in paths], contents)

    def test_restores_legacy_member_archives(self):
        remote = self.state.target("local")
        self.addCleanup(remote.close)
        for version in (1, 2):
            name = f"Legacy{version}"
            member = upload_stream(remote, io.BytesIO(b"legacy member"), MIB)
            member.update(mode=0o644, atime=self.old, mtime=self.old)
            tree = {"directories": {".": {"mode": 0o755, "mtime": self.old}}, "files": {"old.txt": member}}
            meta = upload_stream(remote, io.BytesIO(encode(tree)), MIB)
            meta.update(kind="directory", name=name, target="local")
            record = json.loads(verified_marker(self.state, remote, meta))
            record["format"] = f"cloudy/directory-{version}"
            marker = self.root / (name + ".cloudy")
            marker.write_bytes(encode(record))
            restore(self.state, marker)
            self.assertEqual((self.root / name / "old.txt").read_bytes(), b"legacy member")

    def test_interrupted_cleanup_preserves_marker_and_leftover_data(self):
        self.file("Game/a", b"first")
        self.file("Game/b", b"second")
        unlink = Path.unlink
        def interrupt(path, *args, **kwargs):
            if path.parent.name.startswith(".cloudy-hold-") and path.name == "b":
                raise OSError("interrupted")
            return unlink(path, *args, **kwargs)
        with patch.object(Path, "unlink", interrupt):
            result = run_job(self.state, self.job)
        self.assertTrue(result["errors"])
        holding, = self.root.glob(".cloudy-hold-*")
        (holding / "b").write_bytes(b"newer edits")
        restore(self.state, self.root / "Game.cloudy")
        self.assertEqual((self.root / "Game/a").read_bytes(), b"first")
        self.assertEqual((self.root / "Game/b").read_bytes(), b"second")
        self.assertEqual((holding / "b").read_bytes(), b"newer edits")

    def test_file_jobs_from_previous_versions_and_new_scheduler(self):
        legacy_root = self.base / "Documents"
        legacy_root.mkdir()
        with self.state.conn() as db:
            db.execute("INSERT INTO jobs(root,target,days,policy,minutes,chunk,next_run) VALUES(?,?,?,?,?,?,?)",
                       (str(legacy_root), "local", 7, "mtime", 60, 1, 0))
            self.assertEqual([row["root"] for row in db.execute("SELECT root FROM jobs")], [str(legacy_root)])
        fresh = State(self.state.home)
        self.assertEqual(fresh.job("1")["granularity"], "file")
        self.assertEqual(fresh.job(self.job)["granularity"], "directory")
        self.file("Cold/f")
        self.assertTrue(all(r["ok"] for r in worker(fresh, once=True)))
        self.assertTrue((self.root / "Cold.cloudy").is_file())
        self.assertEqual(worker(fresh, once=True), [])
        fresh.remove_job(self.job)
        self.assertEqual(len(fresh.jobs()), 1)
        with self.assertRaisesRegex(ValueError, "访问时间"):
            fresh.add_job(self.root, "local", policy="mtime", granularity="directory")
