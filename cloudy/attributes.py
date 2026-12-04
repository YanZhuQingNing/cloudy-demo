"""Filesystem metadata that can be restored along with the main data stream."""
import base64
import ctypes
import os
from pathlib import Path
import stat
import time


def windows_streams(path):
    from ctypes import wintypes

    class Stream(ctypes.Structure):
        _fields_ = [("size", ctypes.c_longlong), ("name", ctypes.c_wchar * 296)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    first, following = kernel.FindFirstStreamW, kernel.FindNextStreamW
    first.argtypes = (wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(Stream), wintypes.DWORD)
    first.restype = wintypes.HANDLE
    following.argtypes = (wintypes.HANDLE, ctypes.POINTER(Stream))
    info = Stream()
    handle = first(str(path), 0, ctypes.byref(info), 0)
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error == 38:
            return {}
        raise ctypes.WinError(error)
    names = {}
    try:
        while True:
            if info.name != "::$DATA":
                names[info.name] = info.size
            if not following(handle, ctypes.byref(info)):
                error = ctypes.get_last_error()
                if error != 38:
                    raise ctypes.WinError(error)
                return names
    finally:
        kernel.FindClose(wintypes.HANDLE(handle))


ZONE = ":Zone.Identifier:$DATA"
MAX_ZONE = 8192


def metadata(path, info, capture=False):
    if os.name != "nt":
        for attr in os.listxattr(path, follow_symlinks=False):
            if attr.startswith(("user.", "system.posix_acl", "security.capability", "trusted.")):
                raise ValueError(f"扩展属性 {attr}")
        return {}
    flags = info.st_file_attributes
    for bit, name in ((0x4000, "EFS 加密"), (0x1000, "离线占位"), (0x400, "重解析点")):
        if flags & bit:
            raise ValueError(name)
    extra = {}
    if flags & 1:
        if stat.S_ISDIR(info.st_mode):
            raise ValueError("只读目录")
        extra["readonly"] = True
    for name, length in windows_streams(path).items():
        if stat.S_ISDIR(info.st_mode) or name != ZONE or not 0 <= length <= MAX_ZONE:
            raise ValueError(f"NTFS 数据流 {name}（{length} 字节）")
        if capture:
            with open(str(path) + ZONE, "rb") as stream:
                data = stream.read(MAX_ZONE + 1)
            if len(data) != length:
                raise ValueError(f"读取期间下载来源标记发生变化：{path}")
            extra["zone"] = base64.b64encode(data).decode("ascii")
    return extra


def apply_metadata(path, meta):
    extra = meta.get("windows", {})
    if "zone" in extra:
        if os.name != "nt":
            raise ValueError("此文件带有 Windows 下载来源标记，请在支持 NTFS 数据流的卷还原")
        data = base64.b64decode(extra["zone"], validate=True)
        with open(str(path) + ZONE, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        with open(str(path) + ZONE, "rb") as f:
            if f.read(MAX_ZONE + 1) != data:
                raise ValueError("下载来源标记还原校验失败")
    os.utime(path, ns=(time.time_ns(), meta["mtime"]))
    if os.name != "nt":
        os.chmod(path, meta["mode"] & 0o777)
    elif extra.get("readonly"):
        os.chmod(path, stat.S_IREAD)


def unlink_verified(path, extra):
    path = Path(path)
    readonly = os.name == "nt" and extra.get("readonly")
    if readonly:
        path.chmod(stat.S_IWRITE)
    try:
        path.unlink()
    except BaseException:
        if readonly and path.exists():
            path.chmod(stat.S_IREAD)
        raise
