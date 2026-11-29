"""Process identity for crash recovery (Phase C).

A PID alone is not an identity: Windows reuses PIDs. A recorded process counts as still alive
only if a process with that PID exists AND was created no later than the moment the record was
written (for an owner) or within a small window after it (for a child that Jarvis started).
"""
from __future__ import annotations
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

# `serve` runs windowless (Task Scheduler, pythonw.exe): every console program it starts (git, powershell, claude,
# test commands) would otherwise flash a console window of its own on the owner's screen. Children inherit it.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

CLOCK_SLACK = timedelta(seconds=2)
CHILD_START_WINDOW = timedelta(minutes=5)


@dataclass
class ProcInfo:
    pid: int
    created_at: datetime
    image: str  # full executable path, lower-case ("" if unavailable)


def process_info(pid: Optional[int]) -> Optional[ProcInfo]:
    if not pid or pid <= 0:
        return None
    if os.name != "nt":  # pragma: no cover - Jarvis runs on Windows
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        return ProcInfo(pid, datetime.fromtimestamp(0, timezone.utc), "")
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        code = wintypes.DWORD()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return None
        c, e, kt, ut = (wintypes.FILETIME() for _ in range(4))
        if not k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut)):
            return None
        ticks = (c.dwHighDateTime << 32) | c.dwLowDateTime  # 100 ns since 1601-01-01 UTC
        created = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        image = buf.value.lower() if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
        return ProcInfo(pid, created, image)
    finally:
        k.CloseHandle(h)


def _ts(value: str | datetime) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def owner_alive(pid: Optional[int], recorded_at: str | datetime) -> bool:
    """The process that wrote a record at `recorded_at` is still running (it must predate it)."""
    info = process_info(pid)
    return info is not None and info.created_at <= _ts(recorded_at) + CLOCK_SLACK


def child_alive(pid: Optional[int], started_at: str | datetime, images: tuple[str, ...]) -> Optional[ProcInfo]:
    """A child Jarvis started at about `started_at` is still running, and its executable name
    contains one of `images`. Returns its info, or None."""
    info = process_info(pid)
    if info is None:
        return None
    t = _ts(started_at)
    if not (t - CLOCK_SLACK <= info.created_at <= t + CHILD_START_WINDOW):
        return None
    name = os.path.basename(info.image)
    return info if any(i in name for i in images) else None
