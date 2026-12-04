"""Run the upstream OpenList binary as a separate local service."""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
import zipfile
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .state import lock


VERSION = "v4.2.10"
ASSETS = {
    ("Windows", "amd64"): ("openlist-windows-amd64.zip", "e5317fb186a541558421ffebd4b0b9579d0292f9e884025f0b85994bbf6c7c81"),
    ("Linux", "amd64"): ("openlist-linux-amd64.tar.gz", "060dee6fc8adfa79688a35760d218581a64b00cd10359edec097a8de82cef849"),
    ("Linux", "arm64"): ("openlist-linux-arm64.tar.gz", "7a66e2db1beb761cae38f7b7af4ca9c780adccef647d7919adcda9fc25bf45a0"),
}
BASE = "http://127.0.0.1:5244"


def api(base, path, data, token=""):
    response = requests.post(base + "/api/" + path, json=data, timeout=(8, 100),
                             headers={"Authorization": token} if token else {}, allow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f"OpenList {path} 返回 HTTP {response.status_code}")
    result = response.json()
    if result.get("code") != 200:
        # Upstream errors may contain provider URLs and credential query strings.
        raise ValueError(f"OpenList {path} 失败（{result.get('code')}）。请在本机管理页查看存储状态及授权。")
    return result.get("data")


def provider_settings(kind, credential, root):
    if not credential.strip():
        raise ValueError("请填写网盘授权信息")
    if kind == "quark":
        return "Quark", {"cookie": credential.strip(), "root_folder_id": root or "0", "order_by": "none", "order_direction": "asc"}
    if kind == "baidu":
        return "BaiduNetdisk", {"refresh_token": credential.strip(), "root_folder_path": root or "/",
                                "order_by": "name", "order_direction": "asc", "download_api": "official",
                                "use_online_api": True, "api_url_address": "https://api.oplist.org/baiduyun/renewapi",
                                "upload_api": "https://d.pcs.baidu.com", "use_dynamic_upload_api": True,
                                "upload_thread": "3", "upload_timeout": 60}
    raise ValueError("请选择百度或夸克网盘")


def register_dav_user(state, base, token, name, kind, mount):
    # Limit this service account to the new mount. Cloudy only retains its DAV credentials.
    user, password = "cloudy-" + secrets.token_hex(8), secrets.token_urlsafe(32)
    permissions = (1 << 3) | (1 << 7) | (1 << 8) | (1 << 9)
    api(base, "admin/user/create", {"username": user, "password": password, "role": 0,
                                    "base_path": mount, "permission": permissions}, token)
    state.save_profile(name, kind, base + "/dav", user, password)


def connect(state, name, kind, admin, password, credential, root="", otp=""):
    if not re.fullmatch(r"[\w-]{1,64}", name) or any(p["name"] == name for p in state.profiles()):
        raise ValueError("请使用尚未占用的目标名称（字母、数字、短横线或下划线）")
    driver, addition = provider_settings(kind, credential, root.strip())
    base = launch(state)
    token = api(base, "auth/login", {"username": admin, "password": password, "otp_code": otp})["token"]
    mount = "/cloudy-" + name
    api(base, "admin/storage/create", {"mount_path": mount, "driver": driver, "addition": json.dumps(addition),
                                       "cache_expiration": 0, "web_proxy": True, "webdav_policy": "native_proxy"}, token)
    register_dav_user(state, base, token, name, kind, mount)
    remote = state.target(name)
    try:
        return remote.probe()
    finally:
        remote.close()


def install(state, archive=None):
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    if (platform.system(), arch) not in ASSETS:
        raise ValueError("此架构请自行安装 OpenList，或接入已有网关")
    name, digest = ASSETS[platform.system(), arch]
    folder = state.home / "gateway" / VERSION
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / ("openlist.exe" if os.name == "nt" else "openlist")
    with lock(state.home / "gateway-install.lock", blocking=True):
        if exe.is_file() and archive is None:
            return exe
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            package = Path(archive).resolve() if archive else Path(tmp) / name
            if archive is None:
                url = f"https://github.com/OpenListTeam/OpenList/releases/download/{VERSION}/{name}"
                with requests.Session() as session:
                    session.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=.4)))
                    with session.get(url, timeout=(15, 90), stream=True) as resp:
                        resp.raise_for_status()
                        with package.open("wb") as f:
                            for block in resp.iter_content(1024 * 1024):
                                f.write(block)
            with package.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                    raise ValueError("OpenList 安装包 SHA-256 不匹配")
            candidate = Path(tmp) / exe.name
            if name.endswith(".zip"):
                with zipfile.ZipFile(package) as z, z.open(exe.name) as src, candidate.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
            else:
                with tarfile.open(package) as tar:
                    member = next(m for m in tar if m.isfile() and Path(m.name).name == exe.name)
                    with tar.extractfile(member) as src, candidate.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
            candidate.chmod(0o700)
            candidate.replace(exe)
    return exe


def gateway_command(state):
    exe = install(state)
    data = state.home / "gateway" / "data"
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = data / "config.json"
    if not config.exists():
        with config.open("x", encoding="utf-8") as f:
            json.dump({"scheme": {"address": "127.0.0.1", "http_port": 5244}}, f)
    return [str(exe), "server", "--data", str(data)]


def ready():
    try:
        response = requests.get(BASE + "/api/public/settings", timeout=1)
        return response.ok and response.json().get("code") == 200
    except (ValueError, requests.RequestException):
        return False


def launch(state):
    with lock(state.home / "gateway-launch.lock"):
        if ready():
            return BASE
        args = gateway_command(state)
        opts = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        with (state.home / "gateway" / "server.log").open("ab") as log:
            p = subprocess.Popen(args, cwd=state.home / "gateway", stdin=subprocess.DEVNULL, stdout=log, stderr=log, **opts)
        for _ in range(50):
            if ready():
                return BASE
            if p.poll() is not None:
                break
            time.sleep(.3)
        raise RuntimeError("网关未就绪，请查看 gateway/server.log")


def ensure_for_job(state, job):
    # Resume a previously configured bundled gateway after boot. External
    # gateways and local-folder jobs have their own lifecycle.
    if not (state.home / "gateway/data/config.json").is_file():
        return
    targets = job.get("targets", [job["target"]])
    for profile in state.profiles():
        if profile["name"] in targets and profile["kind"] != "local":
            url = urlsplit(profile["endpoint"])
            if url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1") and url.port == 5244:
                launch(state)
                return
