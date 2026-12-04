import base64
from contextlib import closing, contextmanager, ExitStack
import hashlib
from itertools import groupby
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .state import flush_dir, lock, overlaps
from . import transfers
from .pipeline import analyzed, UploadPool
from .replicas import ReplicaReader, target_fields, verified_read
from .attributes import apply_metadata, metadata, unlink_verified
from .volumes import linux_mounts, root_exclusions, skip_volume_entry, source_volume


SUFFIX = ".cloudy"
MAX_MARKER = 65536
PACKED_DIRECTORY = "cloudy/directory-3"
MIB = 1024 * 1024


def encode(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()


def encrypt(key, aad, value):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, value, aad.encode())


def decrypt(key, aad, value):
    try:
        return AESGCM(key).decrypt(value[:12], value[12:], aad.encode())
    except (ValueError, InvalidTag):
        raise ValueError("密钥错误、对象损坏或分块顺序不符") from None


def stable(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def regular(s):
    return stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and not getattr(s, "st_file_attributes", 0) & 0x400


def ignored(name):
    return name.lower().endswith(SUFFIX) or name.lower().startswith(".cloudy-")


def plain_file(path, s):
    try:
        metadata(path, s)
        return True
    except ValueError:
        return False


def eligible_file(path, info, policy, cutoff):
    last_used = max(info.st_atime_ns, info.st_mtime_ns) if policy == "both" else info.st_mtime_ns
    return (regular(info) and last_used < cutoff and not os.path.lexists(str(path) + SUFFIX)
            and plain_file(path, info))


def ensure_atime(path):
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
                value = winreg.QueryValueEx(k, "NtfsDisableLastAccessUpdate")[0]
        except OSError:
            value = 1
        import ctypes
        vol = ctypes.create_unicode_buffer(32768)
        fs = ctypes.create_unicode_buffer(64)
        api = ctypes.windll.kernel32
        ok = api.GetVolumePathNameW(str(path), vol, len(vol)) and api.GetVolumeInformationW(
            vol, None, 0, None, None, None, fs, len(fs))
        if value & 1 or not ok or fs.value != "NTFS" or api.GetDriveTypeW(vol) == 4:
            raise ValueError("此卷无法确认可靠的 NTFS 访问时间，请显式选择仅按修改时间")
    else:
        # Use the most specific mount, including bind mounts and nested filesystems.
        mounts = []
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields = line.split()
            name = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
            mount = Path(name)
            if path == mount or mount in path.parents:
                mounts.append((len(mount.parts), fields[5].split(",")))
        if not mounts or "noatime" in max(mounts, key=lambda v: v[0])[1]:
            raise ValueError("此目录缺少可靠的访问时间，请显式选择仅按修改时间")


def child_entries(directory):
    # Snapshot names before any uploader can rename entries in this directory.
    # Scandir yields incrementally, so a large directory can still be stopped.
    entries = []
    with os.scandir(directory) as source:
        for entry in source:
            transfers.checkpoint()
            entries.append(entry)
    return sorted(entries, key=lambda entry: entry.name)


def candidates(job, on_error, checkpoint=None, exclusions=None):
    root = Path(job["root"])
    excluded_dirs = {root / name for name in job.get("exclusions", ())}
    if not root.is_dir() or root.is_symlink() or root.resolve() != root:
        raise ValueError("任务目录已移动、不可访问或变为链接")
    cutoff = time.time_ns() - job["days"] * 86400 * 10**9
    device = root.stat().st_dev
    mounts = linux_mounts() if os.name != "nt" else set()
    pending = [root]
    while pending:
        folder = pending.pop()
        transfers.progress(folder, "扫描")
        try:
            if folder.resolve(strict=True) != folder:
                on_error(folder, ValueError("目录路径已变化"))
                continue
            if job["policy"] == "both":
                ensure_atime(folder)
            entries = child_entries(folder)
        except OSError as exc:
            on_error(folder, exc)
            continue
        kept = []
        for entry in entries:
            if checkpoint:
                checkpoint()
            if ignored(entry.name) or (folder == root and exclusions is not None and skip_volume_entry(entry.name, exclusions)):
                continue
            path = Path(entry.path)
            if path in excluded_dirs:
                continue
            try:
                s = path.lstat()
                if s.st_dev != device or path in mounts:
                    continue
                if exclusions is not None and folder == root and getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_SYSTEM:
                    continue
                if stat.S_ISDIR(s.st_mode) and not getattr(s, "st_file_attributes", 0) & 0x400:
                    kept.append(path)
                elif eligible_file(path, s, job["policy"], cutoff):
                    yield path, s
            except OSError as exc:
                on_error(path, exc)
        pending.extend(reversed(kept))


def publish(temp, dest):
    # Atomic create-if-absent. A concurrent user's file always wins.
    os.link(temp, dest)
    flush_dir(dest.parent)


def publish_bytes(dest, data):
    if len(data) > MAX_MARKER:
        raise ValueError("恢复标记超过可读取大小，已保留原件")
    fd, tmp = tempfile.mkstemp(prefix=".cloudy-tmp-", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        publish(tmp, dest)
    finally:
        os.unlink(tmp)


def label(text, limit=68):
    text = re.sub(r'[^\w.()\- ]', '_', text).strip(' .')
    return text.encode('utf-8')[:limit].decode('utf-8', 'ignore').rstrip(' .') or "archive"


def object_name(archive_id, index, prefix=""):
    return f"{prefix or 'cloudy'}-{archive_id}-{index}.bin"


def file_digest(stream):
    digest = hashlib.sha256()
    while data := stream.read(MIB):
        transfers.checkpoint()
        digest.update(data)
    return digest.hexdigest()


def read_archive(remote, key, archive_id, meta, output=None):
    digest = hashlib.sha256()
    total = 0
    for index in range(meta["count"]):
        expected = min(meta["chunk"], meta["size"] - total)
        name = object_name(archive_id, index, meta.get("prefix", ""))
        def decode(raw):
            data = decrypt(key, name, raw)
            if len(data) != expected:
                raise ValueError("分块长度错误")
            return data
        data = verified_read(remote, name, expected + 28, decode)
        digest.update(data)
        if output is not None:
            output.write(data)
        total += len(data)
    if total != meta["size"] or digest.hexdigest() != meta["sha256"]:
        raise ValueError("整文件 SHA-256 校验失败")


def upload_stream(remote, stream, chunk, prefix="", source_size=None):
    aid = uuid.uuid4().hex
    file_key = os.urandom(32)
    digest = hashlib.sha256()
    count, total = 0, 0
    read_size = chunk if source_size is None else min(chunk, max(1, source_size))
    while data := stream.read(read_size):
        if source_size is not None and total + len(data) > source_size:
            raise ValueError("上传期间源文件变大，已保留原件")
        name = object_name(aid, count, prefix)
        remote.put(name, encrypt(file_key, name, data))
        digest.update(data)
        total += len(data)
        count += 1
    return dict(id=aid, size=total, count=count, chunk=chunk, sha256=digest.hexdigest(), prefix=prefix,
                key=base64.b64encode(file_key).decode())


def upload_file(remote, path, before, chunk, prefix):
    transfers.progress(path, "读取源文件")
    extra = metadata(path, before, capture=True)
    with path.open("rb") as f:
        if stable(os.fstat(f.fileno())) != stable(before):
            raise ValueError("文件在扫描后发生变化")
        meta = upload_stream(remote, f, chunk, prefix, before.st_size)
        if meta["size"] != before.st_size or stable(os.fstat(f.fileno())) != stable(before):
            raise ValueError("上传期间文件发生变化")
    meta.update(mode=stat.S_IMODE(before.st_mode), atime=before.st_atime_ns, mtime=before.st_mtime_ns)
    if extra:
        meta["windows"] = extra
    return meta


def verified_marker(state, remote, meta):
    aid = meta["id"]
    manifest = object_name(aid, "manifest")
    envelope = encrypt(state.key, manifest, encode(meta))
    manifest = object_name(aid, "manifest", meta.get("prefix", ""))
    remote.put(manifest, envelope)
    if remote.get(manifest, len(envelope)) != envelope:
        raise ValueError("网盘清单回读校验失败")
    read_archive(remote, base64.b64decode(meta["key"]), aid, meta)
    fmt = "cloudy/directory-2" if meta.get("kind") == "directory" else "cloudy/2"
    return encode(dict(format=fmt, id=aid, manifest=base64.b64encode(envelope).decode()))


def archive_one(state, remote, job, path, before):
    transfers.checkpoint()
    if path.resolve(strict=True) != path or not eligible_file(path, path.lstat(), job["policy"],
            time.time_ns() - job["days"] * 86400 * 10**9):
        raise ValueError("排队期间文件状态已变化，已保留原件")
    meta = upload_file(remote, path, before, job["chunk"] * MIB, label(path.name))
    meta.update(name=path.name, **target_fields(job))
    aid = meta["id"]
    record = verified_marker(state, remote, meta)
    if stable(path.lstat()) != stable(before):
        raise ValueError("回读期间文件发生变化，已保留原件")
    marker = Path(str(path) + SUFFIX)
    transfers.progress(path, "提交归档")
    transfers.checkpoint(True)
    publish_bytes(marker, record)
    # Move the current directory entry aside before unlinking. If it was swapped for
    # another inode or changed while verifying, return it without overwriting a new file.
    holding = path.with_name(".cloudy-hold-" + aid)
    try:
        os.rename(path, holding)
    except OSError:
        marker.unlink()
        raise
    try:
        moved = holding.lstat()
        if not regular(moved) or stable(moved)[:4] != stable(before)[:4]:
            raise ValueError("本地文件被替换，已中止释放")
        with holding.open("rb") as f:
            if file_digest(f) != meta["sha256"] or stable(os.fstat(f.fileno())) != stable(moved):
                raise ValueError("本地内容仍在变化，已中止释放")
        if metadata(holding, moved, capture=True) != meta.get("windows", {}):
            raise ValueError("本地属性或下载来源标记已变化，已中止释放")
        transfers.checkpoint(True)
    except BaseException:
        if not os.path.lexists(path):
            if os.name == "nt":
                os.rename(holding, path)
            else:
                publish(holding, path)
                holding.unlink()
            marker.unlink()
            flush_dir(path.parent)
        raise
    unlink_verified(holding, meta.get("windows", {}))
    flush_dir(path.parent)
    return marker


def run_job(state, job_id, preview=False, checkpoint=None, scheduled_job=None):
    with lock(state.home / "work.lock"):
        job = state.job(job_id, missing_ok=scheduled_job is not None)
        if scheduled_job is not None and (
                job is None or not job["scheduled"] or job["next_run"] > time.time() or
                (job["root"], job["volume"]) != (scheduled_job["root"], scheduled_job["volume"])):
            return None
        with transfers.tracking(state, "preview" if preview else "archive", job["root"], "、".join(job["targets"]), job_id) as transfer:
            def scan_check():
                transfer.check()
                if checkpoint:
                    checkpoint()
            result = _scan(state, job, preview, scan_check)
            if result["errors"]:
                transfer.detail = f"{len(result['errors'])} 项失败 · {result['errors'][0]}"
            return result


def _scan(state, job, preview, checkpoint):
    result = dict(candidates=0, bytes=0, archived=0, errors=[], files=[])
    def error(path, exc):
        result["errors"].append(f"{path} · {exc}")
        if not preview:
            state.log("error", path, exc)
    root = Path(job["root"])
    current = source_volume(root)
    if job["volume"] is not None and current != job["volume"]:
        raise ValueError("原数据卷未挂载或已更换，已停止扫描")
    exclusions = None
    if current is not None:
        protected = [state.home, *(Path(p["endpoint"]) for p in state.profiles() if p["kind"] == "local"),
                     *(Path(j["root"]) for j in state.jobs() if j["id"] != job["id"])]
        if any(overlaps(root, p) for p in protected):
            raise ValueError("数据卷与其他任务、状态目录或本地存储目标重叠")
        exclusions = root_exclusions(root)
    rules = job["exclusions"]
    if "." in rules:
        result["unit"] = "item" if job["granularity"] == "directory" else "file"
        result["skipped"] = [{"directory": str(root), "reason": "任务已排除整个源目录"}]
        return result
    if rules and job["granularity"] == "file":
        result["skipped"] = [{"directory": str(root / name), "reason": "任务设置的排除路径"} for name in rules]
    from .folders import directory_candidates, archive_group, ObjectBatch, RecentFile
    if job["granularity"] == "directory":
        result.update(unit="item", skipped=[])
        items = directory_candidates(job, result, error, checkpoint, exclusions)
    else:
        items = ((p, s, None) for p, s in candidates(job, error, checkpoint, exclusions))

    def account(item):
        path, info, tree = item
        result["candidates"] += 1
        result["bytes"] += info.st_size if tree is None else sum(s.st_size for s in tree[0].values() if stat.S_ISREG(s.st_mode))

    if preview:
        for item in items:
            account(item)
            result["files"].append(str(item[0]))
        return result

    def archive_file(item):
        path, before, _ = item
        with pool.file_buffers(before.st_size), ObjectBatch(pool, path) as batch:
            marker = archive_one(state, batch, job, path, before)
        state.log("archive", marker, targets_label)

    targets_label = "、".join(job["targets"])
    with UploadPool(state, job) as pool, analyzed(items, 2 if job["granularity"] == "directory" else pool.capacity) as ready:
        for is_tree, batch in groupby(ready, key=lambda item: item[2] is not None):
            if is_tree:
                for item in batch:
                    path, _, (entries, device, cutoff) = item
                    try:
                        marker = archive_group(state, pool, job, path, entries, device, cutoff)
                    except RecentFile as exc:
                        result["skipped"].append({"directory": str(path), "reason": str(exc)})
                    except transfers.Cancelled:
                        raise
                    except Exception as exc:
                        error(path, exc)
                    else:
                        account(item)
                        result["archived"] += 1
                        state.log("archive", marker, targets_label)
            else:
                with closing(pool.results(archive_file, batch)) as completed:
                    for item, future in completed:
                        account(item)
                        try:
                            future.result()
                        except transfers.Cancelled:
                            raise
                        except Exception as exc:
                            error(item[0], exc)
                        else:
                            result["archived"] += 1
    return result


def read_marker(state, marker):
    if marker.suffix.lower() != SUFFIX or marker.is_symlink() or marker.stat().st_size > MAX_MARKER:
        raise ValueError("无效的恢复标记")
    record = json.loads(marker.read_bytes())
    aid = record["id"]
    if record.get("format") not in ("cloudy/1", "cloudy/directory-1", "cloudy/2", "cloudy/directory-2", PACKED_DIRECTORY) or not re.fullmatch("[a-f0-9]{32}", aid):
        raise ValueError("无法识别此归档格式")
    envelope = base64.b64decode(record["manifest"], validate=True)
    meta = json.loads(decrypt(state.key, object_name(aid, "manifest"), envelope))
    if (record["format"].startswith("cloudy/directory-") != (meta.get("kind") == "directory")
            or (record["format"] == PACKED_DIRECTORY) != (meta.get("layout") == PACKED_DIRECTORY)
            or (record["format"] == PACKED_DIRECTORY and meta["id"] != aid)):
        raise ValueError("标记类型与加密清单不一致")
    return aid, meta


def check_restore_scope(state, job_id, path, whole_tree=False):
    job = state.job(job_id)
    root = Path(job["root"])
    if (path.resolve(strict=True) != path or not path.is_relative_to(root)
            or (whole_tree and path != root) or (job["volume"] is not None and source_volume(root) != job["volume"])):
        raise ValueError("恢复位置不属于此任务，或源目录已移动、数据卷已更换")


def restore(state, marker, job_id=None):
    marker = Path(marker).expanduser().absolute()
    with lock(state.home / "work.lock"):
        if job_id is not None:
            check_restore_scope(state, job_id, marker)
        aid, meta = read_marker(state, marker)
        with transfers.tracking(state, "restore", marker.with_suffix(""), "、".join(meta.get("targets", [meta["target"]])), job_id), restore_sources(state) as source:
            return _restore(state, marker, aid, meta, source)


@contextmanager
def restore_sources(state):
    """Keep one cancellable connection per target for the lifetime of a restore."""
    opened = {}
    with ExitStack() as resources:
        def source(target):
            if target not in opened:
                remote = transfers.TransferStorage(state.target(target))
                resources.callback(remote.close)
                opened[target] = remote
            return opened[target]
        yield source


def _restore(state, marker, aid, meta, source):
    dest = marker.with_suffix("")
    holding = marker.with_name(".cloudy-hold-" + aid)
    if os.path.lexists(dest):
        raise FileExistsError(f"原路径已有文件，请先移开再恢复：{dest}")
    def remote():
        return ReplicaReader(meta["targets"], source) if "targets" in meta else source(meta["target"])
    if meta.get("kind") == "directory":
        from .folders import restore_directory
        return restore_directory(state, marker, dest, aid, meta, remote())
    if os.path.lexists(holding):
        # A crash after rename left the local bytes intact. Preserve later edits if
        # they differ from the encrypted snapshot; the marker can still restore it.
        s = holding.lstat()
        if not regular(s):
            raise ValueError(f"中断时保留的本地对象需人工检查：{holding}")
        with holding.open("rb") as f:
            digest = file_digest(f)
            if stable(os.fstat(f.fileno())) != stable(s):
                raise ValueError("本地暂存文件仍在变化")
        same = digest == meta["sha256"] and metadata(holding, s, capture=True) == meta.get("windows", {})
        if os.name == "nt":
            os.rename(holding, dest)
        else:
            publish(holding, dest)
            holding.unlink()
        if same:
            marker.unlink()
        flush_dir(dest.parent)
        state.log("restore", dest, "找回中断时暂存的本地文件")
        if not same:
            return f"已保留较新的本地内容 {dest}。标记仍可用于恢复云端版本。"
        return str(dest)
    storage = remote()
    fd, tmp = tempfile.mkstemp(prefix=".cloudy-restore-", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            read_archive(storage, base64.b64decode(meta["key"]), aid, meta, f)
            f.flush()
            os.fsync(f.fileno())
        apply_metadata(tmp, meta)
        transfers.checkpoint(True)
        if os.name == "nt":
            os.rename(tmp, dest)
        else:
            publish(tmp, dest)
    finally:
        if os.path.lexists(tmp):
            unlink_verified(tmp, meta.get("windows", {}))
    marker.unlink()
    flush_dir(dest.parent)
    state.log("restore", dest, storage.targets[0] if isinstance(storage, ReplicaReader) else meta["target"])
    return str(dest)
