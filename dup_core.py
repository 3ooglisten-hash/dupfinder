# -*- coding: utf-8 -*-
"""중복 파일 찾기 - 핵심 로직 (GUI 의존 없음).

이 모듈은 tkinter를 import하지 않는다. 그래야 단위 테스트가 가능하고
CLI/다른 GUI/스크립트에서도 그대로 재사용할 수 있다.

파이프라인
----------
1) scan_files()               : 하위 폴더 전체 파일 수집 (경로/크기/시각)
                                같은 실체(하드링크)는 1개만 남긴다
2) group_by_size()            : 크기별 그룹 (2개 미만은 후보에서 제외)
3) find_duplicate_clusters()  : 부분 해시(앞/뒤 1MB) -> 전체 SHA-256 확정
4) plan_deletion()            : 그룹마다 수정일이 가장 최신인 1개만 keep
5) verify_items()             : 계획 전체를 그룹 단위로 재검증
                                (유지 파일 확인 실패 시 그룹 통째로 보류)
6) delete_files()             : 완전 삭제 (읽기 전용 속성은 1회 재시도)
7) verify_and_delete()        : 검증 직후 삭제까지 한 작업으로 실행

compare_folders()는 두 폴더(예: C 드라이브 폴더와 D 드라이브 폴더)를 함께
스캔해 **양쪽에 걸친** 중복만 남기고, 첫 번째 폴더의 사본을 유지한다.

안전 원칙
---------
* 해시가 "완전히 일치"하는 확정 클러스터 안에서만 삭제 후보를 만든다.
* 삭제 직전에 verify_items()가 유지 파일과 대상의 내용을 다시 대조한다.
  (특히 CSV로 저장해두었다가 나중에 불러와 삭제하는 경우 필수)
* 유지 파일이 없거나 바뀐 그룹은 대상 전부를 보류한다.
* 하드링크는 용량 절감 효과가 없으므로 중복에서 제외한다.
* delete_files()는 삭제 직전에 크기/수정시간을 한 번 더 확인한다.
* 취소 신호는 CancelToken 하나로 모든 단계에 전달된다.
* 진행 콜백은 시간 기준(기본 0.25초)으로 스로틀링해서 GUI가 메시지
  폭주로 멈추지 않게 한다.
"""

from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import os
import stat
import sys
import tempfile
import threading
import monitoring
import next_features as features
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# ----------------------------------------------------------------------
# 설정
# ----------------------------------------------------------------------

CHUNK_SIZE = 1024 * 1024          # 1MB - 읽기/부분해시 단위
REPORT_INTERVAL = 0.25            # 진행 콜백 최소 간격(초)
DEFAULT_HASH_ALGO = "sha256"
MAX_RECORDED_FAILURES = 5000      # 메모리 보호용. 초과분은 건수만 집계

VIDEO_EXTS = {
    ".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm",
    ".m4v", ".mpg", ".mpeg", ".3gp", ".ts",
}
IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff",
    ".webp", ".heic", ".ico",
}
DOC_EXTS = {
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".pdf",
    ".txt", ".csv", ".hwp", ".exe", ".msi", ".zip", ".rar",
    ".7z", ".tar", ".gz",
}

CSV_FIELDS = [
    "cluster_id", "size_group", "path", "size", "type",
    "ctime", "mtime", "sha256", "plan", "mtime_ns",
]

# 진행 콜백 타입: Progress 객체 하나를 받는다.
ProgressCb = Optional[Callable[["Progress"], None]]


# ----------------------------------------------------------------------
# 공통 유틸
# ----------------------------------------------------------------------

class CancelToken:
    """작업 취소 신호.

    GUI 스레드에서 cancel()을 호출하고, 워커 스레드는 cancelled를
    확인한다. threading.Event 기반이라 스레드 안전하다.
    """

    def __init__(self) -> None:
        self._event = threading.Event()
        self.running = threading.Event()
        self.running.set()

    def pause(self):
        if not self._event.is_set():
            self.running.clear()

    def resume(self):
        self.running.set()

    def cancel(self) -> None:
        self._event.set()
        self.resume()

    @property
    def cancelled(self) -> bool:
        self.running.wait()
        return self._event.is_set()


class CsvFormatError(ValueError):
    """이 프로그램이 내보낸 형식이 아닌 CSV를 읽으려 할 때."""


@dataclass
class Progress:
    """워커 -> GUI 진행 상황 메시지.

    phase:
        scan      파일 스캔            (done=발견 수, total=None)
        partial   부분 해시 1차 필터   (done/total=후보 수)
        hash      전체 해시 확정       (done/total=해시 작업 수)
        verify    삭제 전 재검증       (done/total=검증 대상)
        delete    파일 삭제            (done/total=삭제 대상)
        emptydir  빈 폴더 검색         (done=확인한 폴더 수)
        rmdir     빈 폴더 삭제         (done/total=폴더 수)
    """

    phase: str
    done: int = 0
    total: Optional[int] = None
    message: str = ""


class _Throttle:
    """진행 콜백을 REPORT_INTERVAL 간격으로 제한해서 호출한다."""

    def __init__(self, report: ProgressCb, interval: float = REPORT_INTERVAL) -> None:
        self._report = report
        self._interval = interval
        self._last = 0.0

    def emit(self, phase: str, done: int = 0, total: Optional[int] = None,
             message: str = "", force: bool = False) -> None:
        if self._report is None:
            return
        now = time.perf_counter()
        if force or now - self._last >= self._interval:
            self._last = now
            self._report(Progress(phase, done, total, message))


def _iso(ts: float) -> str:
    """로컬 시각 float -> ISO 문자열. 실패하면 빈 문자열."""
    try:
        return _dt.datetime.fromtimestamp(ts).isoformat(sep=" ", timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def _parse_ts(text: Optional[str]) -> float:
    """ISO 문자열 -> 로컬 시각 float. 해석 불가면 0.0 (날짜는 표시용).

    Windows에서는 1970년 근처 값에 대해 .timestamp()가 OSError를 낼 수
    있으므로 OSError도 함께 처리한다.
    """
    if not text:
        return 0.0
    try:
        return _dt.datetime.fromisoformat(str(text).strip()).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        return 0.0


def _parse_int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return default


def human_size(num_bytes: float) -> str:
    """바이트 수를 1024 기준의 읽기 쉬운 크기로 표시한다."""
    try:
        size = int(num_bytes)
    except (TypeError, ValueError):
        return "0 B"
    if size <= 0:
        return "0 B"
    if size < 1024:
        return f"{size:,} B"
    units = ("KB", "MB", "GB", "TB", "PB")
    value = float(size)
    for index, unit in enumerate(units):
        value /= 1024.0
        if value < 1024.0 or index == len(units) - 1:
            break
    if value >= 100:
        # 반올림으로 1024 KB가 되어 단위가 어긋나는 것을 막는다.
        number = f"{int(value):,}"
    elif value >= 10:
        number = f"{value:.1f}"
    else:
        number = f"{value:.2f}"
    if "." in number:
        number = number.rstrip("0").rstrip(".")
    return f"{number} {unit}"


# ----------------------------------------------------------------------
# 파일 분류 / 확장자 처리
# ----------------------------------------------------------------------

def classify_ext(path: str) -> str:
    """화면 표시용 분류. 동일성 판단에는 전혀 쓰이지 않는다."""
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in DOC_EXTS:
        return "doc"
    return "other"


def parse_excluded_exts(raw_text: Optional[str]) -> set:
    """' .html, HTM ' -> {'.html', '.htm'}. 비어 있으면 빈 집합(전부 검사)."""
    if not raw_text:
        return set()
    result = set()
    for part in raw_text.split(","):
        part = part.strip().lower()
        if not part:
            continue
        if not part.startswith("."):
            part = "." + part
        result.add(part)
    return result


# ----------------------------------------------------------------------
# 보호 폴더 / 클라우드 파일
# ----------------------------------------------------------------------
#
# 프로그램들은 똑같은 DLL·런타임 파일을 각자 폴더에 하나씩 갖고 있고, 그게
# 있어야 돌아간다. 내용이 같다고 지우면 프로그램이나 개발 프로젝트가 깨진다.
# 그래서 아래 폴더는 검사할 때 들어가지 않고, 삭제 직전 검증에서도 막는다.

# 어느 위치에 있든 이 이름의 폴더는 들어가지 않는다 (소문자 비교).
PROTECTED_DIR_NAMES = frozenset({
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv",
    "site-packages", "appdata", "$recycle.bin", "system volume information",
    "windowsapps", "$windows.~bt", "$windows.~ws", "$winreagent", "config.msi",
})
# 드라이브 바로 아래에 있을 때만 막는 폴더 (예: C:\Windows).
PROTECTED_ROOT_DIR_NAMES = frozenset({
    "windows", "program files", "program files (x86)", "programdata",
    "recovery", "perflogs", "boot", "msocache",
})
# 위치가 다른 드라이브로 옮겨졌을 수도 있는 시스템 폴더는 환경 변수로 찾는다.
_SYSTEM_DIR_ENV_VARS = (
    "SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)",
    "ProgramW6432", "ProgramData", "LOCALAPPDATA", "APPDATA",
)

FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
# OneDrive "온라인 전용" 파일처럼 내용이 클라우드에만 있는 파일. 읽는 순간
# 파일 전체를 내려받으므로 해시하지 않는다.
_CLOUD_ONLY_ATTRS = (FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN
                     | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS)


def _abs_key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


@dataclass(frozen=True)
class ProtectionRules:
    """지우면 안 되는 폴더를 가리는 규칙. 디스크에 접근하지 않고 경로만 본다."""

    names: frozenset = PROTECTED_DIR_NAMES
    root_names: frozenset = PROTECTED_ROOT_DIR_NAMES
    system_dirs: Tuple[str, ...] = ()       # _abs_key 형식

    def _system_reason(self, key: str) -> str:
        for system_key in self.system_dirs:
            if _is_under(key, system_key):
                return "Windows 시스템·프로그램 폴더"
        return ""

    def dir_reason(self, path: str) -> str:
        """스캔 중 만난 폴더 하나가 보호 대상인지 (상위 폴더는 이미 통과한 상태)."""
        abs_path = os.path.abspath(path)
        trimmed = abs_path.rstrip("\\/") or abs_path
        name = os.path.basename(trimmed).lower()
        if name in self.names:
            return f"보호 폴더({name})"
        parent = os.path.dirname(trimmed)
        if name in self.root_names and os.path.dirname(parent) == parent:
            return "Windows 시스템·프로그램 폴더"
        return self._system_reason(os.path.normcase(abs_path))

    def path_reason(self, path: str, *, is_dir: bool = False) -> str:
        """경로나 그 상위 폴더 중 하나라도 보호 대상이면 그 이유. 없으면 ""."""
        abs_path = os.path.abspath(path)
        reason = self._system_reason(os.path.normcase(abs_path))
        if reason:
            return reason
        _drive, rest = os.path.splitdrive(abs_path)
        parts = [p for p in rest.replace("/", "\\").split("\\") if p]
        if not is_dir and parts:
            parts = parts[:-1]                  # 마지막은 파일 이름
        for index, part in enumerate(parts):
            low = part.lower()
            if low in self.names:
                return f"보호 폴더({low})"
            if index == 0 and low in self.root_names:
                return "Windows 시스템·프로그램 폴더"
        return ""


NO_PROTECTION = ProtectionRules(frozenset(), frozenset(), ())


def default_protection_rules() -> ProtectionRules:
    """현재 환경 변수 기준의 기본 보호 규칙."""
    keys = set()
    for var in _SYSTEM_DIR_ENV_VARS:
        value = os.environ.get(var)
        if value and os.path.isabs(value):
            keys.add(_abs_key(value))
    return ProtectionRules(system_dirs=tuple(sorted(keys)))


def _rules_or_default(rules: Optional[ProtectionRules]) -> ProtectionRules:
    return rules if rules is not None else default_protection_rules()


def check_scan_root(path: str,
                    rules: Optional[ProtectionRules] = None) -> str:
    """검사할 폴더로 써도 되는지. 안 되면 사용자에게 보여줄 이유를 돌려준다."""
    reason = _rules_or_default(rules).path_reason(path, is_dir=True)
    if not reason:
        return ""
    return (f"{reason} 안에 있는 폴더는 검사할 수 없습니다.\n"
            "프로그램과 시스템이 쓰는 파일은 내용이 같아도 각자 필요하기 "
            "때문에, 지우면 프로그램이 망가질 수 있습니다.")


def is_drive_root(path: str) -> bool:
    abs_path = os.path.abspath(path)
    return os.path.dirname(abs_path) == abs_path


def _is_cloud_only(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & _CLOUD_ONLY_ATTRS)


def _is_system_file(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_SYSTEM)


def onedrive_roots() -> Tuple[str, ...]:
    """이 PC의 OneDrive 폴더들 (환경 변수 기준)."""
    roots = set()
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = os.environ.get(var)
        if value and os.path.isabs(value):
            roots.add(_abs_key(value))
    return tuple(sorted(roots))


def in_onedrive(path: str, roots: Optional[Sequence[str]] = None) -> bool:
    """OneDrive로 동기화되는 위치인지. 여기서 지우면 클라우드에서도 지워진다."""
    key = _abs_key(path)
    return any(_is_under(key, root)
               for root in (onedrive_roots() if roots is None else roots))


_KNOWN_FOLDER_IDS = {
    "downloads": "374DE290-123F-4565-9164-39C4925E467B",
    "pictures": "33E28130-4E1E-4676-835A-98395C3BC3BB",
    "documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
    "desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
}


def known_folder(name: str) -> str:
    """다운로드/사진/문서/바탕 화면의 실제 위치.

    OneDrive 폴더 백업을 켜면 문서·사진·바탕 화면이 OneDrive 안으로
    옮겨지므로 ~/Documents 같은 고정 경로는 틀린 곳을 가리킨다. Windows에
    실제 위치를 묻고, 실패하면 홈 폴더 기준 경로로 돌아간다.
    """
    fallback = os.path.expanduser("~/" + name.capitalize())
    guid_text = _KNOWN_FOLDER_IDS.get(name)
    if sys.platform != "win32" or guid_text is None:
        return fallback
    try:
        import ctypes
        import uuid

        class _GUID(ctypes.Structure):
            _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                        ("Data3", ctypes.c_ushort),
                        ("Data4", ctypes.c_ubyte * 8)]

        u = uuid.UUID(guid_text)
        guid = _GUID(u.time_low, u.time_mid, u.time_hi_version,
                     (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        out = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(guid), 0, None, ctypes.byref(out))
        try:
            if hr != 0 or not out.value:
                return fallback
            return out.value
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except Exception:                                   # noqa: BLE001
        return fallback


# ----------------------------------------------------------------------
# 1단계: 스캔
# ----------------------------------------------------------------------

@dataclass
class FileEntry:
    path: str
    size: int
    ctime: float
    mtime: float
    mtime_ns: int = 0
    side: int = -1      # 두 폴더 비교에서 스캔한 폴더 번호(0/1). 그 외 -1
    identity: Optional[Tuple[int, int]] = None

@dataclass
class ScanResult:
    entries: List[FileEntry]
    errors: List[Tuple[str, str]]
    excluded: int
    skipped_empty: int = 0
    skipped_hardlinks: int = 0
    cancelled: bool = False
    skipped_links: int = 0      # 따라가지 않은 정션/심볼릭 링크 수
    skipped_protected: int = 0  # 들어가지 않은 보호 폴더 + 시스템 속성 파일 수
    skipped_cloud: int = 0      # 클라우드에만 있어 건너뛴 파일 수


# 정션(마운트 지점)과 심볼릭 링크의 재분석 지점 태그. OneDrive 같은 클라우드
# 파일도 재분석 지점이지만 실제 내용이 이 폴더 소속이므로 건너뛰지 않는다.
_LINK_REPARSE_TAGS = {
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
}


def _is_link_stat(st: os.stat_result) -> bool:
    """lstat 결과가 심볼릭 링크 또는 정션인지."""
    if stat.S_ISLNK(st.st_mode):
        return True
    return getattr(st, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def _is_link(path: str) -> bool:
    try:
        return _is_link_stat(os.lstat(path))
    except OSError:
        return False


def excluded_path(path, folders):
    if not folders:
        return False
    key = os.path.normcase(os.path.abspath(path))
    return any(key == base or key.startswith(base.rstrip(os.sep) + os.sep)
               for base in (os.path.normcase(os.path.abspath(f)) for f in folders))


def _walk_no_links(root_dir: str, onerror: Callable[[OSError], None],
                   on_link: Optional[Callable[[str], None]] = None,
                   rules: Optional[ProtectionRules] = None,
                   on_protected: Optional[Callable[[str], None]] = None, excluded_dirs=()):
    """os.walk(topdown) 와 같지만 하위 정션/심볼릭 링크 폴더로 내려가지 않는다.

    Windows의 os.walk는 정션을 따라간다(정션은 islink가 False). 그러면
    사용자가 고르지 않은 바깥 폴더의 파일이 검사·삭제 대상이 되고, 자기
    자신을 가리키는 정션에서는 끝없이 내려간다. 세 번째 값 all_dirs에는
    링크 폴더도 포함한다(빈 폴더 판정에서 "남아 있는 하위 폴더"로 셈).
    rules를 주면 보호 폴더(.git, Program Files 등)에도 내려가지 않는다.
    """
    if features.VAULT in os.path.normcase(os.path.abspath(root_dir)).split(os.sep) or excluded_path(root_dir, excluded_dirs):
        return
    for dirpath, dirnames, filenames in os.walk(root_dir, onerror=onerror):
        all_dirs = list(dirnames)
        kept = []
        for d in dirnames:
            full = os.path.join(dirpath, d)
            if d.casefold() == features.VAULT or excluded_path(full, excluded_dirs):
                continue
            if _is_link(full):
                if on_link is not None:
                    on_link(full)
            elif rules is not None and rules.dir_reason(full):
                if on_protected is not None:
                    on_protected(full)
            else:
                kept.append(d)
        dirnames[:] = kept
        yield dirpath, all_dirs, filenames


def scan_files(root_dir: str, *, excluded_dirs=(), excluded_exts: Iterable[str] = (),
               skip_empty: bool = True, cancel: Optional[CancelToken] = None,
               report: ProgressCb = None,
               seen_identity: Optional[Set[Tuple[int, int]]] = None,
               rules: Optional[ProtectionRules] = None
               ) -> ScanResult:
    """root_dir 이하 모든 파일의 경로/stat 정보를 수집한다.

    같은 실제 파일을 가리키는 하드링크는 한 번만 목록에 넣는다. 링크를
    지워도 용량이 줄지 않기 때문에 중복으로 계산하면 사용자를 속이게 된다.
    seen_identity를 넘기면 여러 폴더를 스캔할 때 하드링크 판정을 공유한다.

    보호 폴더(rules, 기본값은 default_protection_rules())에는 들어가지 않고,
    시스템 속성 파일(desktop.ini 등)과 클라우드에만 있는 파일은 건너뛴다.
    root_dir 자체가 보호 대상인지는 호출측이 check_scan_root()로 확인한다.
    """
    emit = _Throttle(report).emit
    rules = _rules_or_default(rules)
    excluded_set = {e.lower() for e in excluded_exts}
    entries: List[FileEntry] = []
    errors: List[Tuple[str, str]] = []
    if seen_identity is None:
        seen_identity = set()
    excluded = skipped_empty = skipped_hardlinks = skipped_links = 0
    skipped_protected = skipped_cloud = 0
    cancelled = False

    def on_walk_error(err: OSError) -> None:
        errors.append((getattr(err, "filename", "") or "", str(err)))

    def on_link(_path: str) -> None:
        nonlocal skipped_links
        skipped_links += 1

    def on_protected(_path: str) -> None:
        nonlocal skipped_protected
        skipped_protected += 1

    for dirpath, _dirs, filenames in _walk_no_links(
            root_dir, on_walk_error, on_link, rules, on_protected, excluded_dirs):
        if cancel is not None and cancel.cancelled:
            cancelled = True
            break
        for name in filenames:
            if cancel and cancel.cancelled:
                cancelled = True
                break
            if excluded_set and os.path.splitext(name)[1].lower() in excluded_set:
                excluded += 1
                continue
            full = os.path.join(dirpath, name)
            try:
                # lstat: 파일 심볼릭 링크를 따라가지 않는다. 일반 파일은
                # stat과 같은 값(크기/시각/inode)을 준다.
                st = os.lstat(full)
            except OSError as exc:
                # 스캔 도중 삭제/잠김 등 - 건너뛰고 기록만 남긴다.
                errors.append((full, str(exc)))
                continue
            if _is_link_stat(st):
                skipped_links += 1
                continue
            if _is_system_file(st):
                skipped_protected += 1
                continue
            if _is_cloud_only(st):
                skipped_cloud += 1
                continue
            if skip_empty and st.st_size == 0:
                skipped_empty += 1
                continue
            identity = (st.st_dev, st.st_ino)
            if st.st_ino and identity in seen_identity:
                skipped_hardlinks += 1
                continue
            if st.st_ino:
                seen_identity.add(identity)
            entries.append(FileEntry(full, st.st_size, st.st_ctime, st.st_mtime,
                                     st.st_mtime_ns, identity=identity if st.st_ino else None))
            emit("scan", len(entries), None)

    emit("scan", len(entries), None, force=True)
    return ScanResult(entries, errors, excluded, skipped_empty,
                      skipped_hardlinks, cancelled, skipped_links,
                      skipped_protected, skipped_cloud)


# ----------------------------------------------------------------------
# 2단계: 크기 그룹
# ----------------------------------------------------------------------

def group_by_size(entries: Iterable[FileEntry]) -> Dict[int, List[FileEntry]]:
    """크기가 같은 파일이 2개 이상인 그룹만 반환한다."""
    by_size: Dict[int, List[FileEntry]] = {}
    for e in entries:
        by_size.setdefault(e.size, []).append(e)
    return {size: es for size, es in by_size.items() if len(es) >= 2}


# ----------------------------------------------------------------------
# 3단계: 해시
# ----------------------------------------------------------------------

def partial_digest(path: str, size: Optional[int] = None,
                   algo: str = DEFAULT_HASH_ALGO) -> Tuple[str, bool]:
    """앞 1MB + 뒤 1MB 해시.

    반환값의 두 번째 값이 True이면 "파일 전체를 읽었다"는 뜻이고,
    이때 다이제스트는 full_digest()의 결과와 완전히 같다(가운데 구멍이
    없도록 잘라서 이어 붙이기 때문). 그래서 작은 파일은 전체 해시를
    다시 계산할 필요가 없다.
    """
    if size is None:
        size = os.path.getsize(path)
    h = hashlib.new(algo)
    if size <= 0:
        return h.hexdigest(), True
    with open(path, "rb") as f:
        head = f.read(min(CHUNK_SIZE, size))
        monitoring.add(path, len(head))
        h.update(head)
        covered = len(head)
        if size > covered:
            start = max(size - CHUNK_SIZE, covered)
            f.seek(start)
            tail = f.read(CHUNK_SIZE)
            monitoring.add(path, len(tail))
            h.update(tail)
            return h.hexdigest(), start == covered
    return h.hexdigest(), True


def full_digest(path: str, algo: str = DEFAULT_HASH_ALGO, cancel=None) -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        while True:
            if cancel and cancel.cancelled:
                raise OSError("검사 중단")
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            monitoring.add(path, len(chunk))
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Cluster:
    cluster_id: int
    size: int
    digest: str
    entries: List[FileEntry]


@dataclass
class ClusterResult:
    clusters: List[Cluster]
    errors: List[Tuple[str, str]]
    candidates: int
    cancelled: bool = False


def find_duplicate_clusters(size_groups: Dict[int, List[FileEntry]], *,
                            cancel: Optional[CancelToken] = None,
                            report: ProgressCb = None,
                            algo: str = DEFAULT_HASH_ALGO) -> ClusterResult:
    """부분 해시로 후보를 줄인 뒤 전체 해시로 확정한다.

    1패스(부분 해시)에서 전체 파일을 읽은 항목은 2패스에서 다시 읽지
    않는다. 2패스는 1패스 결과를 모두 모은 뒤 시작하므로 진행률의
    분모(done/total)가 실제 작업량과 일치한다.
    """
    emit = _Throttle(report).emit
    groups = {size: es for size, es in size_groups.items() if len(es) >= 2}
    candidates = sum(len(es) for es in groups.values())
    errors: List[Tuple[str, str]] = []
    clusters: List[Cluster] = []

    # ---- 1패스: 부분 해시 -------------------------------------------
    staged: List[Tuple[int, Dict[str, List[FileEntry]], Dict[str, str]]] = []
    done = 0
    for size in sorted(groups):
        if cancel is not None and cancel.cancelled:
            return ClusterResult(clusters, errors, candidates, True)
        buckets: Dict[str, List[FileEntry]] = {}
        whole: Dict[str, str] = {}   # 부분해시가 곧 전체해시인 경로
        for e in groups[size]:
            if cancel is not None and cancel.cancelled:
                return ClusterResult(clusters, errors, candidates, True)
            try:
                digest, covers_all = partial_digest(e.path, e.size, algo)
            except OSError as exc:
                errors.append((e.path, f"부분 해시 실패: {exc}"))
                done += 1
                continue
            buckets.setdefault(digest, []).append(e)
            if covers_all:
                whole[e.path] = digest
            done += 1
            emit("partial", done, candidates)
        staged.append((size, buckets, whole))
    emit("partial", done, candidates, force=True)

    # ---- 2패스: 전체 해시 -------------------------------------------
    full_work = sum(
        len(bucket)
        for _size, buckets, _whole in staged
        for bucket in buckets.values()
        if len(bucket) >= 2
    )
    full_done = 0
    cluster_id = 0
    for size, buckets, whole in staged:
        for _partial in sorted(buckets):
            bucket = buckets[_partial]
            if len(bucket) < 2:
                continue
            by_full: Dict[str, List[FileEntry]] = {}
            for e in bucket:
                if cancel is not None and cancel.cancelled:
                    return ClusterResult(clusters, errors, candidates, True)
                if e.path in whole:
                    digest = whole[e.path]
                else:
                    try:
                        digest = full_digest(e.path, algo)
                    except OSError as exc:
                        errors.append((e.path, f"전체 해시 실패: {exc}"))
                        full_done += 1
                        continue
                by_full.setdefault(digest, []).append(e)
                full_done += 1
                emit("hash", full_done, full_work)
            for digest in sorted(by_full):
                entries = sorted(by_full[digest], key=lambda x: x.path)
                if len(entries) >= 2:
                    cluster_id += 1
                    clusters.append(Cluster(cluster_id, size, digest, entries))
    emit("hash", full_done, full_work, force=True)
    return ClusterResult(clusters, errors, candidates, False)


# ----------------------------------------------------------------------
# 4단계: 삭제 계획
# ----------------------------------------------------------------------

@dataclass
class PlanItem:
    path: str
    size: int
    ctime: float
    mtime: float
    cluster_id: int
    digest: str
    keep: bool
    mtime_ns: int = 0
    side: int = -1      # 두 폴더 비교에서 어느 폴더 소속인지(0/1). 그 외 -1

    @property
    def kind(self) -> str:
        return classify_ext(self.path)


def plan_deletion(clusters: Sequence[Cluster]) -> List[PlanItem]:
    """클러스터마다 mtime이 가장 최신인 1개만 keep.

    mtime이 완전히 같으면 경로 문자열이 큰 쪽을 유지한다(결정적 동작).
    """
    plan: List[PlanItem] = []
    for cluster in clusters:
        keeper = max(cluster.entries, key=lambda e: (e.mtime, e.path))
        for e in cluster.entries:
            plan.append(PlanItem(
                path=e.path, size=e.size, ctime=e.ctime, mtime=e.mtime,
                cluster_id=cluster.cluster_id, digest=cluster.digest,
                keep=(e is keeper), mtime_ns=e.mtime_ns,
            ))
    return plan


def find_duplicates(root_dir: str, *, excluded_dirs=(), cache=None, excluded_exts: Iterable[str] = (),
                    skip_empty: bool = True,
                    cancel: Optional[CancelToken] = None,
                    report: ProgressCb = None,
                    algo: str = DEFAULT_HASH_ALGO,
                    rules: Optional[ProtectionRules] = None) -> "FindResult":
    """1~4단계 전체 실행."""
    t0 = time.perf_counter()
    scan = scan_files(root_dir, excluded_exts=excluded_exts,
                      skip_empty=skip_empty, cancel=cancel, report=report,
                      rules=rules, excluded_dirs=excluded_dirs)
    t1 = time.perf_counter()

    groups = group_by_size(scan.entries)
    t2 = time.perf_counter()

    if cache:
        clustered = _parallel_clusters(groups, cancel=cancel, algo=algo, report=report, cache=cache)
    else:
        clustered = find_duplicate_clusters(groups, cancel=cancel, algo=algo, report=report)
    t3 = time.perf_counter()

    plan = plan_deletion(clustered.clusters)
    return FindResult(
        scan=scan,
        clusters=clustered.clusters,
        plan=plan,
        candidates=clustered.candidates,
        group_count=len(groups),
        hash_errors=clustered.errors,
        timings={"scan": t1 - t0, "group": t2 - t1, "hash": t3 - t2,
                 "total": t3 - t0},
        cancelled=scan.cancelled or clustered.cancelled,
    )


@dataclass
class FindResult:
    scan: ScanResult
    clusters: List[Cluster]
    plan: List[PlanItem]
    candidates: int
    group_count: int
    timings: Dict[str, float]
    hash_errors: List[Tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False
    # 두 폴더 비교(compare_folders)일 때만 채워진다.
    roots: Tuple[str, ...] = ()
    combined: bool = False
    primary_extra: int = 0      # 유지 쪽 폴더 안에서만 겹쳐 결과에서 뺀 사본 수

    @property
    def errors(self) -> List[Tuple[str, str]]:
        return list(self.scan.errors) + list(self.hash_errors)

    @property
    def delete_targets(self) -> List[PlanItem]:
        return [it for it in self.plan if not it.keep]


# ----------------------------------------------------------------------
# 두 폴더 비교 (예: C 폴더와 D 폴더에 겹치는 파일)
# ----------------------------------------------------------------------

def _root_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _is_under(path_key: str, root_key: str) -> bool:
    """path_key가 root_key 자신이거나 그 하위인지 (둘 다 _root_key 결과)."""
    if path_key == root_key:
        return True
    prefix = root_key if root_key.endswith(os.sep) else root_key + os.sep
    return path_key.startswith(prefix)


def side_of(path: str, roots: Sequence[str]) -> int:
    """path가 roots 중 몇 번째 폴더 아래에 있는지. 어디에도 없으면 -1."""
    key = _root_key(path)
    for index, root in enumerate(roots):
        if _is_under(key, _root_key(root)):
            return index
    return -1


def validate_compare_roots(*roots: str) -> None:
    """비교할 폴더가 2개 이상이고, 서로 같거나 포함 관계가 아닌지 확인."""
    if len(roots) < 2:
        raise ValueError("비교하려면 폴더가 2개 이상 필요합니다.")
    keys = []
    for number, path in enumerate(roots, 1):
        if not path or not os.path.isdir(path):
            raise ValueError(f"{number}번 폴더를 찾을 수 없습니다: {path}")
        keys.append(_root_key(path))
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            if a == b:
                raise ValueError(
                    f"{i + 1}번과 {j + 1}번이 같은 폴더입니다.")
            if _is_under(a, b) or _is_under(b, a):
                raise ValueError(
                    f"{i + 1}번과 {j + 1}번 중 한 폴더가 다른 폴더 안에 "
                    "들어 있습니다.\n서로 겹치지 않는 폴더를 선택하세요.")


def _merge_scans(scans: Sequence[ScanResult]) -> ScanResult:
    merged = ScanResult([], [], 0)
    for sc in scans:
        merged.entries.extend(sc.entries)
        merged.errors.extend(sc.errors)
        merged.excluded += sc.excluded
        merged.skipped_empty += sc.skipped_empty
        merged.skipped_hardlinks += sc.skipped_hardlinks
        merged.skipped_links += sc.skipped_links
        merged.skipped_protected += sc.skipped_protected
        merged.skipped_cloud += sc.skipped_cloud
        merged.cancelled = merged.cancelled or sc.cancelled
    return merged


def _cross_clusters(clusters: Sequence[Cluster]
                    ) -> Tuple[List[Cluster], int]:
    """2개 이상의 폴더에 걸친 클러스터만 남긴다.

    side 번호가 작을수록 우선순위가 높다. 그룹에 있는 폴더 중 우선순위가
    가장 높은 폴더에서는 최신 수정 파일 1개만 대표로 남기고(=유지 파일),
    그 폴더 안에서만 겹치는 나머지 사본은 결과에서 뺀다. 그래서 그룹마다
    유지 파일이 정확히 1개라는 verify_items()의 조건을 그대로 만족하고,
    가장 우선인 폴더의 파일은 이 비교로 지워지지 않는다.
    """
    result: List[Cluster] = []
    dropped = 0
    for cluster in clusters:
        sides = {e.side for e in cluster.entries}
        if len(sides) < 2:
            continue
        top = min(sides)
        tops = [e for e in cluster.entries if e.side == top]
        others = [e for e in cluster.entries if e.side != top]
        representative = max(tops, key=lambda e: (e.mtime, e.path))
        dropped += len(tops) - 1
        others.sort(key=lambda e: (e.side, e.path))
        result.append(Cluster(len(result) + 1, cluster.size, cluster.digest,
                              [representative] + others))
    return result, dropped


def plan_keep_first(clusters: Sequence[Cluster], *, include_local=False) -> List[PlanItem]:
    """그룹마다 우선순위가 가장 높은 폴더(side가 가장 작은 쪽)의 파일 1개를
    유지하고 나머지는 삭제.

    2개 이상의 폴더에 걸치지 않은 그룹은 계획에서 뺀다.
    """
    plan: List[PlanItem] = []
    for cluster in clusters:
        sides = {e.side for e in cluster.entries if e.side >= 0}
        if not sides or (not include_local and len(sides) < 2):
            continue
        top = min(sides)
        keeper = max((e for e in cluster.entries if e.side == top),
                     key=lambda e: (e.mtime, e.path))
        for e in cluster.entries:
            plan.append(PlanItem(
                path=e.path, size=e.size, ctime=e.ctime, mtime=e.mtime,
                cluster_id=cluster.cluster_id, digest=cluster.digest,
                keep=(e is keeper), mtime_ns=e.mtime_ns, side=e.side,
            ))
    return plan


def _scan_roots(roots: Sequence[str], *, excluded_dirs=(), excluded_exts: Iterable[str],
                skip_empty: bool, cancel: Optional[CancelToken],
                report: ProgressCb,
                rules: Optional[ProtectionRules] = None) -> ScanResult:
    """여러 폴더를 차례로 스캔한다. 진행 수는 폴더를 넘어가도 누적된다.

    각 파일에 '어느 폴더를 걸어서 찾았는지'(side)를 기록한다. 경로를 매번
    realpath로 다시 분류하지 않으므로 빠르고, 폴더 안의 정션/심볼릭 링크가
    다른 쪽 폴더를 가리켜도 화면에 보이는 경로 기준으로 소속이 정해진다.
    """
    seen: Set[Tuple[int, int]] = set()
    scans: List[ScanResult] = []
    offset = 0
    for index, root in enumerate(roots):
        shifted: ProgressCb = None
        if report is not None:
            def shifted(p: Progress, base: int = offset) -> None:
                report(Progress(p.phase, p.done + base, p.total, p.message))
        sc = scan_files(root, excluded_exts=excluded_exts,
                        skip_empty=skip_empty, cancel=cancel,
                        report=shifted, seen_identity=seen, rules=rules, excluded_dirs=excluded_dirs)
        for entry in sc.entries:
            entry.side = index
        scans.append(sc)
        offset += len(sc.entries)
        if sc.cancelled:
            break
    return _merge_scans(scans)


def _parallel_scan(roots, *, report, cache=None, **options):
    """각 경로를 독립 탐색한 뒤 우선순위 순서로 하드링크를 제거한다."""
    counts = [0] * len(roots)
    lock = threading.Lock()

    devices = cache.devices if cache else list(range(len(roots)))
    partitions = {}
    for side, device in enumerate(devices):
        partitions.setdefault(device, []).append(side)
    scans = [None] * len(roots)
    def scan(side):
        def update(progress):
            with lock:
                counts[side] = progress.done
                detail = "  ·  ".join(f"{i+1}순위 {v:,}개" for i,v in enumerate(counts[:4]))
                report(Progress("scan", sum(counts), None, detail))
        return scan_files(roots[side], report=update if report else None, **options)

    def run_device(indices):
        for side in indices:
            scans[side] = scan(side)
            if scans[side].cancelled:
                break

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(run_device, partitions.values()))
    seen = set()
    for side, result in enumerate(scans):
        if result is None:
            continue
        unique = []
        for entry in result.entries:
            if entry.identity:
                if entry.identity in seen:
                    result.skipped_hardlinks += 1
                    continue
                seen.add(entry.identity)
            entry.side = side
            unique.append(entry)
        result.entries = unique
    return _merge_scans([sc for sc in scans if sc is not None])


def bounded_read(pool, read, batch, limit, cancel):
    pending = deque()
    records = []
    try:
        for item in batch:
            if cancel and cancel.cancelled:
                break
            if len(pending) >= limit:
                record = pending.popleft().result()
                if record:
                    records.append(record)
            if cancel and cancel.cancelled:
                break
            pending.append(pool.submit(read, item))
        while pending and not (cancel and cancel.cancelled):
            record = pending.popleft().result()
            if record:
                records.append(record)
        return records
    finally:
        for task in pending:
            task.cancel()


def _parallel_clusters(groups, *, cancel, report, algo, cache=None):
    """폴더마다 한 작업자가 읽고, 각 단계가 끝날 때 모든 폴더의 결과를 합친다."""
    errors = []
    emit = _Throttle(report).emit
    lock = threading.Lock()
    candidates = sum(map(len, groups.values()))

    def run_pass(source, phase):
        jobs = {}
        total = done = 0
        for bucket in source:
            if len(bucket) < 2:
                continue
            for entry, cached in bucket:
                jobs.setdefault(cache.devices[max(0, entry.side)] if cache else entry.side, []).append((entry, cached))
                total += 1

        progress = [0] * len(jobs)
        totals = list(map(len, jobs.values()))
        readers = getattr(cache, "readers", None) or {}

        def one(index, size_of_batch, entry, cached):
            """파일 하나를 해시해 (키, 항목)을 돌려준다. 실패나 중단이면 None."""
            nonlocal done
            if cancel and cancel.cancelled:
                return None
            record = None
            try:
                if cache and phase == "partial":
                    small = entry.size <= 2 * CHUNK_SIZE
                    digest = cache.digest(entry, algo, not small,
                        lambda: partial_digest(entry.path, entry.size, algo)[0])
                    cached = digest if small else None
                elif cache:
                    digest = cached or cache.digest(entry, algo, False,
                        lambda: full_digest(entry.path, algo, cancel))
                elif phase == "partial":
                    digest, whole = partial_digest(entry.path, entry.size, algo)
                    cached = digest if whole else None
                else:
                    digest = cached or full_digest(entry.path, algo)
                record = ((entry.size, digest), (entry, cached))
            except OSError as exc:
                with lock:
                    errors.append((entry.path, f"{phase} 해시 실패: {exc}"))
            with lock:
                done += 1
                progress[index] += 1
                if report and (done == 1 or done % 32 == 0 or progress[index] == size_of_batch):
                    detail = "  ·  ".join(f"장치 {i+1} {n:,}/{totals[i]:,}" for i,n in enumerate(progress[:4]))
                    emit(phase, done, total, detail)
            return record

        def read(pair):
            index, (device, batch) = pair
            # 부분 해시는 파일마다 최대 2MB만 읽어 여는 대기 시간이 대부분이다.
            # SSD면 여러 개를 함께 연다. 전체 해시(큰 파일)와 HDD는 하나씩.
            lanes = readers.get(device, 1) if phase == "partial" else 1
            if lanes <= 1 or len(batch) < 2:
                records = []
                for entry, cached in batch:
                    if cancel and cancel.cancelled:
                        break
                    record = one(index, len(batch), entry, cached)
                    if record:
                        records.append(record)
                return records
            with ThreadPoolExecutor(max_workers=min(lanes, len(batch))) as lane_pool:
                return bounded_read(lane_pool, lambda item: one(index, len(batch), *item),
                                    batch, lanes * 2, cancel)

        merged = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            for records in pool.map(read, enumerate(jobs.items())):
                for key, item in records:
                    merged.setdefault(key, []).append(item)
        emit(phase, done, total, force=True)
        return merged

    initial = ([(entry, None) for entry in group] for group in groups.values())
    partial = run_pass(initial, "partial")
    if cancel and cancel.cancelled:
        return ClusterResult([], errors, candidates, True)
    final = run_pass(partial.values(), "hash")
    if cancel and cancel.cancelled:
        return ClusterResult([], errors, candidates, True)
    clusters = []
    for (size, digest), bucket in sorted(final.items()):
        if len(bucket) >= 2:
            entries = sorted((e for e, _ in bucket), key=lambda e: e.path)
            clusters.append(Cluster(len(clusters) + 1, size, digest, entries))
    return ClusterResult(clusters, errors, candidates, False)


def compare_folders(*folders: str, excluded_dirs=(), combined: bool = False, cache=None,
                    excluded_exts: Iterable[str] = (),
                    skip_empty: bool = True,
                    cancel: Optional[CancelToken] = None,
                    report: ProgressCb = None,
                    algo: str = DEFAULT_HASH_ALGO,
                    rules: Optional[ProtectionRules] = None) -> FindResult:
    """여러 폴더(2개 이상, 다른 드라이브/파티션 가능) 사이에 겹치는 파일을 찾는다.

    * combined=True이면 병렬 탐색 및 해시로 내부 중복까지 포함한다.
    * 기본 모드는 2개 이상의 폴더에 **걸친** 중복만 결과에 넣는다. 한 폴더 안에서만
      겹치는 파일은 제외한다.
    * 넘긴 순서가 우선순위다. 그룹마다 가장 앞 순서 폴더의 파일을 유지하고
      뒤 순서 폴더의 사본을 삭제 대상으로 표시한다.
    * 폴더가 2개 미만이거나, 같은 폴더/포함 관계인 폴더가 있으면 ValueError.
    """
    validate_compare_roots(*folders)
    roots = tuple(os.path.normpath(f) for f in folders)

    t0 = time.perf_counter()
    from functools import partial
    scanner = partial(_parallel_scan, cache=cache) if combined or cache else _scan_roots
    scan = scanner(roots, excluded_exts=tuple(excluded_exts),
                       skip_empty=skip_empty, cancel=cancel, report=report,
                       rules=rules, excluded_dirs=excluded_dirs)
    t1 = time.perf_counter()

    # 2개 이상의 폴더에 걸친 크기만 해시한다(한 폴더에만 있는 크기는 볼 필요 없음).
    groups = {
        size: es for size, es in group_by_size(scan.entries).items()
        if combined or len({e.side for e in es}) >= 2
    }
    t2 = time.perf_counter()

    if scan.cancelled:
        clustered = ClusterResult([], [], 0, True)
    else:
        finder = partial(_parallel_clusters, cache=cache) if combined or cache else find_duplicate_clusters
        clustered = finder(groups, cancel=cancel,
                                            report=report, algo=algo)
    t3 = time.perf_counter()

    if combined:
        clusters, dropped = clustered.clusters, 0
        plan = plan_keep_first(clusters, include_local=True)
    else:
        clusters, dropped = _cross_clusters(clustered.clusters)
        plan = plan_keep_first(clusters)
    return FindResult(
        scan=scan,
        clusters=clusters,
        plan=plan,
        candidates=clustered.candidates,
        group_count=len(groups),
        hash_errors=clustered.errors,
        timings={"scan": t1 - t0, "group": t2 - t1, "hash": t3 - t2,
                 "total": t3 - t0},
        cancelled=scan.cancelled or clustered.cancelled,
        roots=roots,
        primary_extra=dropped, combined=combined,
    )


# ----------------------------------------------------------------------
# 5단계: 삭제 전 재검증 (CSV 재사용 시 필수)
# ----------------------------------------------------------------------

@dataclass
class BlockedGroup:
    """유지 파일 문제로 그룹 전체를 보류한 이유."""

    cluster_id: int
    keeper_path: str
    reason: str
    targets: int


@dataclass
class KeeperStamp:
    """검증을 통과한 파일의 상태. 삭제 직전에 다시 대조한다.

    크기·수정 시간만 보면, 같은 크기와 수정 시간을 가진 다른 파일로 바뀐
    경우를 놓친다. 그래서 파일 번호(볼륨·inode)와 만든/변경 시간까지
    남긴다. 0이면 그 항목은 비교하지 않는다(예전 호출 호환).
    """

    path: str
    size: int
    mtime_ns: int
    dev: int = 0
    ino: int = 0
    ctime_ns: int = 0


def _stamp_of(path: str, st: os.stat_result) -> KeeperStamp:
    return KeeperStamp(path, st.st_size, st.st_mtime_ns,
                       st.st_dev, st.st_ino, st.st_ctime_ns)


def _stamp_change(stamp: KeeperStamp, st: os.stat_result) -> str:
    """stamp 이후 바뀐 점. 바뀌지 않았으면 빈 문자열."""
    if st.st_size != stamp.size:
        return "크기가 바뀌었습니다"
    if stamp.mtime_ns and st.st_mtime_ns != stamp.mtime_ns:
        return "수정 시간이 바뀌었습니다"
    if stamp.ino and st.st_ino and (st.st_dev, st.st_ino) != (stamp.dev, stamp.ino):
        return "다른 파일로 바뀌었습니다"
    if stamp.ctime_ns and st.st_ctime_ns != stamp.ctime_ns:
        return "다른 파일로 바뀌었습니다"
    return ""


@dataclass
class VerifyResult:
    ok: List[PlanItem] = field(default_factory=list)          # 삭제해도 되는 대상
    missing: List[PlanItem] = field(default_factory=list)     # 대상이 사라짐
    changed: List[PlanItem] = field(default_factory=list)     # 내용/크기가 바뀜
    errors: List[PlanItem] = field(default_factory=list)      # 읽기 오류
    busy: List[PlanItem] = field(default_factory=list)        # 다른 프로그램이 쓰는 중
    links: List[PlanItem] = field(default_factory=list)       # 유지 파일의 하드링크
    blocked: List[BlockedGroup] = field(default_factory=list)  # 그룹 전체 보류
    protected: List[PlanItem] = field(default_factory=list)   # 보호 폴더 안의 대상
    cloud: List[PlanItem] = field(default_factory=list)       # 클라우드에만 있는 대상
    keepers: Dict[int, KeeperStamp] = field(default_factory=dict)  # 통과한 그룹
    stamps: Dict[str, KeeperStamp] = field(default_factory=dict)   # 통과한 대상
    size_only: int = 0          # deep=False로 크기만 확인한 항목 수
    cancelled: bool = False

    @property
    def blocked_targets(self) -> int:
        return sum(b.targets for b in self.blocked)


def _same_physical_file(a: os.stat_result, b: os.stat_result) -> bool:
    """두 경로가 같은 실제 파일(하드링크)을 가리키는지."""
    return bool(a.st_ino and b.st_ino
                and a.st_dev == b.st_dev and a.st_ino == b.st_ino)


def verify_items(items: Sequence[PlanItem], *, deep: bool = True,
                 cancel: Optional[CancelToken] = None,
                 report: ProgressCb = None,
                 algo: str = DEFAULT_HASH_ALGO,
                 rules: Optional[ProtectionRules] = None) -> VerifyResult:
    """삭제 직전, 계획 **전체**를 그룹 단위로 검증한다.

    이전 버전은 삭제 대상만 검사했기 때문에 "유지 파일"이 사라지거나
    내용이 바뀌면 남은 사본을 전부 지워버릴 수 있었다. 이제는 그룹마다
    유지 파일을 먼저 확인하고, 문제가 있으면 그 그룹의 대상 전부를
    보류(blocked)한다.

    * 유지 파일은 정확히 1개여야 하고, 그룹 안의 크기/해시가 일관돼야 한다.
    * deep=True: 유지 파일과 각 대상의 SHA-256을 다시 계산해
      저장된 해시 및 서로의 내용과 대조한다(해시가 없는 예전 CSV도 안전).
    * deep=False: 존재/크기만 확인한다(빠르지만 내용 변경은 못 잡음).
    * 보호 폴더(.git, Program Files 등) 안의 대상은 지우지 않는다
      (손으로 고친 CSV에 들어 있어도 막는다).
    * 클라우드에만 있는 파일은 읽으면 통째로 내려받으므로 확인하지 않는다.
      유지 파일이 그렇다면 그룹을 보류하고, 대상이면 건너뛴다.
    * 통과한 그룹의 유지 파일 상태를 keepers에 남겨, 삭제 직전에 다시 본다.
    """
    emit = _Throttle(report).emit
    rules = _rules_or_default(rules)
    result = VerifyResult()

    groups: Dict[int, List[PlanItem]] = {}
    order: List[int] = []
    for it in items:
        if it.cluster_id not in groups:
            groups[it.cluster_id] = []
            order.append(it.cluster_id)
        groups[it.cluster_id].append(it)

    total = len(items)
    done = 0

    def tick() -> None:
        nonlocal done
        done += 1
        emit("verify", done, total)

    for cid in order:
        if cancel is not None and cancel.cancelled:
            result.cancelled = True
            break

        group = groups[cid]
        keepers = [it for it in group if it.keep]
        targets = [it for it in group if not it.keep]

        problem = ""
        if len(keepers) != 1:
            problem = f"유지 파일이 {len(keepers)}개입니다 (정확히 1개여야 함)"
        elif len({it.size for it in group}) > 1:
            problem = "그룹 안에 서로 다른 크기가 섞여 있습니다"
        else:
            digests = {it.digest for it in group if it.digest}
            if len(digests) > 1:
                problem = "그룹 안에 서로 다른 SHA-256 값이 섞여 있습니다"

        if problem:
            result.blocked.append(BlockedGroup(
                cid, keepers[0].path if keepers else "", problem, len(targets)))
            for _ in group:
                tick()
            continue

        keeper = keepers[0]
        keeper_stat: Optional[os.stat_result] = None
        keeper_hash: Optional[str] = None

        try:
            keeper_stat = os.stat(keeper.path)
        except FileNotFoundError:
            problem = "유지 파일이 없습니다"
        except OSError as exc:
            problem = f"유지 파일에 접근할 수 없습니다: {exc}"
        else:
            if keeper_stat.st_size != keeper.size:
                problem = "유지 파일 크기가 바뀌었습니다"
            elif _is_cloud_only(keeper_stat):
                problem = ("유지 파일이 클라우드에만 있어 내용을 확인할 수 "
                           "없습니다")
            elif deep:
                try:
                    keeper_hash = full_digest(keeper.path, algo, cancel)
                    after = os.stat(keeper.path)
                except OSError as exc:
                    if cancel is not None and cancel.cancelled:
                        result.cancelled = True
                        break
                    problem = f"유지 파일 해시 실패: {exc}"
                else:
                    change = _stamp_change(_stamp_of(keeper.path, keeper_stat), after)
                    if change:
                        problem = f"유지 파일이 검증 중에 바뀌었습니다({change})"
                    elif keeper.digest and keeper_hash != keeper.digest:
                        problem = "유지 파일 내용이 저장된 해시와 다릅니다"
        tick()

        if problem:
            result.blocked.append(BlockedGroup(
                cid, keeper.path, problem, len(targets)))
            for _ in targets:
                tick()
            continue
        assert keeper_stat is not None
        result.keepers[cid] = _stamp_of(keeper.path, keeper_stat)

        for it in targets:
            if cancel is not None and cancel.cancelled:
                result.cancelled = True
                break
            if rules.path_reason(it.path):
                result.protected.append(it)
                tick()
                continue
            try:
                st = os.stat(it.path)
            except FileNotFoundError:
                result.missing.append(it)
            except OSError:
                result.errors.append(it)
            else:
                if _is_system_file(st):
                    result.protected.append(it)
                elif st.st_size != it.size:
                    result.changed.append(it)
                elif keeper_stat is not None and (
                        _same_physical_file(st, keeper_stat)
                        # inode를 주지 않는 파일 시스템 대비: 경로 표기만
                        # 다른 같은 파일(대소문자, ..)이면 대상에서 뺀다.
                        or _path_key(it.path) == _path_key(keeper.path)):
                    # 유지 파일과 같은 실체(하드링크) - 지워도 용량은 그대로다.
                    result.links.append(it)
                elif _is_cloud_only(st):
                    result.cloud.append(it)
                elif deep:
                    try:
                        digest = full_digest(it.path, algo, cancel)
                        after = os.stat(it.path)
                    except OSError:
                        if cancel is not None and cancel.cancelled:
                            result.cancelled = True
                            break
                        result.errors.append(it)
                    else:
                        if _stamp_change(_stamp_of(it.path, st), after):
                            result.changed.append(it)
                        elif it.digest and digest != it.digest:
                            result.changed.append(it)
                        elif keeper_hash is not None and digest != keeper_hash:
                            result.changed.append(it)
                        else:
                            result.ok.append(it)
                            result.stamps[it.path] = _stamp_of(it.path, after)
                else:
                    result.ok.append(it)
                    result.stamps[it.path] = _stamp_of(it.path, st)
                    result.size_only += 1
            tick()

        if cancel is not None and cancel.cancelled:
            result.cancelled = True
            break

    emit("verify", done, total, force=True)
    return result


# ----------------------------------------------------------------------
# 6단계: 삭제
# ----------------------------------------------------------------------

@dataclass
class DeleteResult:
    attempted: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: int = 0
    failures: List[Tuple[str, str]] = field(default_factory=list)
    skips: List[Tuple[str, str]] = field(default_factory=list)
    removed: Set[str] = field(default_factory=set)
    cancelled: bool = False
    elapsed: float = 0.0
    method: str = "trash"       # "trash"(휴지통) 또는 "permanent"(영구 삭제)
    journal_error: str = ""     # 삭제 기록에 실패해 멈췄으면 그 이유


DELETE_METHODS = ("trash", "permanent", "quarantine")
_METHOD_LABELS = {"quarantine": "격리", "trash": "휴지통", "permanent": "영구 삭제"}


def action_word(method: str) -> str:
    """진행·결과 문구에 쓰는 동작 이름. 격리는 파일을 지우지 않으므로 '격리'."""
    return "격리" if method == "quarantine" else "삭제"

# --- 삭제 기록 --------------------------------------------------------

JOURNAL_FIELDS = [
    "time", "result", "method", "path", "size", "sha256", "cluster_id",
    "keeper_path", "reason",
]


def default_journal_dir() -> str:
    """삭제 기록 CSV를 남기는 폴더 (%LOCALAPPDATA%\\dupfinder\\delete-logs)."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "dupfinder", "delete-logs")


class DeletionJournal:
    """지우거나 건너뛴 파일을 한 줄씩 바로 기록하는 CSV.

    줄마다 flush하므로 도중에 프로그램이 꺼져도 그때까지 한 일은 남는다.
    아무것도 기록하지 않고 닫으면 빈 파일은 지운다(path가 ""이 된다).
    """

    def __init__(self, directory: Optional[str] = None) -> None:
        directory = directory or default_journal_dir()
        os.makedirs(directory, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for attempt in range(1000):
            suffix = f"-{attempt}" if attempt else ""
            path = os.path.join(directory, f"delete-{stamp}{suffix}.csv")
            try:
                self._file = open(path, "x", newline="", encoding="utf-8-sig")
                break
            except FileExistsError:
                continue
        else:
            raise OSError(f"삭제 기록 파일을 만들 수 없습니다: {directory}")
        self.path = path
        self.rows = 0
        self.write_error = ""       # 기록에 실패하면 이유. 이후 삭제를 멈춘다
        self._writer = csv.writer(self._file)
        self._writer.writerow(JOURNAL_FIELDS)
        self._file.flush()

    def record(self, item: PlanItem, result: str, method: str,
               keeper_path: str = "", reason: str = "") -> None:
        """한 줄 기록. 디스크가 꽉 차는 등으로 실패해도 예외를 내지 않고
        write_error에 남긴다(이미 지운 파일 정보를 잃지 않기 위해)."""
        try:
            self._writer.writerow([
                _iso(time.time()), result, _METHOD_LABELS.get(method, method),
                item.path, item.size, item.digest, item.cluster_id,
                keeper_path, reason,
            ])
            self._file.flush()
        except (OSError, ValueError) as exc:
            if not self.write_error:
                self.write_error = str(exc) or type(exc).__name__
            return
        self.rows += 1

    def close(self) -> None:
        if self._file.closed:
            return
        self._file.close()
        if self.rows == 0:
            try:
                os.remove(self.path)
            except OSError:
                pass
            self.path = ""

    def __enter__(self) -> "DeletionJournal":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


# --- 휴지통 / 영구 삭제 -----------------------------------------------

_DRIVE_FIXED = 3


def _volume_root(path: str) -> str:
    """파일이 실제로 들어 있는 볼륨의 루트. 폴더에 연결한 USB 등도 구분한다."""
    import ctypes
    buffer = ctypes.create_unicode_buffer(1024)
    if ctypes.windll.kernel32.GetVolumePathNameW(path, buffer, len(buffer)):
        return buffer.value
    drive = os.path.splitdrive(path)[0]
    return drive + "\\" if drive else ""


def _drive_type(volume_root: str) -> int:
    import ctypes
    return int(ctypes.windll.kernel32.GetDriveTypeW(volume_root))


def trash_unavailable_reason(path: str) -> str:
    """이 파일을 휴지통으로 보낼 수 없으면 그 이유. 보낼 수 있으면 "".

    이동식·네트워크 드라이브에는 휴지통이 없어서, 휴지통으로 보내라고 해도
    Windows가 말없이 영구 삭제한다. 그래서 고정 디스크만 허용한다.
    """
    if sys.platform != "win32":
        return "이 운영체제에서는 휴지통으로 보낼 수 없습니다"
    abs_path = os.path.abspath(path)
    drive = os.path.splitdrive(abs_path)[0]
    if not drive or drive.startswith("\\\\"):
        return "네트워크 위치에는 휴지통이 없습니다"
    try:
        # 드라이브를 뺐다 꽂아 문자가 바뀔 수 있으므로 매번 확인한다.
        kind = _drive_type(_volume_root(abs_path))
    except Exception:                                   # noqa: BLE001
        return "드라이브 종류를 확인할 수 없습니다"
    if kind != _DRIVE_FIXED:
        return "휴지통이 없는 드라이브입니다(이동식·네트워크 등)"
    return ""


_SHFILEOP = None


def _shfileop_struct():
    global _SHFILEOP
    if _SHFILEOP is None:
        import ctypes
        from ctypes import wintypes

        fields = [
            ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]
        attrs = {"_fields_": fields}
        if ctypes.sizeof(ctypes.c_void_p) == 4:
            attrs["_pack_"] = 1         # 32비트 shellapi.h는 1바이트 정렬
        _SHFILEOP = type("SHFILEOPSTRUCTW", (ctypes.Structure,), attrs)
    return _SHFILEOP


_FO_DELETE = 0x3
_FOF_SILENT = 0x4
_FOF_NOCONFIRMATION = 0x10
_FOF_ALLOWUNDO = 0x40
_FOF_NOERRORUI = 0x400
# 휴지통에 못 넣고 영구 삭제하게 되면(휴지통보다 큰 파일 등) 묻는다.
_FOF_WANTNUKEWARNING = 0x4000


def _send_to_trash(paths: Sequence[str],
                   owner_hwnd: Optional[int] = None) -> Dict[str, str]:
    """파일들을 휴지통으로 보낸다. {경로: 오류 메시지("" = 성공)}.

    owner_hwnd: 앱 창 핸들. 휴지통보다 큰 파일이라 영구 삭제를 묻는
    Windows 확인 창이 앱 창 뒤에 숨지 않게 한다.
    """
    import ctypes
    from ctypes import wintypes

    full = [os.path.abspath(p) for p in paths]
    text = "\0".join(full) + "\0\0"          # 이중 NUL로 끝나는 목록
    buffer = (ctypes.c_wchar * len(text))(*text)
    op = _shfileop_struct()()
    op.hwnd = owner_hwnd or None
    op.wFunc = _FO_DELETE
    op.pFrom = ctypes.cast(buffer, wintypes.LPCWSTR)
    op.pTo = None
    op.fFlags = (_FOF_SILENT | _FOF_NOCONFIRMATION | _FOF_ALLOWUNDO
                 | _FOF_NOERRORUI | _FOF_WANTNUKEWARNING)
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    outcome: Dict[str, str] = {}
    for original, path in zip(paths, full):
        if not os.path.lexists(path):
            outcome[original] = ""
        elif op.fAnyOperationsAborted:
            outcome[original] = "영구 삭제 확인 창에서 취소해 남겨 두었습니다"
        else:
            outcome[original] = f"휴지통으로 보내지 못했습니다 (오류 코드 {code:#x})"
    return outcome


def _remove_permanently(path: str) -> str:
    """완전 삭제. 읽기 전용이면 속성을 풀고 1회 재시도. 실패 시 오류 메시지."""
    try:
        os.remove(path)
        return ""
    except OSError as first_error:
        try:
            was_readonly = not (os.lstat(path).st_mode & stat.S_IWRITE)
        except OSError:
            return str(first_error)
        if not was_readonly:
            return str(first_error)
        try:
            os.chmod(path, stat.S_IWRITE)
            os.remove(path)
            return ""
        except OSError:
            try:
                os.chmod(path, stat.S_IREAD)    # 읽기 전용 속성 되돌리기
            except OSError:
                pass
            return str(first_error)


def _target_stamp_reason(item: PlanItem, protection=None,
                         stamp: Optional[KeeperStamp] = None) -> str:
    if protection and protection.contains(item.path):
        return "원본 드라이브 보호"
    try:
        st = os.stat(item.path)
    except FileNotFoundError:
        return "검증 이후 사라졌습니다"
    except OSError as exc:
        return f"검증 이후 접근할 수 없습니다: {exc}"
    if stamp is None:
        stamp = KeeperStamp(item.path, item.size, item.mtime_ns)
    change = _stamp_change(stamp, st)
    return f"검증 이후 {change}" if change else ""


def _keeper_stamp_reason(stamp: Optional[KeeperStamp]) -> str:
    if stamp is None:
        return "유지 파일 검증 정보가 없습니다"
    try:
        st = os.stat(stamp.path)
    except FileNotFoundError:
        return "유지 파일이 검증 이후 사라졌습니다"
    except OSError as exc:
        return f"유지 파일에 접근할 수 없습니다: {exc}"
    change = _stamp_change(stamp, st)
    return f"유지 파일이 검증 이후 {change}" if change else ""


def delete_files(items: Sequence[PlanItem], *, protection=None,
                 cancel: Optional[CancelToken] = None,
                 report: ProgressCb = None,
                 keepers: Optional[Dict[int, KeeperStamp]] = None,
                 stamps: Optional[Dict[str, KeeperStamp]] = None,
                 method: str = "trash",
                 journal: Optional[DeletionJournal] = None,
                 owner_hwnd: Optional[int] = None) -> DeleteResult:
    """그룹 단위로 파일을 지운다.

    호출측은 verify_items()의 ok 목록만 넘겨야 한다.

    * keepers(verify_items 결과)를 주면 그룹마다 지우기 **직전에** 유지
      파일을 다시 확인한다. 검증 이후 유지 파일이 사라졌거나 바뀌었으면 그
      그룹은 하나도 지우지 않는다. 검증에 오래 걸리는 큰 계획에서 마지막
      사본까지 지워지는 사고를 막는다.
    * 대상도 크기·수정 시간·파일 번호를 다시 확인해, 검증 이후 바뀌거나
      다른 파일로 바뀐 파일은 건너뛴다(stamps가 있으면 검증 때 상태와 대조).
    * 기본은 휴지통(method="trash")이다. 영구 삭제는 명시해야 한다.
    * method="trash": 휴지통으로 보낸다. 휴지통이 없는 드라이브의 파일은
      영구 삭제하지 않고 건너뛴다. method="permanent": 완전 삭제.
    * journal을 주면 지우거나 건너뛴 파일을 한 줄씩 기록한다. 기록에
      실패하면 다음 파일을 처리하지 않고 멈춘다(journal_error).
    """
    if method not in DELETE_METHODS:
        raise ValueError(f"알 수 없는 삭제 방식: {method}")
    emit = _Throttle(report).emit
    result = DeleteResult(method=method)
    total = len(items)
    start = time.perf_counter()
    done = 0

    groups: Dict[int, List[PlanItem]] = {}
    for item in items:
        groups.setdefault(item.cluster_id, []).append(item)

    def progress() -> None:
        emit("delete", done, total,
             f"성공 {result.deleted:,} · 보류 {result.skipped:,} · "
             f"실패 {result.failed:,}", force=(done == total))

    def skip(item: PlanItem, reason: str, keeper_path: str) -> None:
        result.skipped += 1
        if len(result.skips) < MAX_RECORDED_FAILURES:
            result.skips.append((item.path, reason))
        if journal is not None:
            journal.record(item, "건너뜀", method, keeper_path, reason)

    def finish(item: PlanItem, error: str, keeper_path: str) -> None:
        result.attempted += 1
        if error:
            result.failed += 1
            if len(result.failures) < MAX_RECORDED_FAILURES:
                result.failures.append((item.path, error))
            if journal is not None:
                journal.record(item, "실패", method, keeper_path, error)
        else:
            result.deleted += 1
            result.removed.add(item.path)
            if journal is not None:
                journal.record(item, _METHOD_LABELS[method], method,
                               keeper_path)

    for cid, group in groups.items():
        if cancel is not None and cancel.cancelled:
            result.cancelled = True
            break
        if journal is not None and journal.write_error:
            result.journal_error = journal.write_error
            break
        stamp = keepers.get(cid) if keepers is not None else None
        keeper_path = stamp.path if stamp is not None else ""
        # With a journal, commit each outcome before submitting the next path.
        width = 1 if journal is not None or method == "permanent" else 16
        for offset in range(0, len(group), width):
            if cancel is not None and cancel.cancelled:
                result.cancelled = True
                break
            if journal is not None and journal.write_error:
                result.journal_error = journal.write_error
                break
            group_reason = _keeper_stamp_reason(stamp) if keepers is not None else ""
            ready = []
            for item in group[offset:offset+width]:
                if features.VAULT in os.path.normcase(os.path.realpath(item.path)).split(os.sep):
                    skip(item, "격리 폴더 보호", keeper_path)
                    done += 1
                    progress()
                    continue
                reason = group_reason or _target_stamp_reason(
                    item, protection, stamps.get(item.path) if stamps else None)
                if not reason and method == "trash":
                    reason = trash_unavailable_reason(item.path)
                if reason:
                    skip(item, reason, keeper_path)
                    done += 1
                    progress()
                else:
                    ready.append(item)
            if not ready:
                continue
            if cancel is not None and cancel.cancelled:
                result.cancelled = True
                break
            if method == "trash":
                outcome = _send_to_trash([it.path for it in ready], owner_hwnd)
            for item in ready:
                if method == "quarantine":
                    error = features.quarantine(item, journal, keeper_path, protection)
                elif method == "trash":
                    error = outcome.get(item.path, "휴지통 결과 누락")
                else:
                    error = _remove_permanently(item.path)
                finish(item, error, keeper_path)
                done += 1
                progress()
        if result.cancelled or result.journal_error:
            break

    if journal is not None and journal.write_error and not result.journal_error:
        result.journal_error = journal.write_error
    result.elapsed = time.perf_counter() - start
    return result


# --- 검증부터 삭제까지 쓰기 막기 ---------------------------------------

# 이미 쓰기용으로 열린 파일은 붙잡을 수 없다(공유 위반·잠금 위반).
_BUSY_ERRORS = (32, 33)
BUSY_REASON = "다른 프로그램이 파일을 쓰는 중입니다"


class WriteHold:
    """그룹의 파일을 검증 시작부터 삭제가 끝날 때까지 쓰기 금지로 연다.

    검증과 삭제 사이에 내용을 덮어쓰고 수정 시간까지 되돌리면 크기·시간·
    파일 번호 비교로는 알 수 없다. 그래서 검증 **전에** 각 파일을 읽기 전용
    핸들로 열면서 다른 프로그램의 쓰기를 막는다(FILE_SHARE_WRITE 없음).
    읽기(해시)와 우리 쪽 휴지통 이동·격리·삭제는 되도록 FILE_SHARE_READ |
    FILE_SHARE_DELETE는 허용한다. 이름을 바꿔 다른 파일로 바꿔치기하는 경우는
    기존의 파일 번호 비교(KeeperStamp)가 잡는다.

    이미 다른 프로그램이 쓰기용으로 열어 둔 파일은 열리지 않으므로 busy로
    표시한다. 그 밖의 오류(없음, 권한 등)는 검증 단계가 그대로 판단한다.
    Windows가 아니면 아무것도 하지 않는다.
    """

    def __init__(self, paths: Iterable[str]):
        self._paths = list(dict.fromkeys(paths))
        self._handles: List[int] = []
        self.busy: Set[str] = set()

    def __enter__(self) -> "WriteHold":
        if sys.platform != "win32":
            return self
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel32.CreateFileW
        create.restype = wintypes.HANDLE
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                           wintypes.HANDLE]
        self._close = kernel32.CloseHandle
        self._close.argtypes = [wintypes.HANDLE]
        invalid = wintypes.HANDLE(-1).value
        generic_read, share_read, share_delete = 0x80000000, 0x1, 0x4
        open_existing = 3
        # 클라우드 파일을 여는 것만으로 내려받지 않게 한다.
        flags = 0x80 | 0x00100000      # NORMAL | OPEN_NO_RECALL
        try:
            for path in self._paths:
                handle = create(_long_path(path), generic_read,
                                share_read | share_delete, None,
                                open_existing, flags, None)
                if handle == invalid or handle is None:
                    if ctypes.get_last_error() in _BUSY_ERRORS:
                        self.busy.add(path)
                    continue
                self._handles.append(handle)
        except BaseException:
            self.release()
            raise
        return self

    def release(self) -> None:
        while self._handles:
            self._close(self._handles.pop())

    def __exit__(self, *exc) -> None:
        self.release()


def _long_path(path: str) -> str:
    """CreateFileW에 넘길 경로. 긴 경로에는 확장 경로 접두어를 붙인다."""
    full = os.path.abspath(path)
    if len(full) < 248 or full.startswith("\\\\?\\"):
        return full
    if full.startswith("\\\\"):
        return "\\\\?\\UNC\\" + full[2:]
    return "\\\\?\\" + full


@dataclass
class DeleteRun:
    """검증 + 삭제를 한 작업으로 묶은 결과."""

    verify: VerifyResult
    delete: DeleteResult = field(default_factory=DeleteResult)
    journal_path: str = ""     # 삭제 기록 CSV (호출측이 채움)


def _merge_verify(total: VerifyResult, part: VerifyResult) -> None:
    for name in ("ok", "missing", "changed", "errors", "busy", "links", "blocked",
                 "protected", "cloud"):
        getattr(total, name).extend(getattr(part, name))
    total.keepers.update(part.keepers)
    total.stamps.update(part.stamps)
    total.size_only += part.size_only
    total.cancelled = total.cancelled or part.cancelled


def _merge_delete(total: DeleteResult, part: DeleteResult) -> None:
    for name in ("attempted", "deleted", "skipped", "failed"):
        setattr(total, name, getattr(total, name) + getattr(part, name))
    room = MAX_RECORDED_FAILURES
    total.failures.extend(part.failures[:max(0, room - len(total.failures))])
    total.skips.extend(part.skips[:max(0, room - len(total.skips))])
    total.removed |= part.removed
    total.cancelled = total.cancelled or part.cancelled
    total.journal_error = total.journal_error or part.journal_error
    total.elapsed += part.elapsed


def _verify_held_group(group: List[PlanItem], hold: WriteHold, *,
                       method: str, journal: Optional[DeletionJournal],
                       **verify_kw) -> VerifyResult:
    """붙잡지 못한 파일을 걸러 내고 나머지를 검증한다.

    유지 파일을 다른 프로그램이 쓰고 있으면 그룹 전체를 보류한다. 대상이
    그렇다면 그 대상만 busy로 빼고 기록에 남긴다.
    """
    keeper = next((it for it in group if it.keep), None)
    targets = [it for it in group if not it.keep]
    if keeper is not None and keeper.path in hold.busy:
        result = VerifyResult()
        result.blocked.append(BlockedGroup(
            keeper.cluster_id, keeper.path, f"유지 파일: {BUSY_REASON}", len(targets)))
        return result
    busy = [it for it in targets if it.path in hold.busy]
    if busy and journal is not None:
        for it in busy:
            journal.record(it, "건너뜀", method, keeper.path if keeper else "", BUSY_REASON)
    rest = [it for it in group if it not in busy]
    result = verify_items(rest, **verify_kw) if len(rest) > 1 or not busy else VerifyResult()
    result.busy.extend(busy)
    return result


def verify_and_delete(plan: Sequence[PlanItem], *, protection=None, deep: bool = True,
                      cancel: Optional[CancelToken] = None,
                      report: ProgressCb = None,
                      algo: str = DEFAULT_HASH_ALGO,
                      method: str = "trash",
                      journal: Optional[DeletionJournal] = None,
                      rules: Optional[ProtectionRules] = None,
                      owner_hwnd: Optional[int] = None) -> DeleteRun:
    """그룹마다 검증한 뒤 **바로** 그 그룹을 지운다.

    전체를 먼저 검증하고 나중에 지우면, 앞 그룹은 검증과 삭제 사이에 다른
    그룹을 모두 검증하는 시간만큼 틈이 생긴다. 그룹 단위로 묶어 이 틈을
    그룹 하나를 검증하는 시간으로 줄인다. 삭제 직전에는 검증 때 남긴 유지
    파일·대상의 상태(크기·수정 시간·파일 번호)를 다시 대조한다.

    확인 대화상자는 호출측이 이 함수보다 앞에 둔다. 기본은 휴지통이다.
    """
    if method not in DELETE_METHODS:
        raise ValueError(f"알 수 없는 삭제 방식: {method}")
    emit = _Throttle(report).emit
    groups: Dict[int, List[PlanItem]] = {}
    for it in plan:
        groups.setdefault(it.cluster_id, []).append(it)

    verify = VerifyResult()
    delete = DeleteResult(method=method)
    total = len(plan)
    checked = 0

    def message() -> str:
        return (f"{action_word(method)} {delete.deleted:,} · 보류 {delete.skipped:,} · "
                f"실패 {delete.failed:,}")

    for group in groups.values():
        if cancel is not None and cancel.cancelled:
            delete.cancelled = True
            break
        if journal is not None and journal.write_error:
            delete.journal_error = journal.write_error
            break
        base = checked
        # 검증을 시작하기 전에 그룹 전체를 쓰기 금지로 잡고, 이 그룹의 삭제가
        # 끝난 뒤에 놓는다. 그래야 검증한 내용이 삭제 순간까지 그대로다.
        with WriteHold(it.path for it in group) as hold:
            part = _verify_held_group(group, hold, deep=deep, cancel=cancel,
                                      algo=algo, rules=rules, method=method,
                                      journal=journal,
                                      report=(lambda p: emit(
                                          "verify_delete", base + p.done, total,
                                          message())) if report else None)
            _merge_verify(verify, part)
            checked += len(group)
            if part.cancelled:
                break
            if part.ok:
                _merge_delete(delete, delete_files(
                    part.ok, protection=protection, cancel=cancel,
                    keepers=part.keepers, stamps=part.stamps, method=method,
                    journal=journal, owner_hwnd=owner_hwnd))
        emit("verify_delete", checked, total, message())
        if delete.cancelled or delete.journal_error:
            break

    emit("verify_delete", checked, total, message(), force=True)
    if journal is not None and journal.write_error and not delete.journal_error:
        delete.journal_error = journal.write_error
    return DeleteRun(verify, delete)


# ----------------------------------------------------------------------
# 빈 폴더
# ----------------------------------------------------------------------

def find_empty_dirs(root_dir: str, *, excluded_dirs=(), cancel: Optional[CancelToken] = None,
                    report: ProgressCb = None,
                    rules: Optional[ProtectionRules] = None) -> List[str]:
    """삭제 가능한 빈 폴더 목록 (깊은 폴더 -> 얕은 폴더 순).

    파일이 없고, 하위 폴더도 전부 비어 있는 폴더를 빈 폴더로 본다.
    심볼릭 링크/정션은 따라가지도, 지우지도 않는다. 보호 폴더(.git 등)도
    들여다보지 않고 "남아 있는 하위 폴더"로 셈해서, 그 부모도 지우지 않는다
    (예: .git/refs 아래 빈 폴더를 지우면 git이 저장소를 못 알아본다).
    """
    emit = _Throttle(report).emit
    root_key = os.path.normcase(os.path.normpath(root_dir))
    removable: List[str] = []
    removable_keys = set()
    count = 0

    # 링크를 따라가지 않는 위→아래 순회 결과를 뒤집어 아래→위로 처리한다
    # (os.walk(topdown=False)는 정션을 따라가므로 쓰지 않는다).
    tree = []
    for walked in _walk_no_links(root_dir, lambda _e: None,
                                 rules=_rules_or_default(rules), excluded_dirs=excluded_dirs):
        if cancel is not None and cancel.cancelled:
            break
        tree.append(walked)

    for dirpath, dirnames, filenames in reversed(tree):
        if cancel is not None and cancel.cancelled:
            break
        count += 1
        emit("emptydir", count, None)

        key = os.path.normcase(os.path.normpath(dirpath))
        if key == root_key:
            continue                      # 사용자가 고른 최상위 폴더는 보존
        # 링크 폴더는 dirnames에 남아 있고 removable_keys에 들어가지 않으므로
        # "남아 있는 하위 폴더"로 취급된다 = 링크와 그 부모는 지우지 않는다.
        has_surviving_subdir = any(
            os.path.normcase(os.path.normpath(os.path.join(dirpath, d)))
            not in removable_keys
            for d in dirnames
        )
        if not filenames and not has_surviving_subdir:
            removable.append(dirpath)
            removable_keys.add(key)

    emit("emptydir", count, None, force=True)
    return removable


@dataclass
class DirDeleteResult:
    attempted: int = 0
    deleted: int = 0
    failed: int = 0
    failures: List[Tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False
    elapsed: float = 0.0


def delete_empty_dirs(dirs: Sequence[str], *,
                      cancel: Optional[CancelToken] = None,
                      report: ProgressCb = None) -> DirDeleteResult:
    """깊은 폴더부터 os.rmdir. 도중에 파일이 생기면 실패로만 기록된다."""
    emit = _Throttle(report).emit
    result = DirDeleteResult()
    total = len(dirs)
    start = time.perf_counter()
    for i, d in enumerate(dirs, 1):
        if cancel is not None and cancel.cancelled:
            result.cancelled = True
            break
        result.attempted += 1
        try:
            os.rmdir(d)
            result.deleted += 1
        except OSError as exc:
            result.failed += 1
            if len(result.failures) < MAX_RECORDED_FAILURES:
                result.failures.append((d, str(exc)))
        emit("rmdir", i, total,
             f"성공 {result.deleted:,} · 실패 {result.failed:,}",
             force=(i == total))
    result.elapsed = time.perf_counter() - start
    return result


# ----------------------------------------------------------------------
# CSV 내보내기 / 불러오기
# ----------------------------------------------------------------------

def _path_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def export_plan_csv(path: str, items: Sequence[PlanItem]) -> int:
    """3차 리스트를 CSV로 저장한다. 기록한 행 수를 반환.

    임시 파일에 먼저 쓴 뒤 os.replace로 교체한다. 저장 도중 실패하거나
    중단돼도 기존 목적지 파일은 그대로 남는다. 또한 검사 대상 파일과
    같은 경로에는 저장하지 않는다(대상 파일을 CSV로 덮어쓰는 사고 방지).
    """
    destination = os.path.abspath(path)
    destination_key = _path_key(destination)
    for it in items:
        if _path_key(it.path) == destination_key:
            raise ValueError(
                "검사 대상 파일과 같은 경로에는 CSV를 저장할 수 없습니다:\n"
                f"{it.path}")

    directory = os.path.dirname(destination) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".dup-", suffix=".tmp",
                                     dir=directory)
    os.close(fd)
    try:
        with open(temp_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(CSV_FIELDS)
            for it in items:
                writer.writerow([
                    it.cluster_id, it.size, it.path, it.size, it.kind,
                    _iso(it.ctime), _iso(it.mtime), it.digest,
                    "keep" if it.keep else "delete", it.mtime_ns or "",
                ])
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, destination)
        temp_path = ""
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    return len(items)


@dataclass
class CsvImportResult:
    items: List[PlanItem]
    skipped_rows: int = 0
    duplicate_rows: int = 0
    missing_sha256: int = 0


def import_plan_csv(path: str) -> CsvImportResult:
    """이 프로그램이 내보낸 CSV(예전 8열 버전 포함)를 읽는다.

    * 'path' 열이 없으면 CsvFormatError.
    * 크기/시각/해시가 이상한 값이면 기본값으로 보정하고 계속 진행한다.
    * plan 값이 'delete'가 아니면 전부 keep (안전한 기본값).
    * 같은 경로가 두 번 나오면 첫 항목만 사용.

    예전 CSV에는 sha256이 없으므로, 삭제 전 검증(verify_items)이
    유지 파일과 대상의 실제 내용을 직접 대조한다.
    """
    items: List[PlanItem] = []
    skipped = duplicates = missing_sha = 0
    seen = set()

    with open(path, "r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        if "path" not in fields:
            raise CsvFormatError(
                "CSV에 'path' 열이 없습니다. 이 프로그램이 내보낸 파일인지 "
                "확인하세요."
            )
        for row in reader:
            raw_path = (row.get("path") or "").strip()
            if not raw_path or not os.path.isabs(raw_path):
                # 상대 경로는 실행 위치에 따라 다른 파일을 가리킬 수 있다.
                skipped += 1
                continue
            try:
                size = int(str(row.get("size") or "0").strip() or 0)
            except ValueError:
                skipped += 1
                continue
            key = os.path.normcase(os.path.normpath(raw_path))
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)

            digest = (row.get("sha256") or "").strip().lower()
            if not digest:
                missing_sha += 1
            plan_value = (row.get("plan") or "keep").strip().lower()
            items.append(PlanItem(
                path=raw_path,
                size=size,
                ctime=_parse_ts(row.get("ctime")),
                mtime=_parse_ts(row.get("mtime")),
                cluster_id=_parse_int(row.get("cluster_id")),
                digest=digest,
                keep=(plan_value != "delete"),
                mtime_ns=_parse_int(row.get("mtime_ns"), 0),
            ))

    return CsvImportResult(items, skipped, duplicates, missing_sha)


# ----------------------------------------------------------------------
# 요약 문자열 (GUI/CLI 공용)
# ----------------------------------------------------------------------

def summarize_find(result: FindResult) -> str:
    t = result.timings
    return (
        f"3차 리스트(확정 중복) {len(result.plan):,}개 파일 / "
        f"{len(result.clusters):,}개 그룹 | "
        f"스캔 {t['scan']:.2f}초 + 그룹핑 {t['group']:.2f}초 + "
        f"해시 {t['hash']:.2f}초 = 총 {t['total']:.2f}초"
    )
