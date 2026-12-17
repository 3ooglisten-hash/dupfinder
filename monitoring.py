"""Application-level hash read counters and Windows working set."""
import ctypes
import os
import threading
import time

_lock = threading.Lock()
_counts = {}
_devices = {}
_previous = {}
_last = 0.0


def reset(roots=(), devices=()):
    global _last
    with _lock:
        _counts.clear()
        _previous.clear()
        _devices.clear()
        for root, device in zip(roots, devices):
            drive = os.path.splitdrive(root)[0].upper()
            _devices.setdefault(device, set()).add(drive)
        _last = time.monotonic()


def add(path, size):
    drive = os.path.splitdrive(path)[0].upper()
    with _lock:
        _counts[drive] = _counts.get(drive, 0) + size


def memory():
    if os.name != 'nt':
        return None
    from ctypes import wintypes as w
    class Counters(ctypes.Structure):
        _fields_ = [('cb', w.DWORD), ('faults', w.DWORD), ('peak', ctypes.c_size_t),
                    ('current', ctypes.c_size_t), ('other', ctypes.c_size_t * 6)]
    stats = Counters()
    stats.cb = ctypes.sizeof(stats)
    if ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(stats), stats.cb):
        return stats.current
    return None


def sample():
    global _last
    with _lock:
        now = time.monotonic()
        elapsed = max(.001, now - _last)
        sets = list(_devices.values()) or [{k} for k in _counts]
        values = []
        for drives in sets:
            delta = sum(_counts.get(d,0)-_previous.get(d,0) for d in drives)
            values.append(f"{'/'.join(sorted(drives))} {delta/elapsed/1e6:.1f} MB/s")
        _previous.update(_counts)
        _last = now
    ram = memory()
    if ram is not None:
        values.append(f"메모리 {ram/1048576:.0f} MiB")
    return "   ·   ".join(values)
