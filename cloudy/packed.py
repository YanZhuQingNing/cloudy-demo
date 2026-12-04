"""Directory v3: concatenated members and an encrypted index share the same volumes."""
import base64
from contextlib import closing
import hashlib
import json
import os
import stat
import uuid

from . import transfers
from .archive import MIB, PACKED_DIRECTORY, decrypt, encode, encrypt, label, object_name, stable
from .attributes import metadata
from .replicas import target_fields, verified_read
from .state import MAX_CHUNK_MIB


MAGIC = b"CLDYDIR3"
MAX_ENVELOPE = 65536


class RecentFile(ValueError):
    pass


def part_name(meta, index):
    return f"{meta['prefix']}--{meta['id']}.part{index + 1:05d}.bin"


def file_data(root, entries, cutoff, files, dirs, observed_reads):
    for name, before in entries.items():
        transfers.checkpoint()
        member = dict(mode=stat.S_IMODE(before.st_mode), mtime=before.st_mtime_ns)
        if stat.S_ISDIR(before.st_mode):
            dirs[name] = member
            continue
        path = root / name
        transfers.progress(path, "合并目录文件")
        if path.resolve(strict=True) != path or path.lstat().st_atime_ns >= cutoff:
            raise RecentFile(f"扫描后被访问：{name}")
        extra = metadata(path, before, capture=True)
        # Capturing Zone.Identifier reads an NTFS stream and can advance this file's atime.
        observed = path.stat().st_atime_ns if "zone" in extra else before.st_atime_ns
        digest = hashlib.sha256()
        size = 0
        tail = b""
        with path.open("rb") as f:
            if stable(os.fstat(f.fileno())) != stable(before):
                raise ValueError(f"文件在扫描后发生变化：{name}")
            while size < before.st_size:
                transfers.checkpoint()
                atime = os.fstat(f.fileno()).st_atime_ns
                if atime >= cutoff and atime != observed:
                    raise RecentFile(f"读取期间被访问：{name}")
                data = f.read(min(MIB, before.st_size - size))
                if not data:
                    raise ValueError(f"文件提前结束：{name}")
                observed = os.fstat(f.fileno()).st_atime_ns
                digest.update(data)
                size += len(data)
                if size == before.st_size:
                    tail = data
                else:
                    yield data
            if size != before.st_size or stable(os.fstat(f.fileno())) != stable(before):
                raise ValueError(f"读取期间文件发生变化：{name}")
        observed_reads[name] = path.stat().st_atime_ns
        member.update(size=size, sha256=digest.hexdigest(), atime=before.st_atime_ns)
        if extra:
            member["windows"] = extra
        files[name] = member
        if tail:
            yield tail


def write(state, batch, job, root, entries, cutoff, files, dirs, observed_reads):
    chunk = job["chunk"] * MIB
    key = os.urandom(32)
    meta = dict(id=uuid.uuid4().hex, kind="directory", layout=PACKED_DIRECTORY, prefix=label(root.name),
                name=root.name, **target_fields(job), chunk=chunk, key=base64.b64encode(key).decode())
    envelope = None

    def parts():
        nonlocal envelope
        pending = bytearray()
        index = 0
        for data in file_data(root, entries, cutoff, files, dirs, observed_reads):
            view = memoryview(data)
            while view:
                take = min(len(view), chunk - len(pending))
                pending.extend(view[:take])
                view = view[take:]
                if len(pending) == chunk:
                    plain = bytes(pending)
                    pending.clear()
                    yield index, plain, b""
                    del plain
                    index += 1
        directory_index = encode({"directories": dirs, "files": files})
        data_size = index * chunk + len(pending)
        total = data_size + len(directory_index)
        meta.update(index_offset=data_size, size=total, count=(total + chunk - 1) // chunk,
                    index_sha256=hashlib.sha256(directory_index).hexdigest())
        envelope = encrypt(state.key, object_name(meta["id"], "manifest"), encode(meta))
        # Embed the recovery envelope in the last volume, including single-volume archives.
        header = MAGIC + len(envelope).to_bytes(4, "big") + envelope
        view = memoryview(directory_index)
        while view:
            take = min(len(view), chunk - len(pending))
            pending.extend(view[:take])
            view = view[take:]
            yield index, bytes(pending), b"" if view else header
            index += 1
            pending.clear()

    def upload(part):
        index, plain, header = part
        name = part_name(meta, index)
        value = header + encrypt(key, name, plain)
        batch.put(name, value)
        fetched = batch.get(name, len(value))
        if (len(fetched) != len(value) or not fetched.startswith(header)
                or decrypt(key, name, fetched[len(header):]) != plain):
            raise ValueError(f"目录分块回读校验失败：{name}")

    # Limit the number of plaintext parts held during upload and verification.
    with closing(parts()) as source, closing(batch.pool.results(upload, source, limit=batch.pool.part_workers)) as results:
        for _, future in results:
            future.result()
    record = encode(dict(format=PACKED_DIRECTORY, id=meta["id"], manifest=base64.b64encode(envelope).decode()))
    return meta, record


class Reader:
    def __init__(self, state, remote, meta):
        self.state, self.remote, self.meta = state, remote, meta
        self.key = base64.b64decode(meta["key"], validate=True)
        self.chunk, self.offset, total = meta["chunk"], meta["index_offset"], meta["size"]
        if not (0 < self.chunk <= MAX_CHUNK_MIB * MIB and 0 <= self.offset < total and
                meta["count"] == (total + self.chunk - 1) // self.chunk and meta["prefix"] == label(meta["name"])):
            raise ValueError("目录分块清单无效")
        self.consumed = 0
        self.buffer = memoryview(b"")
        self.boundary = None

    def part(self, index):
        m = self.meta
        name = part_name(m, index)
        size = min(self.chunk, m["size"] - self.chunk * index)
        final = index == m["count"] - 1
        def decode(raw):
            if final:
                start = len(MAGIC) + 4
                n = int.from_bytes(raw[len(MAGIC):start], "big")
                if not raw.startswith(MAGIC) or not 28 <= n <= MAX_ENVELOPE:
                    raise ValueError("目录末块缺少有效清单")
                saved = decrypt(self.state.key, object_name(m["id"], "manifest"), raw[start:start+n])
                if json.loads(saved) != m:
                    raise ValueError("云端目录清单与恢复标记不一致")
                raw = raw[start+n:]
            plain = decrypt(self.key, name, raw)
            if len(plain) != size:
                raise ValueError("目录分块长度错误")
            return plain
        return verified_read(self.remote, name, size + 28 + (len(MAGIC) + 4 + MAX_ENVELOPE if final else 0), decode)

    def read_index(self):
        data = bytearray()
        first, split = divmod(self.offset, self.chunk)
        for i in range(first, self.meta["count"]):
            transfers.checkpoint()
            plain = self.part(i)
            if i == first and split:
                self.boundary = plain[:split]
                plain = plain[split:]
            data.extend(plain)
        if hashlib.sha256(data).hexdigest() != self.meta["index_sha256"]:
            raise ValueError("目录索引校验失败")
        return json.loads(data)

    def copy_member(self, output, member):
        left = member["size"]
        if left < 0 or left > self.offset - self.consumed:
            raise ValueError("目录成员长度错误")
        digest = hashlib.sha256()
        while left:
            transfers.checkpoint()
            if not self.buffer:
                index = self.consumed // self.chunk
                if self.boundary is not None and index == self.offset // self.chunk:
                    self.buffer = memoryview(self.boundary)
                    self.boundary = None
                else:
                    self.buffer = memoryview(self.part(index))
            take = min(left, len(self.buffer))
            data, self.buffer = self.buffer[:take], self.buffer[take:]
            output.write(data)
            digest.update(data)
            self.consumed += take
            left -= take
        if digest.hexdigest() != member["sha256"]:
            raise ValueError("目录成员 SHA-256 校验失败")
