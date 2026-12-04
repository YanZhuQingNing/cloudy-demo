"""Identify whole-volume sources and keep OS-owned root entries out of archives."""
import os
from pathlib import Path
import re
import sys


def linux_mounts():
    # mountinfo also lists same-device bind mounts, which ismount() can miss.
    def unescape(value):
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)
    return {Path(unescape(line.split()[4])) for line in
            Path("/proc/self/mountinfo").read_text(errors="surrogateescape").splitlines()}


def windows_volume(root):
    import ctypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    system = ctypes.create_unicode_buffer(32768)
    if not api.GetSystemWindowsDirectoryW(system, len(system)):
        raise ctypes.WinError(ctypes.get_last_error())

    def guid(path):
        mount = ctypes.create_unicode_buffer(32768)
        volume = ctypes.create_unicode_buffer(64)
        if not api.GetVolumePathNameW(str(path), mount, len(mount)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not api.GetVolumeNameForVolumeMountPointW(mount, volume, len(volume)):
            raise ctypes.WinError(ctypes.get_last_error())
        return volume.value.casefold()

    if api.GetDriveTypeW(str(root).rstrip("\\/") + "\\") not in (2, 3):
        raise ValueError("整盘扫描需要本地固定盘或移动盘")
    identity = guid(root)
    if identity == guid(system.value):
        raise ValueError("系统盘根目录不能作为扫描源，请选择盘内的具体目录")
    return identity


def source_volume(root):
    """Return a stable identity for a volume root, or None for a normal folder."""
    if not root.is_dir():
        raise ValueError("请选择可访问的目录")
    if os.name == "nt":
        if root == root.parent or os.path.ismount(root):
            return windows_volume(root)
        return None
    if root == root.parent or root.samefile("/"):
        raise ValueError("系统盘根目录不能作为扫描源，请选择盘内的具体目录")
    if root not in linux_mounts():
        return None
    if (root.stat().st_dev == Path("/").stat().st_dev or root == Path("/run")
            or any(root.is_relative_to(p) for p in ("/proc", "/sys", "/dev", "/boot"))):
        raise ValueError("系统挂载点不能作为整盘扫描源")
    fsid = os.statvfs(root).f_fsid
    if not fsid:
        raise ValueError("无法识别数据卷，请选择卷内的具体目录")
    return f"fsid:{fsid:x}"


def root_exclusions(root):
    # Prune the first-level container of the running program so a directory
    # job cannot move an active installation out from underneath its worker.
    paths = [Path(sys.executable).resolve()]
    if not getattr(sys, "frozen", False):
        paths.append(Path(__file__).resolve())
    excluded = {p.relative_to(root).parts[0] for p in paths if root in p.parents}
    if os.name == "nt":
        excluded.update(("$Recycle.Bin", "System Volume Information", "Recovery", "Boot", "EFI",
                         "pagefile.sys", "swapfile.sys", "hiberfil.sys", "bootmgr", "bootnxt",
                         "DumpStack.log.tmp", "Config.Msi", "$WinREAgent", "$WINDOWS.~BT", "$WINDOWS.~WS"))
        if paths[0].parent == root:
            excluded.update(p.name for p in root.glob("*Cloudy*.exe")
                            if re.fullmatch(r"cloudy(?:-cli)?(?:-[0-9.]+)?\.exe", p.name, re.I))
    else:
        excluded.update(("lost+found", ".Trash", ".snapshots"))
    return {os.path.normcase(n) for n in excluded}


def skip_volume_entry(name, excluded):
    return os.path.normcase(name) in excluded or (os.name != "nt" and name.startswith(".Trash-"))
