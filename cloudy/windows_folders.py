"""Windows Common Item Dialog for selecting multiple filesystem folders."""
import ctypes as ct
from ctypes import wintypes as wt
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID


def _guid(value):
    return (ct.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


CLSID_FileOpenDialog = _guid("dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7")
IID_IFileOpenDialog = _guid("d57c7288-d4ad-4768-be02-9d969532d960")
IID_IFileDialogCustomize = _guid("e6fdd21a-163f-4975-9c8c-a69f1ba37034")
IID_IShellItem = _guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")
FOS_PICKFOLDERS, FOS_FORCEFILESYSTEM, FOS_ALLOWMULTISELECT = 0x20, 0x40, 0x200
SIGDN_FILESYSPATH = 0x80058000
ERROR_CANCELLED_HRESULT = 0x800704C7
CONTINUE_CHECKBOX = 1001

PTR = ct.c_void_p
OUT = ct.POINTER(PTR)
ole = ct.WinDLL("ole32")
shell = ct.WinDLL("shell32")
ole.CoInitializeEx.argtypes = (PTR, wt.DWORD)
ole.CoUninitialize.argtypes = ()
ole.CoUninitialize.restype = None
ole.CoCreateInstance.argtypes = (PTR, PTR, wt.DWORD, PTR, OUT)
ole.CoTaskMemFree.argtypes = (PTR,)
ole.CoTaskMemFree.restype = None
shell.SHCreateItemFromParsingName.argtypes = (wt.LPCWSTR, PTR, PTR, OUT)


def _check(result):
    if result < 0:
        raise ct.WinError(result)


def _method(slot, *args):
    # Slot numbers and parameter types follow the Windows SDK's ShObjIdl_core.h.
    return ct.WINFUNCTYPE(ct.c_long, *args)(slot, "COM method")


QueryInterface = _method(0, PTR, OUT)
Release = _method(2)
Show = _method(3, wt.HWND)
SetOptions = _method(9, wt.DWORD)
GetOptions = _method(10, ct.POINTER(wt.DWORD))
SetFolder = _method(12, PTR)
SetTitle = _method(17, wt.LPCWSTR)
SetOkButtonLabel = _method(18, wt.LPCWSTR)
GetResults = _method(27, OUT)
AddCheckButton = _method(8, wt.DWORD, wt.LPCWSTR, wt.BOOL)
GetCheckButtonState = _method(17, wt.DWORD, ct.POINTER(wt.BOOL))
GetCount = _method(7, ct.POINTER(wt.DWORD))
GetItemAt = _method(8, wt.DWORD, OUT)
GetDisplayName = _method(5, wt.DWORD, OUT)


@contextmanager
def _interface():
    pointer = PTR()
    try:
        yield pointer
    finally:
        if pointer:
            Release(pointer)


def _selected_paths(dialog):
    paths = []
    with _interface() as items:
        _check(GetResults(dialog, ct.byref(items)))
        count = wt.DWORD()
        _check(GetCount(items, ct.byref(count)))
        for i in range(count.value):
            with _interface() as item:
                _check(GetItemAt(items, i, ct.byref(item)))
                name = PTR()
                _check(GetDisplayName(item, SIGDN_FILESYSPATH, ct.byref(name)))
                try:
                    paths.append(Path(ct.wstring_at(name)))
                finally:
                    ole.CoTaskMemFree(name)
    return paths


def pick_batch(owner, start, pending_count):
    """Return (folders, continue_picking), or None if the batch was cancelled."""
    _check(ole.CoInitializeEx(None, 2))  # COINIT_APARTMENTTHREADED
    try:
        with _interface() as dialog, _interface() as custom, _interface() as folder:
            _check(ole.CoCreateInstance(CLSID_FileOpenDialog, None, 1, IID_IFileOpenDialog, ct.byref(dialog)))
            _check(shell.SHCreateItemFromParsingName(str(start), None, IID_IShellItem, ct.byref(folder)))
            _check(SetFolder(dialog, folder))
            options = wt.DWORD()
            _check(GetOptions(dialog, ct.byref(options)))
            _check(SetOptions(dialog, options.value | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_ALLOWMULTISELECT))
            title = "选择跳过目录" + (f"（已暂选 {pending_count} 个）" if pending_count else "")
            _check(SetTitle(dialog, title))
            _check(SetOkButtonLabel(dialog, "添加所选"))
            _check(QueryInterface(dialog, IID_IFileDialogCustomize, ct.byref(custom)))
            _check(AddCheckButton(custom, CONTINUE_CHECKBOX, "添加后继续选择其他位置", False))
            result = Show(dialog, owner)
            if result & 0xffffffff == ERROR_CANCELLED_HRESULT:
                return None
            _check(result)
            more = wt.BOOL()
            _check(GetCheckButtonState(custom, CONTINUE_CHECKBOX, ct.byref(more)))
            return _selected_paths(dialog), bool(more.value)
    finally:
        ole.CoUninitialize()
