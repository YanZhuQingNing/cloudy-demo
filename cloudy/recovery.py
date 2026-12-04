"""Restore all recovery markers beneath a selected local directory."""
import os
from pathlib import Path
import stat

from . import transfers
from .archive import SUFFIX, _restore, check_restore_scope, read_marker, restore_sources
from .state import lock
from .volumes import linux_mounts, root_exclusions, skip_volume_entry


def linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def find_markers(root, error):
    device = root.stat().st_dev
    mounts = linux_mounts() if os.name != "nt" else set()
    exclusions = root_exclusions(root) if os.path.ismount(root) else None
    markers = []
    pending = [root]
    while pending:
        folder = pending.pop()
        transfers.progress(folder, "查找恢复标记")
        try:
            if folder.resolve(strict=True) != folder or linked(folder.lstat()):
                raise ValueError("目录已变为链接或重解析点")
            with os.scandir(folder) as entries:
                for entry in entries:
                    transfers.checkpoint()
                    if entry.name.lower().startswith(".cloudy-"):
                        continue
                    if folder == root and exclusions is not None and skip_volume_entry(entry.name, exclusions):
                        continue
                    try:
                        directory = entry.is_dir(follow_symlinks=False)
                        if not directory and not entry.name.lower().endswith(SUFFIX):
                            continue
                        path = Path(entry.path)
                        # On Windows DirEntry.stat() can report st_dev as zero.
                        info = path.lstat()
                        if linked(info) or info.st_dev != device or path in mounts:
                            continue
                        if directory:
                            pending.append(path)
                        elif stat.S_ISREG(info.st_mode):
                            markers.append(path)
                    except OSError as exc:
                        error(entry.path, exc)
        except (OSError, ValueError) as exc:
            error(folder, exc)
    return sorted(markers)


def restore_tree(state, directory, job_id=None):
    root = Path(os.path.abspath(Path(directory).expanduser()))
    result = {"directory": str(root), "found": 0, "restored": 0, "errors": [], "warnings": []}

    def error(path, exc):
        result["errors"].append(f"{path} · {exc}")
        state.log("error", path, exc)

    with lock(state.home / "work.lock"):
        if job_id is not None:
            check_restore_scope(state, job_id, root, whole_tree=True)
        if not root.is_dir() or root.resolve(strict=True) != root or linked(root.lstat()):
            raise ValueError("请选择实际存在的本地目录，链接或重解析点不能作为恢复起点")
        with transfers.tracking(state, "restore", root, "按各标记的存储目标", job_id) as transfer, restore_sources(state) as source:
            try:
                markers = find_markers(root, error)
                result["found"] = len(markers)
                for index, marker in enumerate(markers, 1):
                    transfers.progress(marker, f"递归恢复 {index}/{len(markers)}")
                    transfers.checkpoint(True)
                    try:
                        info = marker.lstat()
                        if marker.resolve(strict=True) != marker or linked(info) or not stat.S_ISREG(info.st_mode):
                            raise ValueError("恢复标记路径已变化")
                        aid, meta = read_marker(state, marker)
                        detail = _restore(state, marker, aid, meta, source)
                        if os.path.lexists(marker):
                            error(marker, detail)
                            continue
                        result["restored"] += 1
                        if os.path.lexists(marker.with_name(".cloudy-hold-" + aid)):
                            result["warnings"].append(detail)
                    except transfers.Cancelled:
                        raise
                    except Exception as exc:
                        error(marker, exc)
            except transfers.Cancelled:
                raise transfers.Cancelled(f"递归恢复已中断，已完成 {result['restored']} 项。剩余标记可再次恢复。") from None
            if result["errors"]:
                transfer.detail = f"已恢复 {result['restored']} 项，遇到 {len(result['errors'])} 个问题 · {result['errors'][0]}"
    return result
