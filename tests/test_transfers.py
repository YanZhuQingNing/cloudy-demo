import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from cloudy import transfers
from cloudy.archive import encode, encrypt, object_name, restore, run_job
from cloudy.state import State
from cloudy.storage import DavError, Storage


class TransferTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = State(self.root / "state")
        self.source = self.root / "source"
        self.source.mkdir()
        self.remote = self.root / "cloud"
        self.state.save_profile("disk", "local", str(self.remote))

    def test_v1_restores_and_tracks(self):
        key, aid = os.urandom(32), "a" * 32
        data = b"original"
        meta = dict(id=aid, key=base64.b64encode(key).decode(), count=1, chunk=1048576, target="disk",
                    mode=0o600, mtime=time.time_ns(), size=len(data), sha256=hashlib.sha256(data).hexdigest())
        chunk = object_name(aid, 0)
        (self.remote / chunk).write_bytes(encrypt(key, chunk, data))
        sealed = encrypt(self.state.key, object_name(aid, "manifest"), encode(meta))
        marker = self.source / "legacy.cloudy"
        marker.write_bytes(encode(dict(format="cloudy/1", id=aid, manifest=base64.b64encode(sealed).decode())))
        restore(self.state, marker)
        self.assertEqual(marker.with_suffix("").read_bytes(), data)
        self.assertEqual(transfers.history(self.state)[0]["status"], "done")

    def test_put_already_committed_after_500(self):
        remote = Storage("webdav", "http://127.0.0.1")
        self.addCleanup(remote.close)
        with patch.object(remote, "request", side_effect=DavError("PUT", "part", 500)) as request, \
                patch.object(remote, "get", return_value=b"ciphertext"):
            remote.put("part", b"ciphertext")
            self.assertEqual(request.call_count, 1)

    def test_failed_put_and_cleanup_are_both_reported(self):
        game = self.source / "old"
        game.mkdir()
        path = game / "data"
        path.write_bytes(b"x" * (1048576 + 1))
        old = time.time() - 7 * 86400
        os.utime(path, (old, old))
        job = self.state.add_job(self.source, "disk", 1, chunk=1, granularity="directory")
        put = Storage.put
        def fail_second(remote, name, data):
            if name.endswith(".part00002.bin"):
                raise DavError("PUT", name, 500)
            put(remote, name, data)
        with patch("cloudy.folders.ensure_atime"), patch.object(Storage, "put", fail_second), \
                patch.object(Storage, "remove_object", side_effect=DavError("DELETE", "part", 405)):
            result = run_job(self.state, job)
        self.assertIn("500", result["errors"][0])
        self.assertIn("405", result["errors"][0])
        self.assertTrue(path.is_file())
        self.assertFalse(game.with_suffix(".cloudy").exists())

    @unittest.skipUnless(os.name == "nt", "NTFS metadata")
    def test_windows_zone_and_readonly_directory_roundtrip(self):
        game = self.source / "Old Game"
        game.mkdir()
        path = game / "download.pdf"
        zone = b"[ZoneTransfer]\r\nZoneId=3\r\n"
        path.write_bytes(b"pdf bytes")
        with open(str(path) + ":Zone.Identifier", "wb") as f:
            f.write(zone)
        old = time.time() - 7 * 86400
        os.utime(path, (old, old))
        path.chmod(stat.S_IREAD)
        job = self.state.add_job(self.source, "disk", 1, granularity="directory")
        with patch("cloudy.folders.ensure_atime"):
            result = run_job(self.state, job)
        self.assertEqual(result["errors"], [])
        self.assertFalse(game.exists())
        self.assertTrue(all(p.name.startswith("Old Game--") for p in self.remote.iterdir()))
        self.assertEqual(len(list(self.remote.iterdir())), 1)
        restore(self.state, str(game) + ".cloudy")
        self.assertEqual(path.read_bytes(), b"pdf bytes")
        self.assertTrue(path.stat().st_file_attributes & 1)
        with open(str(path) + ":Zone.Identifier", "rb") as f:
            self.assertEqual(f.read(), zone)

    def test_cli_interrupts_stalled_upload_and_download(self):
        entered, release = threading.Event(), threading.Event()
        objects = {}
        stall = {"method": "PUT"}
        waiting = set()
        guard = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_object(self, value):
                if self.command == stall["method"]:
                    with guard:
                        waiting.add(self.path)
                        if self.command == "GET" or len(waiting) == 3:
                            entered.set()
                    release.wait(20)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(value)))
                self.end_headers()
                self.wfile.write(value)

            def do_PUT(self):
                objects[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
                self.handle_object(b"")

            def do_GET(self):
                self.handle_object(objects[self.path])

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.addCleanup(release.set)
        self.state.save_profile("dav", "webdav", f"http://127.0.0.1:{http.server_port}/dav")
        job = self.state.add_job(self.source, "dav", 1, policy="mtime")
        path = self.source / "retired.bin"
        path.write_bytes(b"payload")
        old = time.time() - 5 * 86400
        os.utime(path, (old, old))
        marker = Path(str(path) + ".cloudy")
        others = [self.source / f"retired-{i}.bin" for i in range(7)]
        for other in others:
            other.write_bytes(b"queued")
            os.utime(other, (old, old))
        cli = [sys.executable, str(Path(__file__).resolve().parents[1] / "app.py"), "--state", str(self.state.home)]

        def interrupt(*args):
            with subprocess.Popen(cli + list(args), stderr=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                try:
                    self.assertTrue(entered.wait(12))
                    row = json.loads(subprocess.check_output(cli + ["transfer", "list"]))[0]
                    self.assertEqual(row["status"], "running")
                    start = time.monotonic()
                    if args[0] == "job":
                        subprocess.check_output(cli + ["job", "cancel", str(job)])
                    else:
                        subprocess.check_output(cli + ["transfer", "cancel", str(row["id"])])
                    proc.communicate(timeout=5)
                    self.assertLess(time.monotonic() - start, 5)
                    self.assertEqual(transfers.history(self.state)[0]["status"], "cancelled")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    release.set()

        interrupt("job", "run", str(job))
        self.assertEqual(path.read_bytes(), b"payload")
        self.assertFalse(marker.exists())
        self.assertEqual(len(waiting), 3)
        self.assertFalse(list(self.source.glob("*.cloudy")))
        self.assertTrue(all(p.read_bytes() == b"queued" for p in others))
        stall["method"] = ""
        self.assertEqual(run_job(self.state, job)["archived"], 8)
        stall["method"] = "GET"
        entered.clear()
        release.clear()
        interrupt("restore", str(marker))
        self.assertTrue(marker.exists())
        self.assertFalse(path.exists())
        self.assertFalse(list(self.source.glob(".cloudy-restore-*")))
        stall["method"] = ""
        restore(self.state, marker)
        self.assertEqual(path.read_bytes(), b"payload")
