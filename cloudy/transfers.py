"""Shared transfer history. Only the disposable DAV process can be killed mid-request."""
import contextlib
import contextvars
import multiprocessing
from pathlib import Path
import tempfile
import threading
import time

from .state import lock


class Cancelled(Exception):
    pass


current = contextvars.ContextVar("transfer", default=None)
current_item = contextvars.ContextVar("transfer_item", default=None)
ACTIVE = "status IN ('running','cancelling')"


def recover_stale(state):
    with state.conn() as db:
        db.execute(f"UPDATE transfers SET status='interrupted', updated=? WHERE {ACTIVE}", (time.time(),))


def refresh_active(state):
    if state.rows(f"SELECT id FROM transfers WHERE {ACTIVE} LIMIT 1"):
        try:
            with lock(state.home / "work.lock"):
                recover_stale(state)
        except ValueError:
            pass


def history(state):
    refresh_active(state)
    return state.rows("SELECT * FROM transfers ORDER BY id DESC LIMIT 200")


def active_jobs(state):
    refresh_active(state)
    return state.rows(f"SELECT id,job_id,path,operation,status,phase FROM transfers WHERE {ACTIVE}")


def belongs_to(row, job):
    if row["job_id"] is not None:
        return row["job_id"] == str(job["id"])
    return row["operation"] in ("archive", "preview") and row["path"] == job["root"]


def cancel_job(state, job_id, transfer_id=None):
    job = state.job(job_id)
    for row in active_jobs(state):
        if belongs_to(row, job) and (transfer_id is None or transfer_id == row["id"]):
            return {"transfer": row["id"], "status": cancel(state, row["id"])}
    return {"transfer": None, "status": "idle"}


def cancel(state, tid):
    with state.conn() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status FROM transfers WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise ValueError("找不到这条传输记录")
        if row[0] == "running":
            db.execute("UPDATE transfers SET status='cancelling',updated=? WHERE id=?", (time.time(), tid))
            return "cancelling"
        return row[0]


class Transfer:
    def __init__(self, state, tid, path):
        self.state, self.id, self.item = state, tid, str(path)
        self.up = self.down = 0
        self.phase = "扫描"
        self.detail = ""
        self.next_poll = 0
        self.guard = threading.RLock()
        self.stopped = threading.Event()

    def check(self, force=False):
        with self.guard:
            if self.stopped.is_set():
                raise Cancelled("已中断，已提交的归档可从标记恢复。")
            now = time.monotonic()
            if not force and now < self.next_poll:
                return
            self.next_poll = now + .15
            with self.state.conn() as db:
                if db.execute("SELECT status FROM transfers WHERE id=?", (self.id,)).fetchone()[0] == "cancelling":
                    self.stopped.set()
                    raise Cancelled("已中断，已提交的归档可从标记恢复。")
                db.execute("UPDATE transfers SET item=?,phase=?,uploaded=?,downloaded=?,updated=? WHERE id=?",
                           (self.item, self.phase, self.up, self.down, time.time(), self.id))


def checkpoint(force=False):
    t = current.get()
    if t:
        t.check(force)


def progress(path=None, phase=None):
    t = current.get()
    if t:
        with t.guard:
            if path is not None:
                current_item.set(str(path))
            if current_item.get() is not None:
                t.item = current_item.get()
            if phase:
                t.phase = phase
        t.check()


@contextlib.contextmanager
def tracking(state, operation, path, target, job_id=None):
    # All callers hold work.lock through the final status update.
    recover_stale(state)
    with state.conn() as db:
        tid = db.execute("INSERT INTO transfers(operation,path,target,status,phase,item,updated,job_id) "
                         "VALUES(?,?,?,'running',?,?,?,?)",
                         (operation, str(path), target, "准备", str(path), time.time(), job_id)).lastrowid
    t = Transfer(state, tid, path)
    token = current.set(t)
    item_token = current_item.set(str(path))
    status = "interrupted"
    try:
        yield t
        status = "failed" if t.detail else "done"
    except Cancelled as exc:
        status, t.detail = "cancelled", str(exc)
        raise
    except Exception as exc:
        status, t.detail = "failed", str(exc)
        raise
    finally:
        current.reset(token)
        current_item.reset(item_token)
        with state.conn() as db:
            db.execute("UPDATE transfers SET status=?,phase=?,item=?,uploaded=?,downloaded=?,detail=?,updated=? WHERE id=?",
                       (status, t.phase, t.item, t.up, t.down, t.detail, time.time(), tid))


def _dav_worker(pipe, options):
    from .storage import Storage
    remote = Storage(*options)
    try:
        while True:
            try:
                method, args = pipe.recv()
            except EOFError:
                break
            try:
                result = getattr(remote, method)(*args)
            except Exception as exc:
                pipe.send((False, str(exc)))
            else:
                pipe.send((True, result))
    finally:
        remote.close()
        pipe.close()


class TransferStorage:
    def __init__(self, remote):
        self.remote = remote
        self.pipe = self.process = None
        self.scratch = None

    def staging_file(self):
        if self.scratch is None:
            self.scratch = tempfile.TemporaryDirectory(prefix="cloudy-cipher-")
        return Path(self.scratch.name) / "part"

    def call(self, method, *args):
        checkpoint()
        if self.remote.kind == "local":
            result = getattr(self.remote, method)(*args)
        else:
            if self.process is None:
                ctx = multiprocessing.get_context("spawn")
                self.pipe, peer = ctx.Pipe()
                auth = self.remote.http.auth or ("", "")
                self.process = ctx.Process(target=_dav_worker, args=(peer, (self.remote.kind, self.remote.endpoint, *auth)), daemon=True)
                try:
                    self.process.start()
                finally:
                    peer.close()
            self.pipe.send((method, args))
            while not self.pipe.poll(.15):
                checkpoint()
                if not self.process.is_alive():
                    raise OSError("网盘传输进程意外退出")
            ok, result = self.pipe.recv()
            if not ok:
                raise OSError(result)
        return result

    def put(self, name, data):
        progress(phase="上传")
        if self.remote.kind != "local" and len(data) > 16 * 1024**2:
            path = self.staging_file()
            with path.open("wb") as stream:
                view = memoryview(data)
                for i in range(0, len(view), 1024**2):
                    checkpoint()
                    stream.write(view[i:i + 1024**2])
            self.call("put_file", name, str(path))
            path.unlink()
        else:
            self.call("put", name, data)
        t = current.get()
        with t.guard:
            t.up += len(data)

    def get(self, name, limit):
        progress(phase="下载或回读")
        if self.remote.kind != "local" and limit > 16 * 1024**2:
            path = self.staging_file()
            self.call("get_file", name, limit, str(path))
            data = path.read_bytes()
            path.unlink()
        else:
            data = self.call("get", name, limit)
        t = current.get()
        with t.guard:
            t.down += len(data)
        return data

    def remove_object(self, name):
        progress(phase="清理未提交分块")
        self.call("remove_object", name)

    def close(self):
        if self.pipe:
            self.pipe.close()
        if self.process and self.process.pid:
            self.process.terminate()
            self.process.join()
            self.process.close()
        if self.scratch:
            self.scratch.cleanup()
        self.remote.close()
