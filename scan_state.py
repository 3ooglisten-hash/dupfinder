"""검사 상태 저장: 중단된 검사 설정, 해시 기록(캐시), 원본 보호.

해시 기록은 검사 속도를 높이는 데만 쓴다. 삭제 직전 검증은 기록을 쓰지 않고
파일을 다시 읽는다.
"""
import ctypes
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time

BASE = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "dupfinder" / "scan-v3"
SESSION = BASE / "unfinished.json"   # 이전 버전의 단일 이어하기 파일(읽기만 한다)
SESSIONS_DIR = "sessions"            # 검사마다 <id>.json 하나
DB_NAME = "hashes.db"
HISTORY_DAYS = 90            # 이 기간 동안 다시 보지 않은 파일의 기록은 지운다
_TOUCH_INTERVAL = 86400      # 마지막 사용 시각은 하루에 한 번만 갱신
# SSD에서 작은 파일 부분 해시를 동시에 몇 개 열지. 파일 하나 여는 대기 시간
# (보안 프로그램 검사 등)이 길어서 여러 개를 함께 열면 빨라진다. HDD나
# 종류를 모르는 디스크는 1(지금처럼 하나씩)로 둔다. 벤치마크 근거는 CHANGELOG.
SSD_READERS = 6


def root_ids(roots):
    result = []
    for path in roots:
        st = os.stat(path)
        result.append([st.st_dev, st.st_ino])
    return result


def _session_dir():
    return BASE / SESSIONS_DIR


def _session_path(job_id):
    name = "".join(c for c in str(job_id) if c.isalnum() or c in "-_")
    if not name:
        raise ValueError("검사 ID가 없습니다")
    return _session_dir() / f"{name}.json"


def checkpoint(settings):
    """이어하기 정보를 검사마다 따로 저장한다(settings["id"]).

    여러 창에서 동시에 검사해도 서로의 이어하기 정보를 덮어쓰지 않는다.
    실패하면 OSError/ValueError를 그대로 올린다. 호출측은 경고만 하고
    검사를 계속하면 된다.
    """
    target = _session_path(settings.get("id"))
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=target.parent,
                                     delete=False) as f:
        json.dump(settings, f)
    os.replace(f.name, target)
    # Keep a second complete copy so interrupted or corrupted JSON is recoverable.
    backup = target.with_suffix(".bak")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=target.parent,
                                     delete=False) as f:
        json.dump(settings, f)
    os.replace(f.name, backup)


def finish(job_id):
    """끝난 검사의 이어하기 정보를 지운다. 실패해도 조용히 넘어간다."""
    paths = [SESSION]
    try:
        paths.insert(0, _session_path(job_id))
        paths.insert(0, _session_path(job_id).with_suffix(".bak"))
    except ValueError:
        pass
    for path in paths:
        try:
            if path == SESSION and pending_file(path).get("id") != job_id:
                continue
            path.unlink()
        except (OSError, ValueError, AttributeError):
            pass


def pending_file(path):
    try:
        data = json.loads(Path(path).read_text("utf8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _str_list(values, *, required=False):
    return (isinstance(values, list) and (bool(values) or not required)
            and all(isinstance(v, str) and v for v in values))


def session_valid(data):
    """새 형식 이어하기 파일이 온전한지. 항목이 있는지뿐 아니라 자료형까지 본다.

    하나라도 어긋나면 sessions()가 백업(.bak)을 대신 쓴다. 제외 폴더처럼
    빠지면 검사 범위가 넓어지는 설정이 조용히 기본값으로 바뀌지 않게 한다.
    """
    if not isinstance(data, dict):
        return False
    roots = data.get("roots")
    ids = data.get("identities")
    return (_str_list(roots, required=True)
            and isinstance(ids, list) and len(ids) == len(roots)
            and all(isinstance(i, list) and len(i) == 2
                    and all(isinstance(n, int) and not isinstance(n, bool) for n in i)
                    for i in ids)
            and all(isinstance(data.get(k), bool) for k in ("combined", "protect", "precise"))
            and isinstance(data.get("excluded"), str)
            and _str_list(data.get("excluded_dirs"))
            and isinstance(data.get("id"), str))


def sessions():
    """가장 최근에 저장된 미완료 검사. 오래된 기록은 정리한다."""
    candidates = []
    limit = time.time() - HISTORY_DAYS * 86400
    try:
        files = list(_session_dir().glob("*.json"))
        files.extend(b for b in _session_dir().glob("*.bak") if not b.with_suffix(".json").exists())
    except OSError:
        files = []
    for path in files + [SESSION]:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < limit:
            try:
                path.unlink()
            except OSError:
                pass
            continue
        data = pending_file(path)
        if path != SESSION and not session_valid(data):
            backup = pending_file(path.with_suffix(".bak"))
            if session_valid(backup):
                data = backup
            elif not data:
                data = backup
        if data:
            candidates.append((mtime, data))
    return sorted(candidates, key=lambda c: c[0], reverse=True)


def pending():
    jobs = sessions()
    return jobs[0][1] if jobs else None


def _session_files(directory):
    try:
        return [p for p in (directory / SESSIONS_DIR).glob("*") if p.suffix in (".json",".bak")]
    except OSError:
        return []


def history_size(directory=None):
    """해시 기록과 중단 검사 파일이 차지하는 바이트 수."""
    directory = Path(directory or BASE)
    total = 0
    names = [directory / n for n in (DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm",
                                     SESSION.name)]
    for path in names + _session_files(directory):
        try:
            total += path.stat().st_size
        except OSError:
            pass
    return total


def clear_history(directory=None):
    """해시 기록과 중단 검사 파일을 지운다. 지우지 못한 파일 이름 목록을 돌려준다."""
    directory = Path(directory or BASE)
    failed = []
    names = [directory / n for n in (DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm",
                                     SESSION.name)]
    for path in names + _session_files(directory):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            failed.append(path.name)
    return failed


def _open_volume(real):
    """경로가 있는 볼륨을 권한 없이(조회 전용) 연다. 실패하면 None."""
    import ctypes.wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    volume = ctypes.create_unicode_buffer(1024)
    guid = ctypes.create_unicode_buffer(1024)
    if not k.GetVolumePathNameW(real, volume, len(volume)) or not k.GetVolumeNameForVolumeMountPointW(volume, guid, len(guid)):
        return None
    k.CreateFileW.restype = w.HANDLE
    h = k.CreateFileW(guid.value.rstrip("\\"), 0, 7, None, 3, 0, None)
    if h is None or h == w.HANDLE(-1).value:
        return None
    return k, w, h


def seek_penalty(path):
    """HDD처럼 탐색 비용이 있으면 True, SSD면 False, 모르면 None."""
    if os.name != "nt":
        return None
    try:
        opened = _open_volume(os.path.realpath(path))
    except (OSError, ValueError):
        return None
    if opened is None:
        return None
    k, w, h = opened
    try:
        # STORAGE_PROPERTY_QUERY{StorageDeviceSeekPenaltyProperty(7), 표준 조회(0)}
        query = (w.DWORD * 3)(7, 0, 0)
        # DEVICE_SEEK_PENALTY_DESCRIPTOR{Version, Size, IncursSeekPenalty}
        out = (w.DWORD * 3)()
        count = w.DWORD()
        if not k.DeviceIoControl(w.HANDLE(h), 0x2D1400, query, ctypes.sizeof(query),
                                 out, ctypes.sizeof(out), ctypes.byref(count), None):
            return None
        if count.value < 9:
            return None
        return bool(out[2] & 0xFF)
    finally:
        k.CloseHandle(w.HANDLE(h))


def disk_readers(path):
    """이 경로의 디스크에서 작은 파일을 동시에 몇 개 열지. SSD일 때만 여러 개."""
    return SSD_READERS if seek_penalty(path) is False else 1


def disk_key(path):
    """Map a local Windows volume to its physical disk. Fall back to volume."""
    real = os.path.realpath(path)
    fallback = ("volume", os.stat(real).st_dev)
    if os.name != "nt":
        return fallback
    opened = _open_volume(real)
    if opened is None:
        return fallback
    k, w, h = opened
    try:
        data = (w.DWORD * 3)()
        count = w.DWORD()
        if k.DeviceIoControl(w.HANDLE(h), 0x2D1080, None, 0, data,
                             ctypes.sizeof(data), ctypes.byref(count), None) and count.value == 12 and data[1] != 0xffffffff:
            return ("disk", data[1])
    finally:
        k.CloseHandle(w.HANDLE(h))
    return fallback


def _safe_disk_key(index, path):
    try:
        return disk_key(path)
    except (OSError, ValueError):
        return ("root", index)


class Cache:
    """해시 기록. 기록 파일에 문제가 생기면 기록 없이 계속 검사한다.

    기록을 열거나 읽거나 쓰다가 실패하면 ``error``에 이유를 남기고 그 뒤로는
    기록을 쓰지 않는다. 검사 자체는 멈추지 않는다.
    """

    def __init__(self, roots, directory=None):
        self.devices = [_safe_disk_key(i, p) for i, p in enumerate(roots)]
        # 장치마다 작은 파일을 동시에 몇 개 열지. 같은 장치면 같은 값이다.
        self.readers = {}
        for device, root in zip(self.devices, roots):
            self.readers.setdefault(device, disk_readers(root))
        self.lock = threading.Lock()
        self.hits = self.writes = 0
        self.error = ""
        self.db = None
        try:
            directory = Path(directory or BASE)
            directory.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(str(directory / DB_NAME), timeout=5,
                                      isolation_level=None, check_same_thread=False)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute("CREATE TABLE IF NOT EXISTS hashes (path TEXT, stage TEXT, stamp TEXT, "
                            "digest TEXT, seen INTEGER DEFAULT 0, PRIMARY KEY(path,stage))")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(hashes)")}
            if "seen" not in columns:   # 이전 버전 기록
                self.db.execute("ALTER TABLE hashes ADD COLUMN seen INTEGER DEFAULT 0")
            self.db.execute("DELETE FROM hashes WHERE seen < ?",
                            (int(time.time()) - HISTORY_DAYS * 86400,))
        except (sqlite3.Error, OSError) as exc:
            self._fail(exc)

    @property
    def enabled(self):
        return self.db is not None

    def _fail(self, exc):
        if not self.error:
            self.error = str(exc) or type(exc).__name__
        db, self.db = self.db, None
        if db is not None:
            try:
                db.close()
            except sqlite3.Error:
                pass

    def close(self):
        if self.db is None:
            return
        try:
            self.db.close()
        except sqlite3.Error:
            pass
        self.db = None

    def _lookup(self, path, stage, key):
        now = int(time.time())
        with self.lock:
            if self.db is None:
                return None
            try:
                row = self.db.execute("SELECT digest, seen FROM hashes WHERE path=? AND stage=? AND stamp=?",
                                      (path, stage, key)).fetchone()
                if row and (row[1] or 0) < now - _TOUCH_INTERVAL:
                    self.db.execute("UPDATE hashes SET seen=? WHERE path=? AND stage=?",
                                    (now, path, stage))
            except sqlite3.Error as exc:
                self._fail(exc)
                return None
            if row:
                self.hits += 1
                return row[0]
            return None

    def _store(self, path, stage, key, digest):
        with self.lock:
            if self.db is None:
                return
            try:
                self.db.execute("INSERT OR REPLACE INTO hashes VALUES(?,?,?,?,?)",
                                (path, stage, key, digest, int(time.time())))
                self.writes += 1
            except sqlite3.Error as exc:
                self._fail(exc)

    def digest(self, e, algo, partial, compute):
        stage = algo + (":edges1-v1" if partial else ":full")
        def stamp():
            st = os.lstat(e.path)
            if (st.st_size != e.size or st.st_mtime_ns != e.mtime_ns or
                    (e.identity and e.identity != (st.st_dev, st.st_ino))):
                raise OSError("검사 중 변경된 파일")
            return repr((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        key = stamp()
        cached = None if getattr(self,"precise",False) else self._lookup(e.path, stage, key)
        if cached:
            return cached
        digest = compute()
        if stamp() != key:
            raise OSError("해시 계산 중 변경된 파일")
        self._store(e.path, stage, key, digest)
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
    """삭제 작업에 넘길 항목. 보호 그룹은 보호 드라이브의 유지 파일 1개만 남긴다.

    보호 드라이브 밖의 유지 파일(예: CSV에서 유지로 표시된 사본)은 지우지도
    넘기지도 않는다. 그래야 그룹마다 유지 파일이 정확히 1개가 된다.
    """
    if protection is None:
        return list(plan)
    inside = {}
    for item in plan:
        inside[item.path] = protection.contains(item.path)
        if inside[item.path] and not item.keep:
            raise ValueError("보호 드라이브에 삭제 대상이 있습니다. 다시 검사하세요.")
    protected = {it.cluster_id for it in plan if inside[it.path]}
    result = []
    represented = set()
    for item in plan:
        if item.cluster_id in protected and item.keep:
            if not inside[item.path] or item.cluster_id in represented:
                continue
            represented.add(item.cluster_id)
        result.append(item)
    return result
