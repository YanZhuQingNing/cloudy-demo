import ipaddress
import hashlib
import os
from pathlib import Path
import uuid
import time
from urllib.parse import quote, urlsplit

import requests

from .state import flush_dir


KINDS = {"quark": "夸克网盘", "baidu": "百度网盘", "webdav": "其他 WebDAV", "local": "本地演示"}


def validate_endpoint(kind, endpoint):
    if kind not in KINDS or not endpoint.strip():
        raise ValueError("请选择目标类型并填写地址")
    if kind == "local":
        return str(Path(endpoint).expanduser().resolve())
    url = urlsplit(endpoint.strip())
    if not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("请填写不含凭据和查询参数的 WebDAV 目录 URL")
    local = url.hostname == "localhost"
    try:
        local |= ipaddress.ip_address(url.hostname).is_loopback
    except ValueError:
        pass
    if url.scheme != "https" and not (url.scheme == "http" and local):
        raise ValueError("远程 WebDAV 请使用 HTTPS，本机可使用 HTTP")
    return endpoint.strip().rstrip("/")


class Storage:
    """Opaque, immutable archive objects in a local folder or an existing DAV collection."""
    def __init__(self, kind, endpoint, user="", password=""):
        self.kind, self.endpoint = kind, endpoint
        self.http = requests.Session()
        if user:
            self.http.auth = (user, password)
        self.http.headers.update({"Cache-Control": "no-cache", "Accept-Encoding": "identity"})

    def close(self):
        self.http.close()

    def request(self, method, name, **kwargs):
        try:
            response = self.http.request(method, self.endpoint + "/" + quote(name, safe=""), timeout=(10, 120),
                                         allow_redirects=method == "GET", **kwargs)
        except requests.RequestException as exc:
            raise OSError(f"WebDAV {method} 连接失败 ({type(exc).__name__})") from None
        if not 200 <= response.status_code < 300:
            response.close()
            raise DavError(method, name, response.status_code)
        return response

    def put(self, name, data):
        if self.kind == "local":
            with (Path(self.endpoint) / name).open("xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            flush_dir(self.endpoint)
        else:
            self._put_dav(name, data, lambda: self.get(name, len(data)) == data)

    def _put_dav(self, name, data, matches):
        for attempt in range(3):
            if hasattr(data, "seek"):
                data.seek(0)
            try:
                self.request("PUT", name, data=data, headers={"Content-Type": "application/octet-stream"}).close()
                return
            except DavError as exc:
                if exc.status not in (429, 500, 502, 503, 504):
                    raise
                # A gateway may have committed the object before returning an error.
                try:
                    if matches():
                        return
                except (OSError, ValueError, requests.RequestException):
                    pass
                if attempt == 2:
                    raise
                time.sleep(1 + attempt)

    def _download_to(self, name, limit, consume):
        total = 0
        with self.request("GET", name, stream=True) as response:
            for block in response.iter_content(1024 * 1024):
                total += len(block)
                if total > limit:
                    raise ValueError("远端对象超过预期大小")
                consume(block)

    def put_file(self, name, path):
        with open(path, "rb") as stream:
            def matches():
                stream.seek(0)
                expected = hashlib.file_digest(stream, "sha256").digest()
                digest = hashlib.sha256()
                self._download_to(name, os.fstat(stream.fileno()).st_size, digest.update)
                return digest.digest() == expected
            self._put_dav(name, stream, matches)

    def get_file(self, name, limit, path):
        with open(path, "wb") as stream:
            self._download_to(name, limit, stream.write)

    def get(self, name, limit):
        if self.kind == "local":
            with (Path(self.endpoint) / name).open("rb") as f:
                data = f.read(limit + 1)
        else:
            with self.request("GET", name, stream=True) as response:
                data = response.raw.read(limit + 1, decode_content=True)
        if len(data) > limit:
            raise ValueError("远端对象超过预期大小")
        return data

    def probe(self):
        name = "cloudy-probe-" + uuid.uuid4().hex + ".bin"
        challenge = os.urandom(64)
        self.put(name, challenge)
        if self.get(name, len(challenge)) != challenge:
            raise ValueError("网盘回读校验失败")
        self.remove_object(name)
        return "写入、回读和清理成功"

    def remove_object(self, name):
        if self.kind == "local":
            (Path(self.endpoint) / name).unlink()
        else:
            self.request("DELETE", name).close()


class DavError(OSError):
    def __init__(self, method, name, status):
        self.status = status
        super().__init__(f"WebDAV {method} 返回 HTTP {status} · {name}")
