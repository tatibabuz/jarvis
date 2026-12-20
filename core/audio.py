"""Which processes are playing sound right now (Windows Core Audio through ctypes; nothing to install).

Only the process and whether its level is above silence are read, never the sound itself. A program that merely keeps
an audio stream open is not "playing". Call from any thread; every failure means "nobody", one signal less.
"""
from __future__ import annotations
import ctypes
import logging
import uuid
from ctypes import POINTER, byref, c_float, c_int, c_uint32, c_void_p

log = logging.getLogger("jarvis.audio")
SILENCE = 0.0005


def _guid(text: str):
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


ENUMERATOR, I_ENUMERATOR = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E"), _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
I_MANAGER2, I_CONTROL2 = _guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"), _guid("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D")
I_METER = _guid("C02216F6-8C67-4B5B-9D00-D008E73E0064")


def _call(obj: c_void_p, slot: int, *args, types: tuple = ()) -> int:
    """Method number `slot` of a COM object; negative = it failed."""
    table = ctypes.cast(ctypes.cast(obj, POINTER(c_void_p))[0], POINTER(c_void_p))
    return ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, *types)(table[slot])(obj, *args)


class _Objects:
    """COM objects of one look, released together."""
    def __init__(self):
        self.held: list[c_void_p] = []

    def new(self) -> c_void_p:
        self.held.append(c_void_p())
        return self.held[-1]

    def release(self) -> None:
        for o in reversed(self.held):
            if o:
                _call(o, 2)


def playing() -> set[int]:
    """Process ids with an active session above silence on any active output device."""
    ole = ctypes.WinDLL("ole32")
    started = ole.CoInitializeEx(None, 0) in (0, 1)              # S_OK, S_FALSE; otherwise already set up differently
    held, out = _Objects(), set()
    P, G = POINTER(c_void_p), c_void_p
    try:
        en, devices, n = held.new(), held.new(), c_uint32()
        if ole.CoCreateInstance(byref(ENUMERATOR), None, 23, byref(I_ENUMERATOR), byref(en)) < 0 or \
                _call(en, 3, 0, 1, byref(devices), types=(c_int, c_uint32, P)) < 0:         # render, active
            return out
        _call(devices, 3, byref(n), types=(POINTER(c_uint32),))
        for i in range(n.value):
            device, manager, sessions, count = held.new(), held.new(), held.new(), c_int()
            if _call(devices, 4, i, byref(device), types=(c_uint32, P)) < 0 or \
                    _call(device, 3, byref(I_MANAGER2), 23, None, byref(manager), types=(G, c_uint32, G, P)) < 0 or \
                    _call(manager, 5, byref(sessions), types=(P,)) < 0:
                continue
            _call(sessions, 3, byref(count), types=(POINTER(c_int),))
            for j in range(count.value):
                s, control, meter = held.new(), held.new(), held.new()
                state, pid, peak = c_int(), c_uint32(), c_float()
                if _call(sessions, 4, j, byref(s), types=(c_int, P)) < 0 or \
                        _call(s, 3, byref(state), types=(POINTER(c_int),)) < 0 or state.value != 1 or \
                        _call(s, 0, byref(I_CONTROL2), byref(control), types=(G, P)) < 0 or \
                        _call(s, 0, byref(I_METER), byref(meter), types=(G, P)) < 0:
                    continue
                _call(control, 14, byref(pid), types=(POINTER(c_uint32),))
                _call(meter, 3, byref(peak), types=(POINTER(c_float),))
                if pid.value and peak.value > SILENCE:
                    out.add(pid.value)
    except OSError as e:
        log.warning("audio sessions not readable: %s", e)
    finally:
        held.release()
        if started:
            ole.CoUninitialize()
    return out
