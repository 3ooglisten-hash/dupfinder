"""Persistent scan state. Never used for deletion hashes."""
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading

BASE = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "dupfinder" / "scan-v3"
SESSION = BASE / "unfinished.json"


def root_ids(roots):
    result = []
    for path in roots:
        st = os.stat(path)
        result.append([st.st_dev, st.st_ino])
    return result


def checkpoint(settings):
    BASE.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=BASE, delete=False) as f:
        json.dump(settings, f)
    os.replace(f.name, SESSION)


def pending():
    try:
        return json.loads(SESSION.read_text("utf8"))
    except (OSError, ValueError):
        return None


def disk_key(path):
    """Map a local Windows volume to its physical disk. Fall back to volume."""
    real = os.path.realpath(path)
    fallback = ("volume", os.stat(real).st_dev)
    if os.name != "nt":
        return fallback
    import ctypes.wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    volume = ctypes.create_unicode_buffer(1024)
    guid = ctypes.create_unicode_buffer(1024)
    if not k.GetVolumePathNameW(real, volume, len(volume)) or not k.GetVolumeNameForVolumeMountPointW(volume, guid, len(guid)):
        return fallback
    k.CreateFileW.restype = w.HANDLE
    h = k.CreateFileW(guid.value.rstrip("\\"), 0, 7, None, 3, 0, None)
    if h == w.HANDLE(-1).value:
        return fallback
    try:
        data = (w.DWORD * 3)()
        count = w.DWORD()
        if k.DeviceIoControl(w.HANDLE(h), 0x2D1080, None, 0, data,
                             ctypes.sizeof(data), ctypes.byref(count), None) and count.value == 12 and data[1] != 0xffffffff:
            return ("disk", data[1])
    finally:
        k.CloseHandle(w.HANDLE(h))
    return fallback


class Cache:
    def __init__(self, roots, directory=BASE):
        directory.mkdir(parents=True, exist_ok=True)
        self.devices = [disk_key(p) for p in roots]
        self.lock = threading.Lock()
        self.db = sqlite3.connect(directory / "hashes.db", timeout=5, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS hashes (path TEXT, stage TEXT, stamp TEXT, digest TEXT, PRIMARY KEY(path,stage))")
        self.hits = self.writes = 0

    def close(self):
        try:
            self.db.commit()
        finally:
            self.db.close()

    def digest(self, e, algo, partial, compute):
        stage = algo + (":edges1-v1" if partial else ":full")
        def stamp():
            st = os.lstat(e.path)
            if (st.st_size != e.size or st.st_mtime_ns != e.mtime_ns or
                    (e.identity and e.identity != (st.st_dev, st.st_ino))):
                raise OSError("검사 중 변경된 파일")
            return repr((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        key = stamp()
        with self.lock:
            row = self.db.execute("SELECT digest FROM hashes WHERE path=? AND stage=? AND stamp=?",
                                  (e.path, stage, key)).fetchone()
            if row:
                self.hits += 1
                return row[0]
        digest = compute()
        if stamp() != key:
            raise OSError("해시 계산 중 변경된 파일")
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?)", (e.path, stage, key, digest))
            self.writes += 1
        return digest


class Protection:
    """Protect the source volume, including other selected roots on it."""
    def __init__(self, path):
        self.root = os.path.normcase(os.path.realpath(path))
        self.volume = os.stat(self.root).st_dev

    def contains(self, path):
        try:
            real = os.path.normcase(os.path.realpath(path))
            return (real == self.root or real.startswith(self.root.rstrip(os.sep) + os.sep)
                    or os.stat(real).st_dev == self.volume)
        except (OSError, ValueError):
            return True

    def apply(self, plan, preserve=False):
        protected = {it.cluster_id for it in plan if self.contains(it.path)}
        for it in plan:
            if it.cluster_id in protected:
                it.keep = (preserve and it.keep) or self.contains(it.path)
        return protected


def deletion_plan(plan, protection):
    if protection is None:
        return list(plan)
    result = []
    represented = set()
    for item in plan:
        if protection.contains(item.path):
            if not item.keep:
                raise ValueError("보호 드라이브에 삭제 대상이 있습니다. 다시 검사하세요.")
            if item.cluster_id in represented:
                continue
            represented.add(item.cluster_id)
        result.append(item)
    return result

