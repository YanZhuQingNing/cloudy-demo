import argparse
from getpass import getpass
import json
import os
from pathlib import Path
import sys
import time

from cloudy.archive import restore, run_job
from cloudy import service
from cloudy.state import DEFAULT_COLD_DAYS, DEFAULT_MAX_UPLOADS, DEFAULT_SCAN_MINUTES, MAX_CHUNK_MIB, MAX_UPLOADS, State
from cloudy.storage import KINDS


def arguments():
    p = argparse.ArgumentParser(description="Cloudy · 冷文件归档")
    p.add_argument("--state", help="状态目录，也可使用 CLOUDY_HOME")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("gui", help="打开桌面控制台")
    add = sub.add_parser("target", help="配置网盘目标").add_subparsers(dest="op", required=True)
    a = add.add_parser("add")
    a.add_argument("name")
    a.add_argument("kind", choices=KINDS)
    a.add_argument("endpoint", help="已有 OpenList WebDAV 目录或本地目录")
    a.add_argument("--user", default="")
    a.add_argument("--password-env", metavar="VAR", help="从环境变量读取 WebDAV 密码")
    add.add_parser("list")
    add.add_parser("test").add_argument("name")
    jobs = sub.add_parser("job", help="归档任务").add_subparsers(dest="op", required=True)
    a = jobs.add_parser("add")
    a.add_argument("root", help="扫描目录或本地非系统卷根目录")
    a.add_argument("target", nargs="+", help="一个或多个目标名，每个目标保存完整副本")
    a.add_argument("--days", type=int, default=DEFAULT_COLD_DAYS, help="归档冷却天数（默认 %(default)s 天）")
    a.add_argument("--policy", choices=["both", "mtime"], default="both")
    a.add_argument("--granularity", choices=["file", "directory"], default="file",
                   help="directory 将一级子目录整体归档，直属文件独立归档")
    a.add_argument("--minutes", type=int, default=DEFAULT_SCAN_MINUTES, help="扫描间隔，单位为分钟（默认 %(default)s）")
    chunk_help = f"每块明文容量，范围 1–{MAX_CHUNK_MIB} MiB"
    a.add_argument("--chunk-mib", type=int, default=4, help=chunk_help)
    uploads_help = f"每个网盘最多同时上传多少个对象，范围 1–{MAX_UPLOADS}，各网盘独立计数"
    a.add_argument("--max-uploads", type=int, default=DEFAULT_MAX_UPLOADS, help=uploads_help + "（默认 %(default)s）")
    a.add_argument("--exclude", action="append", default=[], metavar="目录", help="跳过任务下的目录，可以重复指定")
    a.add_argument("--schedule", choices=("on", "off"), default="off", help="此任务的自动调度，默认关闭")
    jobs.add_parser("list")
    delivery = jobs.add_parser("backup", help="查看或修改任务的备份目标及分块大小")
    delivery.add_argument("id")
    delivery.add_argument("--targets", nargs="+", help="用于后续归档的完整目标列表")
    delivery.add_argument("--chunk-mib", type=int, help=chunk_help)
    delivery.add_argument("--max-uploads", type=int, help=uploads_help)
    schedule = jobs.add_parser("schedule", help="开启、暂停或查看单个任务的自动调度")
    schedule.add_argument("id")
    schedule.add_argument("mode", choices=("on", "off", "status"))
    exclusions = jobs.add_parser("exclude", help="查看或修改任务的跳过目录")
    exclusions.add_argument("id")
    exclusions.add_argument("--add", action="append", default=[], metavar="目录")
    exclusions.add_argument("--remove", action="append", default=[], metavar="目录")
    for command in ("preview", "run", "remove", "restore", "cancel"):
        jobs.add_parser(command).add_argument("id", help="任务编号，例如 1、d1 或 v1")
    recovery = sub.add_parser("restore", help="从标记恢复，或递归还原整个文件夹")
    recovery.add_argument("path", help="恢复标记或包含标记的目录")
    recovery.add_argument("-r", "--recursive", action="store_true", help="查找目录下所有层级的标记并逐项恢复")
    sub.add_parser("events", help="最近操作")
    transfers = sub.add_parser("transfer", help="查看和中断传输").add_subparsers(dest="op", required=True)
    transfers.add_parser("list")
    transfers.add_parser("cancel").add_argument("id", type=int, help="传输编号")
    gateway = sub.add_parser("gateway", help="安装或启动原生 OpenList 网关").add_subparsers(dest="op", required=True)
    gateway.add_parser("install").add_argument("--archive", help="离线官方安装包路径")
    gateway.add_parser("start")
    gateway.add_parser("serve")
    connect = gateway.add_parser("connect", help="用云盘凭据创建一个隔离的驱动挂载")
    connect.add_argument("name")
    connect.add_argument("kind", choices=["baidu", "quark"])
    connect.add_argument("--admin", default="admin")
    connect.add_argument("--root", default="", help="百度填写目录路径，夸克填写文件夹 ID")
    connect.add_argument("--otp", action="store_true", help="提示输入 OpenList 双重验证码")
    w = sub.add_parser("worker", help="运行调度进程，或只执行一轮到期任务").add_mutually_exclusive_group()
    w.add_argument("--once", action="store_true")
    w.add_argument("--boot", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("schedule").add_argument("op", choices=["start", "stop", "status"])
    for cmd, help_text in (("autostart", "系统启动时运行调度"), ("busy", "系统繁忙时延后自动扫描")):
        sub.add_parser(cmd, help=help_text).add_argument("op", choices=["on", "off", "status"])
    from .themes import THEMES
    sub.add_parser("theme", help="选择桌面颜色").add_argument("op", choices=[*THEMES, "status"])
    sub.add_parser("demo", help="创建隔离的本地示例并演示归档与恢复").add_argument("directory")
    return p.parse_args()


def demo(directory):
    base = Path(directory).expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    if any(base.iterdir()):
        raise ValueError("演示目录必须为空")
    state = State(base / "state")
    root = base / "files"
    root.mkdir()
    source = root / "示例.bin"
    data = os.urandom(2 * 1024**2 + 147)
    source.write_bytes(data)
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    state.save_profile("demo", "local", str(base / "remote"))
    job = state.add_job(root, "demo", policy="mtime", chunk=1)
    result = run_job(state, job)
    if result["archived"] != 1:
        raise RuntimeError(str(result))
    marker = str(source) + ".cloudy"
    restore(state, marker)
    if source.read_bytes() != data:
        raise ValueError("还原后内容不一致")
    return {"verified": True, "chunks": 3, "state": str(state.home), "restored": str(source)}


def execute(a):
    if a.cmd == "demo":
        return demo(a.directory)
    state = State(a.state)
    if a.cmd in (None, "gui"):
        from cloudy.gui import gui
        gui(state)
    elif a.cmd == "target":
        if a.op == "list":
            return state.profiles()
        if a.op == "test":
            remote = state.target(a.name)
            try:
                return remote.probe()
            finally:
                remote.close()
        password = os.environ[a.password_env] if a.password_env else (getpass("WebDAV 密码: ") if a.user else "")
        state.save_profile(a.name, a.kind, a.endpoint, a.user, password)
        return {"target": a.name}
    elif a.cmd == "job":
        if a.op == "list":
            return state.jobs()
        if a.op == "add":
            enabled = a.schedule == "on"
            job_id = state.add_job(a.root, a.target, a.days, a.policy, a.minutes, a.chunk_mib, a.granularity,
                                   a.exclude, enabled, a.max_uploads)
            if enabled:
                service.start_for_job(state, job_id)
            return {"id": job_id}
        if a.op == "schedule":
            if a.mode != "status":
                state.set_job_schedule(a.id, a.mode == "on")
                if a.mode == "on":
                    service.start_for_job(state, a.id)
            job = state.job(a.id)
            return {"id": job["id"], "scheduled": job["scheduled"], "worker_running": service.status(state)["running"]}
        if a.op == "backup":
            if a.targets is not None or a.chunk_mib is not None or a.max_uploads is not None:
                state.set_delivery(a.id, a.targets, a.chunk_mib, max_uploads=a.max_uploads)
            job = state.job(a.id)
            return {"id": job["id"], "targets": job["targets"], "chunk_mib": job["chunk"], "max_uploads": job["max_uploads"]}
        if a.op == "exclude":
            paths = state.update_exclusions(a.id, a.add, a.remove) if a.add or a.remove else state.job(a.id)["exclusions"]
            return {"id": a.id, "exclusions": paths}
        if a.op == "remove":
            return {"removed": state.remove_job(a.id)}
        if a.op == "cancel":
            from .transfers import cancel_job
            return cancel_job(state, a.id)
        if a.op == "restore":
            from .recovery import restore_tree
            return restore_tree(state, state.job(a.id)["root"], job_id=a.id)
        return run_job(state, a.id, a.op == "preview")
    elif a.cmd == "restore":
        if a.recursive or Path(a.path).expanduser().is_dir():
            from .recovery import restore_tree
            return restore_tree(state, a.path)
        return restore(state, a.path)
    elif a.cmd == "transfer":
        from .transfers import cancel, history
        return history(state) if a.op == "list" else {"id": a.id, "status": cancel(state, a.id)}
    elif a.cmd == "events":
        return state.rows("SELECT * FROM events ORDER BY id DESC LIMIT 150")
    elif a.cmd == "gateway":
        from cloudy import gateway
        if a.op == "install":
            return str(gateway.install(state, a.archive))
        if a.op == "start":
            return gateway.launch(state)
        if a.op == "connect":
            label = "百度 refresh token" if a.kind == "baidu" else "夸克 Cookie"
            return gateway.connect(state, a.name, a.kind, a.admin, getpass("OpenList 管理员密码: "),
                                   getpass(label + ": "), a.root, getpass("OpenList 验证码: ") if a.otp else "")
        import subprocess
        return subprocess.run(gateway.gateway_command(state), cwd=state.home / "gateway", check=True).returncode
    elif a.cmd == "worker":
        if a.boot and service.status(state)["running"]:
            return
        return service.worker(state, a.once, a.boot)
    elif a.cmd == "autostart":
        from .autostart import configure
        password = None
        if os.name == "nt" and a.op == "on":
            password = getpass("注册启动任务需要当前 Windows 账户的登录密码：")
        return {"autostart": configure(state, a.op, password)}
    elif a.cmd == "busy":
        if a.op != "status":
            state.set("defer_busy", int(a.op == "on"))
        return {"defer_busy": state.setting("defer_busy") == "1"}
    elif a.cmd == "theme":
        if a.op != "status":
            state.set("theme", a.op)
        from .themes import DEFAULT_THEME
        return {"theme": state.setting("theme", DEFAULT_THEME)}
    elif a.cmd == "schedule":
        if a.op == "start":
            service.start(state)
        elif a.op == "stop":
            state.set("enabled", "0")
        return service.status(state)


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        result = execute(arguments())
        if result is not None and sys.stdout is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        if isinstance(result, dict) and result.get("errors"):
            return 1
        if isinstance(result, list) and any(isinstance(r, dict) and r.get("ok") is False for r in result):
            return 1
        return 0
    except Exception as exc:
        if sys.stderr is not None:
            print(f"Cloudy: {exc}", file=sys.stderr)
        elif getattr(sys, "frozen", False) and os.name == "nt" and (len(sys.argv) == 1 or "gui" in sys.argv):
            from . import widgets as messagebox
            messagebox.showerror("Cloudy", str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
