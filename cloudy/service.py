import os
import subprocess
import sys
import time

from .archive import run_job
from .autostart import command, working_directory
from .load import LoadGate, ScanDeferred
from .state import LockBusy, lock
from .transfers import Cancelled


def tick(state):
    now = time.time()
    results = []
    for job in state.due_jobs(now):
        delay = job["minutes"] * 60
        try:
            check = LoadGate().check if state.setting("defer_busy") == "1" else None
            if check:
                check()
            from .gateway import ensure_for_job
            try:
                ensure_for_job(state, job)
            except (OSError, ValueError, RuntimeError) as exc:
                raise ScanDeferred(f"本机网关尚未就绪（{exc}）") from exc
            result = run_job(state, job["id"], checkpoint=check, scheduled_job=job)
            if result is None:
                continue
            summary = f"归档 {result['archived']} 个，失败 {len(result['errors'])} 个"
            ok = not result["errors"]
            action = "schedule" if ok else "error"
        except Cancelled as exc:
            summary, ok, action = str(exc), True, "cancelled"
        except (ScanDeferred, LockBusy) as exc:
            summary, ok, action, delay = f"{exc}，5 分钟后重试", True, "deferred", 300
        except Exception as exc:
            summary, ok, action = str(exc), False, "error"
        state.log(action, job["root"], summary)
        state.set_next_run(job, time.time() + delay)
        results.append({"id": job["id"], "ok": ok, "detail": summary})
    return results


def worker(state, once=False, boot=False):
    with lock(state.home / "worker.lock"):
        if once:
            return tick(state)
        if boot:
            state.set("enabled", "1")
        next_heartbeat = 0
        try:
            while state.setting("enabled") == "1":
                if time.monotonic() >= next_heartbeat:
                    state.set("heartbeat", time.time())
                    next_heartbeat = time.monotonic() + 30
                tick(state)
                time.sleep(1)
        finally:
            state.set("heartbeat", 0)


def status(state):
    try:
        with lock(state.home / "worker.lock"):
            running = False
    except ValueError:
        running = True
    return {"running": running, "enabled": state.setting("enabled") == "1"}


def start_for_job(state, job_id):
    try:
        start(state)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(f"任务 {job_id} 的自动调度已保存，后台启动失败：{exc}") from exc


def start(state):
    with lock(state.home / "launch.lock", blocking=True):
        state.set("enabled", "1")
        if status(state)["running"]:
            return
        args = command(state)
        frozen = getattr(sys, "frozen", False)
        opts = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        cwd = working_directory(state)
        env = dict(os.environ)
        if frozen:
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        with (state.home / "worker.log").open("ab") as log:
            p = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, **opts)
        for _ in range(100):
            if status(state)["running"]:
                return
            if p.poll() is not None:
                break
            time.sleep(0.05)
        raise RuntimeError("调度进程未启动，请查看状态目录中的 worker.log")
