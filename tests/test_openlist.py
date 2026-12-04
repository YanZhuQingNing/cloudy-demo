"""Set CLOUDY_OPENLIST_BIN to a stock OpenList executable for the gateway integration test."""
import json
import hashlib
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time
import unittest

import requests

from cloudy.archive import restore, run_job
from cloudy.gateway import provider_settings, register_dav_user
from cloudy.state import State
from unittest.mock import patch


@unittest.skipUnless(os.getenv("CLOUDY_OPENLIST_BIN"), "requires a real OpenList executable")
class OpenListTest(unittest.TestCase):
    def test_live_gateway(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "gateway"
            data.mkdir()
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            (data / "config.json").write_text(json.dumps({"scheme": {"address": "127.0.0.1", "http_port": port}}))
            exe = os.environ["CLOUDY_OPENLIST_BIN"]
            password = secrets.token_hex(16)
            args = ["--data", str(data)]
            proc = subprocess.Popen([exe, "server", *args], cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                for _ in range(80):
                    try:
                        requests.get(base + "/api/public/settings", timeout=1).raise_for_status()
                        break
                    except requests.RequestException:
                        time.sleep(.2)
                credentials = {"username": "admin", "password": password}
                setup = requests.post(base + "/api/public/init/setup", json=credentials, timeout=5).json()
                self.assertEqual(setup["code"], 200, setup.get("message"))
                login = requests.post(base + "/api/auth/login", json=credentials, timeout=5).json()
                self.assertEqual(login["code"], 200, login.get("message"))
                auth = {"Authorization": login["data"]["token"]}
                installed = requests.get(base + "/api/admin/driver/names", headers=auth, timeout=10).json()
                self.assertIn("BaiduNetdisk", installed["data"])
                self.assertIn("Quark", installed["data"])
                state = State(root / "state")
                for kind in ("baidu", "quark"):
                    driver, addition = provider_settings(kind, "schema-check-only", "")
                    schema = requests.get(base + "/api/admin/driver/info", params={"driver": driver}, headers=auth, timeout=10).json()
                    declared = {item["name"] for item in schema["data"]["additional"]}
                    self.assertTrue(set(addition) <= declared, set(addition) - declared)
                    # Use an isolated Local driver behind real OpenList. No provider credentials are simulated.
                    backing = root / f"objects-{kind}"
                    backing.mkdir()
                    payload = {"mount_path": "/" + kind, "driver": "Local", "addition": json.dumps({"root_folder_path": str(backing)}),
                               "cache_expiration": 0, "web_proxy": True, "webdav_policy": "native_proxy"}
                    made = requests.post(base + "/api/admin/storage/create", headers=auth, json=payload, timeout=10).json()
                    self.assertEqual(made["code"], 200, made.get("message"))
                    register_dav_user(state, base, auth["Authorization"], kind, kind, "/" + kind)
                    remote = state.target(kind)
                    try:
                        remote.probe()
                    finally:
                        remote.close()
                    source = root / f"source-{kind}"
                    source.mkdir()
                    job = state.add_job(source, kind, days=1, policy="mtime", chunk=1)
                    path = source / "网盘测试.bin"
                    content = os.urandom(1024**2 + 113)
                    path.write_bytes(content)
                    old = time.time() - 2 * 86400
                    os.utime(path, (old, old))
                    result = run_job(state, job)
                    self.assertEqual(result["archived"], 1, result)
                    self.assertFalse(path.exists())
                    restore(state, str(path) + ".cloudy")
                    self.assertEqual(path.read_bytes(), content)
                # Both profiles use /dav with different account roots. Exercise the
                # actual cancellable DAV subprocess path with a part above 64 MiB.
                source = root / "mirrored"
                folder = source / "game"
                folder.mkdir(parents=True)
                path = folder / "large.dat"
                digest = hashlib.sha256()
                block = secrets.token_bytes(1024**2)
                with path.open("wb") as out:
                    for _ in range(65):
                        out.write(block)
                        digest.update(block)
                os.utime(path, (old, old))
                job = state.add_job(source, ["quark", "baidu"], days=1, chunk=256, granularity="directory")
                with patch("cloudy.folders.ensure_atime"):
                    result = run_job(state, job)
                self.assertEqual((result["archived"], result["errors"]), (1, []))
                first, = (root / "objects-quark").glob("game--*.bin")
                replica = root / "objects-baidu" / first.name
                self.assertGreater(first.stat().st_size, 64 * 1024**2)
                with first.open("rb") as a, replica.open("rb") as b:
                    self.assertEqual(hashlib.file_digest(a, "sha256").digest(), hashlib.file_digest(b, "sha256").digest())
                first.unlink()
                restore(state, str(folder) + ".cloudy")
                with path.open("rb") as restored:
                    self.assertEqual(hashlib.file_digest(restored, "sha256").digest(), digest.digest())
            finally:
                proc.terminate()
                proc.wait(timeout=15)
