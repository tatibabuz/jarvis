"""OS-enforced read-only directories for the Claude Reviewer (Windows).

lock_readonly() replaces the directory's whole DACL with a single protected ACE that grants
the current user read/execute only (no ACE for any other principal, no OWNER RIGHTS entry)
and lets Windows propagate it to every child. Prompt instructions and Claude's tool settings
are separate layers; this one holds even if a write-capable tool is exposed by mistake.

verify_readonly() does not trust the ACL: it actually tries to create a file in every
directory and to open every file for append. Any success means the lock failed and the
review must not start.

The owner keeps the implicit READ_CONTROL/WRITE_DAC right, which is what unlock() uses to
restore access for cleanup. That is why the Reviewer additionally gets no tool able to run
code (it could otherwise call icacls); see core/reviewer.py.
"""
from __future__ import annotations
import ctypes
import os
import shutil
from ctypes import wintypes
from pathlib import Path

if os.name == "nt":
    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _P, _H = ctypes.c_void_p, wintypes.HANDLE
    _kernel.GetCurrentProcess.restype = _H
    _kernel.CloseHandle.argtypes = [_H]
    _kernel.LocalFree.argtypes = [_P]
    _kernel.LocalFree.restype = _P
    _advapi.OpenProcessToken.argtypes = [_H, wintypes.DWORD, ctypes.POINTER(_H)]
    _advapi.GetTokenInformation.argtypes = [_H, ctypes.c_int, _P, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    _advapi.ConvertSidToStringSidW.argtypes = [_P, ctypes.POINTER(wintypes.LPWSTR)]
    _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_P), _P]
    _advapi.GetSecurityDescriptorDacl.argtypes = [_P, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(_P),
                                                  ctypes.POINTER(wintypes.BOOL)]
    _advapi.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, _P, _P, _P, _P]
    _advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD

SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x4
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
SDDL_REVISION_1 = 1
READ_EXECUTE = "0x1200a9"  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE (includes SYNCHRONIZE)


class SandboxError(RuntimeError):
    pass


def current_user_sid() -> str:
    token = wintypes.HANDLE()
    if not _advapi.OpenProcessToken(_kernel.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise SandboxError(f"OpenProcessToken failed: {ctypes.get_last_error()}")
    try:
        size = wintypes.DWORD()
        _advapi.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not _advapi.GetTokenInformation(token, TOKEN_USER_CLASS, buf, size, ctypes.byref(size)):
            raise SandboxError(f"GetTokenInformation failed: {ctypes.get_last_error()}")
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        out = wintypes.LPWSTR()
        if not _advapi.ConvertSidToStringSidW(ctypes.c_void_p(psid), ctypes.byref(out)):
            raise SandboxError(f"ConvertSidToStringSidW failed: {ctypes.get_last_error()}")
        try:
            return out.value
        finally:
            _kernel.LocalFree(out)
    finally:
        _kernel.CloseHandle(token)


def _set_protected_dacl(path: Path, sddl: str) -> None:
    psd = ctypes.c_void_p()
    if not _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, SDDL_REVISION_1, ctypes.byref(psd), None):
        raise SandboxError(f"invalid SDDL ({ctypes.get_last_error()})")
    try:
        present, defaulted = wintypes.BOOL(), wintypes.BOOL()
        pdacl = ctypes.c_void_p()
        if not _advapi.GetSecurityDescriptorDacl(psd, ctypes.byref(present), ctypes.byref(pdacl),
                                                 ctypes.byref(defaulted)):
            raise SandboxError(f"GetSecurityDescriptorDacl failed: {ctypes.get_last_error()}")
        rc = _advapi.SetNamedSecurityInfoW(
            str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, pdacl, None)
        if rc != 0:
            raise SandboxError(f"SetNamedSecurityInfoW({path}) failed: {rc}")
    finally:
        _kernel.LocalFree(psd)


def lock_readonly(path: Path) -> None:
    if os.name != "nt":  # pragma: no cover - Jarvis targets Windows
        raise SandboxError("read-only sandbox is implemented for Windows only")
    sid = current_user_sid()
    # Children copied into `path` carry only inherited ACEs, so they are re-derived from this DACL.
    _set_protected_dacl(path, f"D:P(A;OICI;{READ_EXECUTE};;;{sid})")
    for p in path.rglob("*"):
        # Clear explicit ACEs a child might carry (e.g. created by mkdtemp) by forcing inheritance only.
        _set_protected_dacl(p, f"D:P(A;{'OICI;' if p.is_dir() else ';'}{READ_EXECUTE};;;{sid})")


def unlock(path: Path) -> None:
    sid = current_user_sid()
    _set_protected_dacl(path, f"D:P(A;OICI;FA;;;{sid})")
    for p in path.rglob("*"):
        _set_protected_dacl(p, f"D:P(A;{'OICI;' if p.is_dir() else ';'}FA;;;{sid})")


def verify_readonly(path: Path) -> list[str]:
    """Return every path where a write actually succeeded (empty list = lock holds)."""
    leaks: list[str] = []
    dirs = [path] + [p for p in path.rglob("*") if p.is_dir()]
    for d in dirs:
        probe = d / ".jarvis-write-probe"
        try:
            with open(probe, "x"):
                pass
            leaks.append(str(d))
            probe.unlink(missing_ok=True)
        except PermissionError:
            pass
    for f in path.rglob("*"):
        if f.is_file():
            try:
                with open(f, "ab"):
                    pass
                leaks.append(str(f))
            except PermissionError:
                pass
    return leaks


def remove_tree(path: Path) -> None:
    if path.exists():
        unlock(path)
        shutil.rmtree(path)
