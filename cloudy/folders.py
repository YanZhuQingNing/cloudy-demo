"""Archive immediate children individually, keeping each directory together."""
import base64
import ctypes
import io
import json
import os
from pathlib import Path
import platform
import stat
import tempfile
import threading
import time

from . import packed, transfers
from .packed import RecentFile
from .replicas import ReplicaReader
from .attributes import apply_metadata, metadata, unlink_verified
from .archive import (PACKED_DIRECTORY, SUFFIX, child_entries, eligible_file, ensure_atime, file_digest,
                      ignored, publish_bytes, read_archive, regular, stable)
from .state import flush_dir
from .load import ScanDeferred
from .volumes import linux_mounts, skip_volume_entry


class ObjectBatch:
    """Track only newly created random object names, until the recovery marker is committed."""
    def __init__(self, pool, source):
        self.pool = pool
        self.source = source
        self.written = []
        self.guard = threading.Lock()

    def put(self, name, data):
        self.pool.remote().put(name, data)
        with self.guard:
            self.written.append(name)

    def get(self, name, limit):
        return self.pool.remote().get(name, limit)

    def cancel(self):
        errors = []
        for name in self.written:
            try:
                self.pool.remote().remove_object(name)
            except OSError as exc:
                errors.append(str(exc))
        if errors:
            raise OSError(f"{len(errors)} 个未提交的网盘对象清理失败：{errors[0]}")

    def __enter__(self):
        return self

    def __exit__(self, kind, original, tb):
        if (isinstance(original, Exception) and not isinstance(original, transfers.Cancelled)
                and self.source.exists() and not os.path.lexists(str(self.source) + SUFFIX)):
            try:
                self.cancel()
            except OSError as cleanup:
                raise OSError(f"{original}；清理未提交分块时另遇到：{cleanup}") from original


def rename_new(source, destination):
    """Atomically publish a tree without replacing even an empty destination directory."""
    if os.name == "nt":
        os.rename(source, destination)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    args = (-100, os.fsencode(source), -100, os.fsencode(destination), 1)  # AT_FDCWD, RENAME_NOREPLACE
    if hasattr(libc, "renameat2"):
        rc = libc.renameat2(*args)
    else:
        number = {"x86_64": 316, "aarch64": 276}.get(platform.machine())
        if number is None:
            raise OSError("此系统缺少安全发布目录所需的 renameat2")
        rc = libc.syscall(number, *args)
    if rc != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


def snapshot(root, device, cutoff=None, checkpoint=None):
    entries = {}
    mounts = linux_mounts() if os.name != "nt" else set()
    pending = [root]
    while pending:
        transfers.checkpoint()
        if checkpoint:
            checkpoint()
        path = pending.pop()
        info = path.lstat()
        rel = path.relative_to(root).as_posix()
        if (info.st_dev != device or (path != root and path in mounts) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError(f"目录包含链接或挂载边界：{path}")
        if path != root and ignored(path.name):
            raise ValueError(f"目录已有归档标记或暂存项：{path}")
        if stat.S_ISDIR(info.st_mode):
            if path != root and os.path.ismount(path):
                raise ValueError(f"子树包含挂载点：{path}")
            try:
                ensure_atime(path)
            except ValueError as exc:
                raise ValueError(f"无法可靠判断访问时间，已保留整个目录：{path}") from exc
            pending.extend(Path(e.path) for e in reversed(child_entries(path)))
        else:
            if cutoff is not None and max(info.st_atime_ns, info.st_mtime_ns) >= cutoff:
                raise RecentFile(f"近期访问或修改：{rel}")
            if not regular(info):
                why = f"硬链接数量 {info.st_nlink}" if info.st_nlink > 1 else "特殊文件类型"
                raise ValueError(f"{why}，已保留整个目录 · {path}")
        try:
            metadata(path, info)
        except (ValueError, OSError) as exc:
            raise ValueError(f"{exc}，已保留整个目录 · {path}") from exc
        entries[rel] = info
    if not stat.S_ISDIR(entries["."].st_mode):
        raise ValueError(f"子目录已经被替换：{root}")
    return entries


def check_snapshot(root, original, device, cutoff, observed_reads, moved=False):
    current = snapshot(root, device)
    if current.keys() != original.keys():
        raise ValueError(f"目录内容列表发生变化：{root}")
    for name, info in current.items():
        old = original[name]
        # Renaming the root updates its POSIX ctime.
        fields = 4 if moved and name == "." else 5
        if stat.S_ISREG(info.st_mode) and info.st_atime_ns >= cutoff and info.st_atime_ns != observed_reads.get(name):
            raise RecentFile(f"扫描后被访问：{name}")
        if stable(info)[:fields] != stable(old)[:fields]:
            raise ValueError(f"条目发生变化：{root / name}")


def archive_group(state, pool, job, root, entries, device, cutoff):
    with ObjectBatch(pool, root) as batch:
        return archive_directory(state, batch, job, root, entries, device, cutoff)


def archive_directory(state, remote, job, root, entries, device, cutoff):
    files, dirs, observed_reads = {}, {}, {}
    check_snapshot(root, entries, device, cutoff, observed_reads)
    meta, record = packed.write(state, remote, job, root, entries, cutoff, files, dirs, observed_reads)
    check_snapshot(root, entries, device, cutoff, observed_reads)
    marker = root.with_name(root.name + SUFFIX)
    holding = root.with_name(".cloudy-hold-" + meta["id"])
    transfers.checkpoint(True)
    publish_bytes(marker, record)
    try:
        rename_new(root, holding)
    except OSError:
        marker.unlink()
        raise
    try:
        check_snapshot(holding, entries, device, cutoff, observed_reads, moved=True)
        for name, member in files.items():
            path = holding / name
            if path.lstat().st_atime_ns != observed_reads[name]:
                raise RecentFile(f"释放前被访问：{name}")
            with path.open("rb") as f:
                if file_digest(f) != member["sha256"]:
                    raise ValueError(f"释放前内容校验失败：{name}")
            if metadata(path, path.lstat(), capture=True) != member.get("windows", {}):
                raise ValueError(f"释放前文件属性或下载来源标记已变化：{name}")
            observed_reads[name] = path.lstat().st_atime_ns
        check_snapshot(holding, entries, device, cutoff, observed_reads, moved=True)
        transfers.checkpoint(True)
    except Exception:
        rename_new(holding, root)
        marker.unlink()
        flush_dir(root.parent)
        raise
    # Remove only entries we actually backed up. Unexpected new files survive
    # an interrupted cleanup in the holding directory, alongside the marker.
    transfers.progress(root, "释放已归档目录")
    for name in files:
        transfers.checkpoint()
        path = holding / name
        now = path.lstat()
        if stable(now) != stable(entries[name]) or now.st_atime_ns != observed_reads[name]:
            raise ValueError(f"暂存文件发生变化，已保留：{path}")
        unlink_verified(path, files[name].get("windows", {}))
    for name in reversed(dirs):
        transfers.checkpoint()
        (holding / name).rmdir()
    flush_dir(root.parent)
    return marker


def directory_candidates(job, result, error, checkpoint=None, exclusions=None):
    root = Path(job["root"])
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("任务目录已移动或变为链接")
    device = root.stat().st_dev
    cutoff = time.time_ns() - job["days"] * 86400 * 10**9
    excluded_units = {}
    for rule in job["exclusions"]:
        first = Path(rule).parts[0]
        excluded_units.setdefault(root / first, root / rule)
    try:
        ensure_atime(root)
    except (OSError, ValueError) as exc:
        error(root, exc)
        return result
    mounts = linux_mounts() if os.name != "nt" else set()
    for entry in child_entries(root):
        child = Path(entry.path)
        transfers.progress(child, "筛选归档项")
        if checkpoint:
            checkpoint()
        try:
            if exclusions is not None and skip_volume_entry(child.name, exclusions):
                result["skipped"].append({"directory": str(child), "reason": "卷保留项或 Cloudy 程序所在位置"})
                continue
            s = child.lstat()
            rule = excluded_units.get(child)
            if rule is not None and (stat.S_ISDIR(s.st_mode) or rule == child):
                result["skipped"].append({"directory": str(child), "reason": f"任务已排除 {rule}"})
                continue
            if exclusions is not None and getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_SYSTEM:
                continue
            if ignored(child.name) or getattr(s, "st_file_attributes", 0) & 0x400:
                continue
            if not stat.S_ISDIR(s.st_mode):
                if s.st_dev == device and child not in mounts and eligible_file(child, s, job["policy"], cutoff):
                    yield child, s, None
                continue
            if child in mounts or os.path.ismount(child) or os.path.lexists(str(child) + SUFFIX):
                raise ValueError("挂载边界或同名恢复标记")
            entries = snapshot(child, device, cutoff, checkpoint)
            if not any(stat.S_ISREG(s.st_mode) for s in entries.values()):
                continue
            yield child, s, (entries, device, cutoff)
        except RecentFile as exc:
            result["skipped"].append({"directory": str(child), "reason": str(exc)})
        except (ScanDeferred, transfers.Cancelled):
            raise
        except Exception as exc:
            error(child, exc)
    return result


def member_path(root, name):
    parts = name.split("/")
    if any(p in ("", ".", "..") or Path(p).anchor for p in parts):
        raise ValueError("目录清单中包含无效路径")
    if os.name == "nt" and any("\\" in p or ":" in p or p.endswith((".", " ")) or Path(p).is_reserved() for p in parts):
        raise ValueError("目录清单中包含不适用于 Windows 的路径")
    return root.joinpath(*parts)


def restore_directory(state, marker, dest, aid, meta, remote):
    reader = None
    if meta.get("layout") == PACKED_DIRECTORY:
        reader = packed.Reader(state, remote, meta)
        tree = reader.read_index()
    else:
        index = io.BytesIO()
        read_archive(remote, base64.b64decode(meta["key"]), aid, meta, index)
        tree = json.loads(index.getvalue())
    with tempfile.TemporaryDirectory(prefix=".cloudy-restore-", dir=dest.parent) as tmp:
        staging = Path(tmp) / "tree"
        staging.mkdir()
        for name in tree["directories"]:
            transfers.checkpoint()
            if name != ".":
                member_path(staging, name).mkdir()
        for name, member in tree["files"].items():
            path = member_path(staging, name)
            transfers.progress(dest / name, "恢复文件")
            with path.open("xb") as f:
                if reader is None:
                    read_archive(remote, base64.b64decode(member["key"]), member["id"], member, f)
                else:
                    reader.copy_member(f, member)
                f.flush()
                os.fsync(f.fileno())
            apply_metadata(path, member)
        if reader is not None and reader.consumed != reader.offset:
            raise ValueError("目录数据存在未对应文件的内容")
        for name, info in reversed(tree["directories"].items()):
            transfers.checkpoint()
            path = staging if name == "." else member_path(staging, name)
            flush_dir(path)
            os.utime(path, ns=(time.time_ns(), info["mtime"]))
            if os.name != "nt":
                path.chmod(info["mode"] & 0o777)
        transfers.checkpoint(True)
        rename_new(staging, dest)
        flush_dir(dest.parent)
    marker.unlink()
    flush_dir(dest.parent)
    detail = remote.targets[0] if isinstance(remote, ReplicaReader) else meta["target"]
    holding = dest.with_name(".cloudy-hold-" + aid)
    if os.path.lexists(holding):
        detail += f" · 同时保留了中断时的本地暂存目录 {holding}"
    state.log("restore", dest, detail)
    return f"{dest}（{detail}）" if os.path.lexists(holding) else str(dest)
