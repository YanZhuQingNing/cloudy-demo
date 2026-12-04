import base64
import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from .volumes import source_volume


DEFAULT_COLD_DAYS = 30
DEFAULT_SCAN_MINUTES = 7 * 24 * 60
MAX_CHUNK_MIB = 256
DEFAULT_MAX_UPLOADS = 3
MAX_UPLOADS = 16
# Legacy workers cannot enforce exclusions. Keep the original job ID reserved,
# with no usable target, and keep it out of their normal scheduling window.
LEGACY_PARKED_UNTIL = 4102444800  # 2100-01-01 UTC


def exclusion_path(root, value, adding):
    path = Path(value)
    if not str(value).strip() or (path.anchor and not path.is_absolute()):
        raise ValueError("请填写完整路径或相对于任务源目录的路径")
    path = Path(os.path.abspath(root / path))
    if not path.is_relative_to(root):
        raise ValueError(f"跳过目录必须位于任务源目录内：{value}")
    if adding:
        path = path.resolve(strict=False)
        if not path.is_relative_to(root) or (path.exists() and not path.is_dir()):
            raise ValueError(f"请选择任务范围内的目录：{value}")
    return path.relative_to(root)


def job_location(job_id):
    key = str(job_id)
    if key.startswith("v"):
        return "volume_jobs", int(key[1:])
    if key.startswith("d"):
        return "directory_jobs", int(key[1:])
    return "jobs", int(key)


def home_path():
    override = os.environ.get("CLOUDY_HOME")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "CloudyArchive"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "cloudy-archive"


def inside(path, parent):
    return path == parent or parent in path.parents


def overlaps(a, b):
    return inside(a, b) or inside(b, a)


def validate_chunk(chunk):
    if type(chunk) is not int or not 1 <= chunk <= MAX_CHUNK_MIB:
        raise ValueError(f"分块大小须为 1–{MAX_CHUNK_MIB} MiB 的整数")


def validate_uploads(count):
    if type(count) is not int or not 1 <= count <= MAX_UPLOADS:
        raise ValueError(f"最大同时上传数须为 1–{MAX_UPLOADS} 的整数")


def flush_dir(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class LockBusy(ValueError):
    pass


@contextlib.contextmanager
def lock(path, blocking=False):
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.seek(0, 2) == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise LockBusy("另一个进程正在执行此操作") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                raise LockBusy("另一个进程正在执行此操作") from exc
        yield


class State:
    def __init__(self, home=None):
        self.home = Path(home or home_path()).expanduser().resolve()
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = self.home / "cloudy.sqlite3"
        self.keyfile = self.home / "vault.key"
        with lock(self.home / "init.lock", blocking=True):
            if not self.keyfile.exists():
                if self.db.exists():
                    raise ValueError("归档密钥缺失，请从备份还原 vault.key")
                with os.fdopen(os.open(self.keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                    f.write(os.urandom(32))
                    f.flush()
                    os.fsync(f.fileno())
                flush_dir(self.home)
            self.key = self.keyfile.read_bytes()
            if len(self.key) != 32:
                raise ValueError("vault.key 无效")
            with self.conn() as db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS profiles(name TEXT PRIMARY KEY, kind TEXT, endpoint TEXT, user TEXT, secret TEXT);
                    CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, root TEXT UNIQUE, target TEXT, days INTEGER,
                        policy TEXT, minutes INTEGER, chunk INTEGER, next_run REAL);
                    CREATE TABLE IF NOT EXISTS directory_jobs(id INTEGER PRIMARY KEY, root TEXT UNIQUE, target TEXT,
                        days INTEGER, minutes INTEGER, chunk INTEGER, next_run REAL);
                    CREATE VIEW IF NOT EXISTS all_jobs AS
                        SELECT id,root,target,days,policy,minutes,chunk,next_run,'file' AS granularity FROM jobs
                        UNION ALL
                        SELECT 'd'||id,root,target,days,'both',minutes,chunk,next_run,'directory' FROM directory_jobs;
                    CREATE TABLE IF NOT EXISTS volume_jobs(id INTEGER PRIMARY KEY, root TEXT UNIQUE, target TEXT,
                        days INTEGER, policy TEXT, minutes INTEGER, chunk INTEGER, next_run REAL,
                        granularity TEXT, volume TEXT NOT NULL);
                    CREATE VIEW IF NOT EXISTS scan_jobs AS
                        SELECT *,NULL AS volume FROM all_jobs UNION ALL
                        SELECT 'v'||id,root,target,days,policy,minutes,chunk,next_run,granularity,volume FROM volume_jobs;
                    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, stamp REAL, action TEXT, path TEXT, detail TEXT);
                    CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT);
                    CREATE TABLE IF NOT EXISTS job_filters(root TEXT PRIMARY KEY, target TEXT NOT NULL,
                        next_run REAL NOT NULL, paths TEXT NOT NULL);
                    CREATE VIEW IF NOT EXISTS archive_jobs AS
                        SELECT j.id,j.root,coalesce(f.target,j.target) AS target,j.days,j.policy,j.minutes,j.chunk,
                            coalesce(f.next_run,j.next_run) AS next_run,j.granularity,j.volume,
                            coalesce(f.paths,'[]') AS exclusions
                        FROM scan_jobs j LEFT JOIN job_filters f ON f.root=j.root AND j.target IS NULL;
                    CREATE TABLE IF NOT EXISTS paused_jobs(root TEXT PRIMARY KEY, target TEXT NOT NULL,
                        next_run REAL NOT NULL, paths TEXT NOT NULL);
                    CREATE VIEW IF NOT EXISTS task_jobs AS
                        SELECT j.id,j.root,coalesce(p.target,j.target) AS target,j.days,j.policy,j.minutes,j.chunk,
                            coalesce(p.next_run,j.next_run) AS next_run,j.granularity,j.volume,
                            coalesce(p.paths,j.exclusions) AS exclusions,p.root IS NULL AS scheduled
                        FROM archive_jobs j LEFT JOIN paused_jobs p ON p.root=j.root AND j.target IS NULL;
                    CREATE TABLE IF NOT EXISTS delivery_settings(root TEXT PRIMARY KEY, targets TEXT NOT NULL,
                        next_run REAL NOT NULL, paths TEXT NOT NULL, scheduled INTEGER NOT NULL, max_uploads INTEGER NOT NULL DEFAULT 3);
                    CREATE VIEW IF NOT EXISTS backup_jobs AS
                        SELECT j.id,j.root,coalesce(json_extract(d.targets,'$[0]'),j.target) AS target,
                            j.days,j.policy,j.minutes,j.chunk,coalesce(d.next_run,j.next_run) AS next_run,
                            j.granularity,j.volume,coalesce(d.paths,j.exclusions) AS exclusions,
                            coalesce(d.scheduled,j.scheduled) AS scheduled,d.targets,coalesce(d.max_uploads,3) AS max_uploads
                        FROM task_jobs j LEFT JOIN delivery_settings d ON d.root=j.root AND j.target IS NULL;
                    CREATE TABLE IF NOT EXISTS transfers(id INTEGER PRIMARY KEY, operation TEXT, path TEXT, target TEXT,
                        status TEXT, phase TEXT, item TEXT, updated REAL, uploaded INTEGER DEFAULT 0,
                        downloaded INTEGER DEFAULT 0, detail TEXT DEFAULT '');
                """)
                db.execute("BEGIN IMMEDIATE")
                if "max_uploads" not in {row[1] for row in db.execute("PRAGMA table_info(delivery_settings)")}:
                    db.execute("ALTER TABLE delivery_settings ADD COLUMN max_uploads INTEGER NOT NULL DEFAULT 3")
                if "job_id" not in {row[1] for row in db.execute("PRAGMA table_info(transfers)")}:
                    db.execute("ALTER TABLE transfers ADD COLUMN job_id TEXT")
                if not db.execute("SELECT 1 FROM settings WHERE name='task_schedule_migrated'").fetchone():
                    active = db.execute("SELECT 1 FROM settings WHERE name IN ('enabled','autostart') AND value='1'").fetchone()
                    if not active:
                        for job in db.execute("SELECT * FROM archive_jobs WHERE target IS NOT NULL").fetchall():
                            self._write_policy(db, job, job["exclusions"], False)
                    db.execute("INSERT INTO settings VALUES('task_schedule_migrated','1')")

    @contextlib.contextmanager
    def conn(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def rows(self, sql, args=()):
        with self.conn() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def log(self, action, path="", detail=""):
        with self.conn() as db:
            db.execute("INSERT INTO events(stamp,action,path,detail) VALUES(?,?,?,?)",
                       (time.time(), action, str(path), str(detail)))

    def setting(self, name, default=""):
        rows = self.rows("SELECT value FROM settings WHERE name=?", (name,))
        return rows[0]["value"] if rows else default

    def set(self, name, value):
        with self.conn() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (name, str(value)))

    def save_profile(self, name, kind, endpoint, user="", password=""):
        from .storage import validate_endpoint
        if not re.fullmatch(r"[\w-]{1,64}", name):
            raise ValueError("目标名须为 1–64 个字母、数字、下划线或短横线")
        endpoint = validate_endpoint(kind, endpoint)
        with lock(self.home / "work.lock"):
            if kind == "local":
                path = Path(endpoint)
                if overlaps(path, self.home) or any(overlaps(path, Path(j["root"])) for j in self.jobs()):
                    raise ValueError("本地目标、任务目录和状态目录必须彼此独立")
                path.mkdir(parents=True, exist_ok=True)
            nonce = os.urandom(12)
            secret = base64.b64encode(nonce + AESGCM(self.key).encrypt(nonce, password.encode(), name.encode())).decode()
            with self.conn() as db:
                old = db.execute("SELECT kind,endpoint FROM profiles WHERE name=?", (name,)).fetchone()
                if old and tuple(old) != (kind, endpoint):
                    raise ValueError("已有目标的地址不能更换，请使用新的目标名称")
                db.execute("INSERT OR REPLACE INTO profiles VALUES(?,?,?,?,?)", (name, kind, endpoint, user, secret))

    def profiles(self):
        return self.rows("SELECT name,kind,endpoint,user FROM profiles ORDER BY name")

    def target(self, name):
        from .storage import Storage
        rows = self.rows("SELECT * FROM profiles WHERE name=?", (name,))
        if not rows:
            raise ValueError(f"请先配置网盘目标 {name}")
        p = rows[0]
        blob = base64.b64decode(p["secret"])
        password = AESGCM(self.key).decrypt(blob[:12], blob[12:], name.encode()).decode()
        return Storage(p["kind"], p["endpoint"], p["user"], password)

    def add_job(self, root, target, days=DEFAULT_COLD_DAYS, policy="both", minutes=DEFAULT_SCAN_MINUTES, chunk=4,
                granularity="file", exclusions=(), scheduled=False, max_uploads=DEFAULT_MAX_UPLOADS):
        if not str(root).strip():
            raise ValueError("源目录不能为空")
        root = Path(root).expanduser().resolve(strict=True)
        volume = source_volume(root)
        validate_chunk(chunk)
        validate_uploads(max_uploads)
        if not (1 <= days <= 36500 and 1 <= minutes <= 525600 and policy in ("both", "mtime")):
            raise ValueError("天数、任务间隔或时间规则无效")
        if granularity not in ("file", "directory"):
            raise ValueError("未知的归档粒度")
        if granularity == "directory" and policy != "both":
            raise ValueError("一级子目录模式必须同时检查访问时间和修改时间")
        with lock(self.home / "work.lock"):
            paths = {exclusion_path(root, value, True) for value in exclusions}
            targets = self._validate_targets(target)
            target = targets[0]
            protected = [self.home] + [Path(p["endpoint"]) for p in self.profiles() if p["kind"] == "local"]
            protected.extend(Path(j["root"]) for j in self.jobs())
            if any(overlaps(root, p) for p in protected):
                raise ValueError("任务目录与已有任务、状态目录或本地目标重叠")
            with self.conn() as db:
                due = time.time()
                # An older client may have removed the previous task at this path.
                db.execute("DELETE FROM job_filters WHERE root=?", (str(root),))
                db.execute("DELETE FROM paused_jobs WHERE root=?", (str(root),))
                db.execute("DELETE FROM delivery_settings WHERE root=?", (str(root),))
                if volume is not None:
                    # Older schedulers must never run a whole-volume task without verifying its identity.
                    cursor = db.execute("INSERT INTO volume_jobs(root,target,days,policy,minutes,chunk,next_run,granularity,volume) "
                                        "VALUES(?,?,?,?,?,?,?,?,?)",
                                        (str(root), target, days, policy, minutes, chunk, due, granularity, volume))
                    job_id = f"v{cursor.lastrowid}"
                elif granularity == "directory":
                    # v0.1 clients scan every row of jobs as a per-file task. Keep directory tasks out of their reach.
                    cursor = db.execute("INSERT INTO directory_jobs(root,target,days,minutes,chunk,next_run) VALUES(?,?,?,?,?,?)",
                                        (str(root), target, days, minutes, chunk, due))
                    job_id = f"d{cursor.lastrowid}"
                else:
                    cursor = db.execute("INSERT INTO jobs(root,target,days,policy,minutes,chunk,next_run) VALUES(?,?,?,?,?,?,?)",
                                        (str(root), target, days, policy, minutes, chunk, due))
                    job_id = cursor.lastrowid
                if paths or not scheduled or len(targets) > 1 or chunk > 64 or max_uploads != DEFAULT_MAX_UPLOADS:
                    job = self._task_row(db, job_id)
                    self._write_policy(db, job, json.dumps(sorted(p.as_posix() for p in paths), ensure_ascii=False),
                                       scheduled, targets, max_uploads=max_uploads)
                return job_id

    def _validate_targets(self, value):
        names = list(dict.fromkeys([value] if isinstance(value, str) else value))
        if not names:
            raise ValueError("请至少选择一个存储目标")
        endpoints = set()
        for name in names:
            remote = self.target(name)
            try:
                # OpenList gives each mount its own account at the same /dav URL.
                account = remote.http.auth[0] if remote.http.auth else ""
                endpoint = Path(remote.endpoint) if remote.kind == "local" else (remote.endpoint, account)
                if endpoint in endpoints:
                    raise ValueError(f"目标 {name} 与已选目标指向同一存储地址")
                endpoints.add(endpoint)
            finally:
                remote.close()
        return names

    def set_delivery(self, job_id, targets=None, chunk=None, expected_root=None, *, max_uploads=None):
        # The active run keeps its snapshot; the next run reads all three settings together.
        with self.conn() as db:
            db.execute("BEGIN IMMEDIATE")
            job = self._task_row(db, job_id, expected_root)
            if targets is not None:
                targets = self._validate_targets(targets)
            if chunk is not None:
                validate_chunk(chunk)
            if max_uploads is not None:
                validate_uploads(max_uploads)
            self._write_policy(db, job, job["exclusions"], job["scheduled"], targets, chunk, max_uploads)

    @staticmethod
    def _write_policy(db, job, paths_json, scheduled, targets=None, chunk=None, max_uploads=None):
        table, key = job_location(job["id"])
        if targets is None:
            targets = json.loads(job["targets"]) if "targets" in job.keys() and job["targets"] else [job["target"]]
        root, target, due = job["root"], targets[0], job["next_run"]
        chunk = job["chunk"] if chunk is None else chunk
        if max_uploads is None:
            max_uploads = job["max_uploads"] if "max_uploads" in job.keys() else DEFAULT_MAX_UPLOADS
        db.execute("DELETE FROM paused_jobs WHERE root=?", (root,))
        db.execute("DELETE FROM job_filters WHERE root=?", (root,))
        db.execute("DELETE FROM delivery_settings WHERE root=?", (root,))
        if len(targets) > 1 or chunk > 64 or max_uploads != DEFAULT_MAX_UPLOADS:
            # Older workers must never commit a single copy of a mirrored job.
            db.execute("INSERT INTO delivery_settings(root,targets,next_run,paths,scheduled,max_uploads) VALUES(?,?,?,?,?,?)",
                       (root, json.dumps(targets, ensure_ascii=False), due, paths_json, int(scheduled), max_uploads))
            target, due = None, LEGACY_PARKED_UNTIL
        elif not scheduled or paths_json != "[]":
            policy_table = "job_filters" if scheduled else "paused_jobs"
            db.execute(f"INSERT INTO {policy_table}(root,target,next_run,paths) VALUES(?,?,?,?)",
                       (root, target, due, paths_json))
            target, due = None, LEGACY_PARKED_UNTIL
        db.execute(f"UPDATE {table} SET target=?,next_run=?,chunk=? WHERE id=?", (target, due, chunk, key))

    @staticmethod
    def _task_row(db, job_id, expected_root=None):
        key = int(job_id) if str(job_id).isdigit() else str(job_id)
        job = db.execute("SELECT * FROM backup_jobs WHERE id=?", (key,)).fetchone()
        if job is None or (expected_root is not None and job["root"] != expected_root):
            raise ValueError("该任务已移除或更换，请刷新列表")
        return job

    def set_job_schedule(self, job_id, enabled, expected_root=None):
        with self.conn() as db:
            db.execute("BEGIN IMMEDIATE")
            job = self._task_row(db, job_id, expected_root)
            if bool(job["scheduled"]) != enabled:
                self._write_policy(db, job, job["exclusions"], enabled)

    def _jobs(self, sql, args=()):
        rows = self.rows(sql, args)
        for job in rows:
            job["targets"] = json.loads(job["targets"]) if job["targets"] else [job["target"]]
            job["exclusions"] = json.loads(job["exclusions"])
            job["scheduled"] = bool(job["scheduled"])
        return rows

    def jobs(self):
        return self._jobs("SELECT * FROM backup_jobs ORDER BY id")

    def due_jobs(self, now):
        return self._jobs("SELECT * FROM backup_jobs WHERE scheduled=1 AND next_run<=? ORDER BY id", (now,))

    def job(self, job_id, missing_ok=False):
        job_id = int(job_id) if str(job_id).isdigit() else str(job_id)
        rows = self._jobs("SELECT * FROM backup_jobs WHERE id=?", (job_id,))
        if not rows:
            if missing_ok:
                return None
            raise ValueError("找不到该任务")
        return rows[0]

    def update_exclusions(self, job_id, add=(), remove=(), expected_root=None):
        with self.conn() as db:
            db.execute("BEGIN IMMEDIATE")
            job = self._task_row(db, job_id, expected_root)
            root = Path(job["root"])
            paths = {Path(p) for p in json.loads(job["exclusions"])}
            paths.difference_update(exclusion_path(root, p, False) for p in remove)
            paths.update(exclusion_path(root, p, True) for p in add)
            saved = [p.as_posix() for p in sorted(paths)]
            self._write_policy(db, job, json.dumps(saved, ensure_ascii=False), job["scheduled"])
            return saved

    def remove_job(self, job_id, expected_root=None):
        with lock(self.home / "work.lock"), self.conn() as db:
            db.execute("BEGIN IMMEDIATE")
            job = self._task_row(db, job_id, expected_root)
            table, key = job_location(job["id"])
            db.execute(f"DELETE FROM {table} WHERE id=?", (key,))
            db.execute("DELETE FROM job_filters WHERE root=?", (job["root"],))
            db.execute("DELETE FROM paused_jobs WHERE root=?", (job["root"],))
            db.execute("DELETE FROM delivery_settings WHERE root=?", (job["root"],))
            return job["id"]

    def set_next_run(self, job, when):
        table, key = job_location(job["id"])
        where, args = "id=? AND root=?", (key, job["root"])
        if table == "volume_jobs":
            where += " AND volume=?"
            args += (job["volume"],)
        with self.conn() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(f"SELECT target FROM {table} WHERE {where}", args).fetchone()
            if row is None:
                return
            if row["target"] is None:
                for policy_table in ("paused_jobs", "job_filters", "delivery_settings"):
                    db.execute(f"UPDATE {policy_table} SET next_run=? WHERE root=?", (when, job["root"]))
            else:
                db.execute(f"UPDATE {table} SET next_run=? WHERE {where}", (when, *args))
