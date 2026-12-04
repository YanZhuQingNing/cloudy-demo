"""Register one boot worker per Cloudy state directory, under its owning user."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from .state import lock


def command(state):
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        args.extend(["-m", "cloudy.cli"])
    return args + ["--state", str(state.home), "worker"]


def working_directory(state):
    return state.home if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]


def name(state):
    digest = hashlib.sha256(os.fsencode(os.path.normcase(str(state.home)))).hexdigest()[:16]
    return "cloudy-archive-" + digest


# Only static PowerShell goes on the command line. Paths and the one-time
# registration password are data on stdin. Task Scheduler owns the credential.
WINDOWS_TASK = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$v = [Console]::In.ReadToEnd() | ConvertFrom-Json
try {
$s = New-Object -ComObject Schedule.Service
$s.Connect()
$f = $s.GetFolder('\')
if ($v.op -ne 'on') {
    try { $existing = $f.GetTask($v.name) }
    catch {
        if ($_.Exception.GetBaseException().HResult -eq -2147024894) { 'off'; exit 0 }
        throw
    }
    if ($v.op -eq 'status') {
        if ($existing.Enabled) { 'on' } else { 'off' }
    } else { $f.DeleteTask($v.name, 0); 'off' }
    exit 0
}
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$t = $s.NewTask(0)
$t.RegistrationInfo.Description = 'Cloudy archive scheduler'
$t.Principal.UserId = $user
$t.Principal.LogonType = 1
$t.Principal.RunLevel = 0
$t.Settings.ExecutionTimeLimit = 'PT0S'
$t.Settings.StartWhenAvailable = $true
$t.Settings.DisallowStartIfOnBatteries = $false
$t.Settings.StopIfGoingOnBatteries = $false
$t.Settings.MultipleInstances = 2
$t.Settings.RestartCount = 3
$t.Settings.RestartInterval = 'PT1M'
$null = $t.Triggers.Create(8)
$action = $t.Actions.Create(0)
$action.Path = $v.program
$action.Arguments = $v.args
$action.WorkingDirectory = $v.cwd
$null = $f.RegisterTask($v.name, $t.XmlText, 6, $user, $v.password, 1, $null)
'on'
} catch {
    [Console]::Error.WriteLine(('0x{0:X8}' -f $_.Exception.GetBaseException().HResult))
    exit 1
}
"""


def windows_task(state, op, password):
    args = command(state) + ["--boot"]
    payload = dict(op=op, name=name(state), program=args[0], args=subprocess.list2cmdline(args[1:]),
                   cwd=str(working_directory(state)), password=password)
    script = base64.b64encode(WINDOWS_TASK.encode("utf-16-le")).decode("ascii")
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-EncodedCommand", script],
                            input=json.dumps(payload), capture_output=True, encoding="utf-8",
                            errors="replace", creationflags=subprocess.CREATE_NO_WINDOW, timeout=45)
    if result.returncode or result.stdout.strip() not in ("on", "off"):
        code = next((s for s in result.stderr.splitlines() if s.startswith("0x") and len(s) == 10), "")
        message = {"0x8007052E": "账户登录失败，请输入当前 Windows 账户的密码（PIN 无效）。",
                   "0x80070005": "权限不足，请以管理员身份打开 Cloudy 后设置开机任务。"}.get(code)
        raise RuntimeError(message or f"Windows 任务计划程序操作失败 {code}，请检查服务状态和账户权限。")
    return result.stdout.strip() == "on"


def systemd_quote(value):
    if any(ord(c) < 32 for c in value):
        raise ValueError("自启路径包含不支持的控制字符")
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + value.replace("$", "$$") + '"'


def unit_contents(state):
    cmd = " ".join(systemd_quote(a) for a in command(state) + ["--boot"])
    # WorkingDirectory is a path directive, not an ExecStart argument.
    cwd = str(working_directory(state))
    if any(ord(c) < 32 for c in cwd):
        raise ValueError("自启路径包含不支持的控制字符")
    return ("[Unit]\nDescription=Cloudy archive scheduler\n\n[Service]\nType=simple\n"
            f"WorkingDirectory={cwd.replace('%', '%%')}\nExecStart={cmd}\n"
            "Restart=on-failure\nRestartSec=30s\n\n[Install]\nWantedBy=default.target\n")


def linux_command(*args):
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=45)
    except FileNotFoundError:
        raise RuntimeError("Linux 开机自启需要 systemd、systemctl 和 loginctl") from None
    return result


def require(*args):
    result = linux_command(*args)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"{args[0]} 操作失败")
    return result.stdout.strip()


def write_unit(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def cron_task(state, op, config):
    # Keep every unrelated entry, including comments and environment lines.
    # Serialize Cloudy changes across multiple state directories for this user.
    config.mkdir(parents=True, exist_ok=True)
    tag = " # " + name(state)
    with lock(config / "crontab.lock", blocking=True):
        env = {**os.environ, "LC_ALL": "C"}
        old = subprocess.run(["crontab", "-l"], capture_output=True, env=env, timeout=15)
        missing = old.returncode == 1 and (b"no crontab for" in old.stderr.lower() or
                                            b"no such file or directory" in old.stderr.lower())
        if old.returncode and not missing:
            raise RuntimeError(os.fsdecode(old.stderr).strip() or "无法读取用户 crontab")
        lines = old.stdout.splitlines(keepends=True)
        keep = [line for line in lines if not line.rstrip(b"\r\n").endswith(tag.encode())]
        found = len(keep) != len(lines)
        if op == "status" or (op == "off" and not found):
            return found
        updated = b"".join(keep)
        if op == "on":
            cmd = "cd " + shlex.quote(str(working_directory(state))) + " && exec " + shlex.join(command(state) + ["--boot"])
            if any(c in cmd for c in "\r\n%"):
                raise ValueError("cron 自启路径不支持换行或百分号")
            if updated and not updated.endswith(b"\n"):
                updated += b"\n"
            updated += os.fsencode("@reboot " + cmd + tag + "\n")
        saved = subprocess.run(["crontab", "-"], input=updated, capture_output=True, env=env, timeout=15)
        if saved.returncode:
            raise RuntimeError(os.fsdecode(saved.stderr).strip() or "无法更新用户 crontab")
        return op == "on"


def linux_task(state, op):
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = config / "systemd/user" / (name(state) + ".service")
    if not Path("/run/systemd/system").exists() and not path.exists():
        if shutil.which("crontab"):
            return cron_task(state, op, config / "cloudy")
        if op != "on":
            return False
        raise RuntimeError("开机自启需要 systemd 用户服务，或已运行且支持 @reboot 的 cron 服务")
    return systemd_task(state, op, path)


def systemd_task(state, op, path):
    ctl = ["systemctl", "--user"]
    if op == "status":
        return (path.is_file() and linux_command(*ctl, "is-enabled", path.name).stdout.strip() == "enabled"
                and require("loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value") == "yes")
    if op == "off":
        if path.exists():
            require(*ctl, "disable", path.name)
            path.unlink()
            require(*ctl, "daemon-reload")
        return False
    previous = path.read_bytes() if path.exists() else None
    uid = str(os.getuid())
    linger = require("loginctl", "show-user", uid, "-p", "Linger", "--value")
    require(*ctl, "daemon-reload")
    was_enabled = previous is not None and linux_command(*ctl, "is-enabled", path.name).stdout.strip() == "enabled"
    write_unit(path, unit_contents(state).encode())
    try:
        require(*ctl, "daemon-reload")
        require(*ctl, "enable", path.name)
        if linger != "yes":
            require("loginctl", "enable-linger", uid)
    except Exception:
        if not was_enabled:
            linux_command(*ctl, "disable", path.name)
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            write_unit(path, previous)
        linux_command(*ctl, "daemon-reload")
        raise
    return True


def configure(state, op, password=None):
    if op not in ("on", "off", "status"):
        raise ValueError("未知的自启操作")
    with lock(state.home / "autostart.lock", blocking=True):
        if os.name == "nt":
            enabled = windows_task(state, op, password)
        else:
            enabled = linux_task(state, op)
        state.set("autostart", int(enabled))
        return enabled
