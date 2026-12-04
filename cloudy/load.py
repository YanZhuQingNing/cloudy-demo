"""System-wide CPU and busiest disk utilization over the same sample window."""
import ctypes
import os
from pathlib import Path
import time


class ScanDeferred(Exception):
    pass


def available_memory_mib():
    """Available physical memory for sizing the archive pipeline."""
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("remaining_fields", ctypes.c_uint64 * 5)]
        info = MemoryStatus()
        info.length = ctypes.sizeof(info)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
            raise OSError("无法读取可用内存")
        return info.available // 1024**2
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise OSError("系统未报告可用内存")


def proc_sample():
    cpu = [int(n) for n in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    disks = {}
    for line in Path("/proc/diskstats").read_text().splitlines():
        fields = line.split()
        if len(fields) >= 14 and not fields[2].startswith(("loop", "ram")):
            disks[fields[2]] = int(fields[12])  # milliseconds with I/O in progress
    return sum(cpu), cpu[3] + cpu[4], disks, time.monotonic()


def linux_load():
    total, idle, disks, then = proc_sample()
    time.sleep(1)
    end, idle_end, current, now = proc_sample()
    if end <= total or not disks.keys() & current.keys():
        raise OSError("系统未提供 CPU 或磁盘活动计数")
    cpu = 100 * (1 - (idle_end - idle) / (end - total))
    disk = max((current[n] - disks[n]) / (10 * (now - then)) for n in disks.keys() & current.keys())
    return cpu, min(100, max(0, disk))


def windows_load():
    from ctypes import wintypes as w
    pdh = ctypes.WinDLL("pdh")
    query, processor, disks = w.HANDLE(), w.HANDLE(), w.HANDLE()
    def checked(code):
        if code:
            raise OSError(f"Windows 性能计数器 0x{code & 0xffffffff:08x}")
    class Value(ctypes.Structure):
        _fields_ = [("status", w.DWORD), ("percent", ctypes.c_double)]
    class Item(ctypes.Structure):
        _fields_ = [("name", w.LPWSTR), ("value", Value)]
    checked(pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)))
    try:
        checked(pdh.PdhAddEnglishCounterW(query, r"\Processor(_Total)\% Processor Time", 0, ctypes.byref(processor)))
        checked(pdh.PdhAddEnglishCounterW(query, r"\PhysicalDisk(*)\% Idle Time", 0, ctypes.byref(disks)))
        checked(pdh.PdhCollectQueryData(query))
        time.sleep(1)
        checked(pdh.PdhCollectQueryData(query))
        cpu = Value()
        checked(pdh.PdhGetFormattedCounterValue(processor, 0x200, None, ctypes.byref(cpu)))
        size, count = w.DWORD(), w.DWORD()
        def array(buffer):
            return pdh.PdhGetFormattedCounterArrayW(disks, 0x200, ctypes.byref(size), ctypes.byref(count), buffer)
        code = array(None)
        if code & 0xffffffff != 0x800007d2:  # PDH_MORE_DATA
            checked(code)
        buf = ctypes.create_string_buffer(size.value)
        checked(array(buf))
        items = ctypes.cast(buf, ctypes.POINTER(Item))
        active = [100 - items[i].value.percent for i in range(count.value)
                  if items[i].name != "_Total" and items[i].value.status in (0, 1)]
        if cpu.status not in (0, 1) or not active:
            raise OSError("系统未提供 CPU 或磁盘利用率")
        return cpu.percent, min(100, max(0, max(active)))
    finally:
        pdh.PdhCloseQuery(query)


def utilization():
    return windows_load() if os.name == "nt" else linux_load()


class LoadGate:
    def __init__(self):
        self.next_sample = 0

    def check(self):
        if time.monotonic() < self.next_sample:
            return
        try:
            cpu, disk = utilization()
        except OSError as exc:
            raise ScanDeferred(f"无法读取系统负载（{exc}）") from exc
        if cpu >= 80 or disk >= 80:
            raise ScanDeferred(f"CPU {cpu:.0f}%，最忙磁盘 {disk:.0f}%")
        self.next_sample = time.monotonic() + 15
