"""중복 파일 정리 - 실제 디스크 벤치마크.

지정한 폴더의 파일을 **읽기만** 합니다. 지우거나 고치지 않습니다.
검사 기록(SQLite)은 임시 폴더에 따로 만들고 끝나면 지우므로, 앱이 쓰는
%LOCALAPPDATA%\\dupfinder 기록도 건드리지 않습니다.

사용 예:
    python benchmark.py D:\\사진 E:\\백업
    python benchmark.py D:\\ E:\\ --sample-mb 512
    python benchmark.py C:\\Users\\me\\Pictures --skip-pipeline

결과는 bench-results 폴더에 JSON과 Markdown으로 남습니다. Markdown 파일을
그대로 공유하면 됩니다. 폴더 경로는 기본으로 드라이브 문자만 남깁니다
(--show-paths로 전체 경로 표시).

측정 순서(각 폴더 = 루트):
  1. 환경: Python, CPU, 디스크 번호, SSD/HDD, 파일 시스템
  2. CPU만으로 낸 SHA-256 속도 (디스크 영향 없음)
  3. 파일 찾기 속도 (루트마다)
  4. 루트마다: 처음 읽기 / 다시 읽기(Windows 캐시) / 읽으면서 해시
  5. 루트마다: 부분 해시(앞뒤 1MB) 초당 파일 수 - 하드디스크 탐색 비용
  6. 루트마다: 작은 파일(2MB 이하)을 1개씩 열 때 vs 여러 개를 동시에 열 때
  7. 루트가 2개 이상이면: 차례로 읽기 vs 동시에 읽기
  8. SQLite 저장: 한 건씩 vs 묶어서
  9. 실제 검사 전체: 처음(기록 없음) vs 두 번째(기록 재사용)
  그리고 최대 메모리 사용량

같은 파일을 두 번 읽으면 Windows가 메모리에 담아 두어 훨씬 빨라집니다.
그래서 측정마다 서로 다른 파일 묶음을 씁니다. 그래도 최근에 열어 본
파일은 이미 캐시에 있을 수 있으니, 가장 정확한 값은 PC를 다시 켠 직후에
나옵니다.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import dup_core as core  # noqa: E402
import scan_state as state  # noqa: E402

MiB = 1024 * 1024
CHUNK = core.CHUNK_SIZE
MIN_SAMPLE_FILE = MiB          # 읽기 속도는 1MiB 이상 파일로 잰다
SMALL_FILE = 2 * CHUNK         # 이 크기 이하는 부분 해시가 곧 전체 해시
MIN_SMALL_PER_LEVEL = 20       # 동시 열기 측정에 단계마다 필요한 최소 파일 수


# ----------------------------------------------------------------------
# 보조
# ----------------------------------------------------------------------

def say(text: str = "") -> None:
    print(text, flush=True)


def mbps(nbytes: int, seconds: float) -> float:
    return nbytes / MiB / seconds if seconds > 0 else 0.0


def peak_memory() -> int:
    """이 프로세스의 최대 메모리(작업 집합) 바이트. 모르면 0."""
    if os.name != "nt":
        try:
            import resource
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        except (ImportError, OSError):
            return 0

    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    try:
        psapi = ctypes.WinDLL("psapi")
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p,
                                               ctypes.POINTER(Counters),
                                               ctypes.c_ulong]
        if psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(),
                                      ctypes.byref(counters), counters.cb):
            return int(counters.PeakWorkingSetSize)
    except OSError:
        pass
    return 0


def read_file(path: str, buf: bytearray) -> int:
    """파일 전체를 해시 없이 읽고 읽은 바이트 수를 돌려준다."""
    view = memoryview(buf)
    total = 0
    with open(path, "rb", buffering=0) as f:
        while True:
            n = f.readinto(view)
            if not n:
                return total
            total += n


def read_set(paths, hashing: bool = False) -> tuple:
    """파일 묶음을 읽고 (바이트, 초, 실패 수)를 돌려준다."""
    buf = bytearray(CHUNK)
    nbytes = failed = 0
    start = time.perf_counter()
    for path in paths:
        try:
            if hashing:
                core.full_digest(path)
                nbytes += os.path.getsize(path)
            else:
                nbytes += read_file(path, buf)
        except OSError:
            failed += 1
    return nbytes, time.perf_counter() - start, failed


# ----------------------------------------------------------------------
# 1. 환경
# ----------------------------------------------------------------------

def physical_disks() -> dict:
    """디스크 번호 -> {종류, 연결, 이름}. PowerShell이 없으면 빈 dict."""
    if os.name != "nt":
        return {}
    command = ("Get-PhysicalDisk | Select-Object DeviceId,MediaType,BusType,"
               "FriendlyName,Size | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", command],
                             capture_output=True, text=True, timeout=30,
                             encoding="utf-8", errors="replace").stdout
        rows = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    if isinstance(rows, dict):
        rows = [rows]
    result = {}
    for row in rows:
        try:
            result[int(row.get("DeviceId"))] = {
                "media": str(row.get("MediaType") or "?"),
                "bus": str(row.get("BusType") or "?"),
                "name": str(row.get("FriendlyName") or "?"),
                "size": int(row.get("Size") or 0),
            }
        except (TypeError, ValueError):
            continue
    return result


def volume_info(path: str) -> dict:
    info = {"filesystem": "?", "drive_type": "?"}
    try:
        usage = shutil.disk_usage(path)
        info["total"], info["free"] = usage.total, usage.free
    except OSError:
        pass
    if os.name != "nt":
        return info
    try:
        root = core._volume_root(path)
    except Exception:  # noqa: BLE001 - 정보용이라 실패해도 계속
        root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    names = {0: "알 수 없음", 1: "없음", 2: "이동식", 3: "고정", 4: "네트워크",
             5: "CD", 6: "RAM"}
    try:
        kernel = ctypes.windll.kernel32
        info["drive_type"] = names.get(kernel.GetDriveTypeW(ctypes.c_wchar_p(root)), "?")
        fs = ctypes.create_unicode_buffer(64)
        if kernel.GetVolumeInformationW(ctypes.c_wchar_p(root), None, 0, None,
                                        None, None, fs, len(fs)):
            info["filesystem"] = fs.value
    except OSError:
        pass
    return info


def label_of(index: int, root: str, show_paths: bool) -> str:
    if show_paths:
        return f"{index + 1}순위 {root}"
    drive = os.path.splitdrive(os.path.abspath(root))[0] or "?"
    return f"{index + 1}순위 ({drive})"


def environment(roots, show_paths: bool) -> dict:
    disks = physical_disks()
    env = {
        "python": sys.version.split()[0],
        "os": platform.platform(),
        "cpu": platform.processor() or "?",
        "cpu_count": os.cpu_count(),
        "roots": [],
    }
    for index, root in enumerate(roots):
        key = state._safe_disk_key(index, root)
        disk = disks.get(key[1]) if key[0] == "disk" else None
        entry = {"label": label_of(index, root, show_paths),
                 "disk_key": [str(key[0]), key[1]], **volume_info(root)}
        if disk:
            entry.update({"media": disk["media"], "bus": disk["bus"],
                          "disk_name": disk["name"]})
        env["roots"].append(entry)
    return env


# ----------------------------------------------------------------------
# 2~6. 측정
# ----------------------------------------------------------------------

def cpu_hash_speed(total_mb: int = 512) -> float:
    block = os.urandom(8 * MiB)
    h = hashlib.sha256()
    start = time.perf_counter()
    for _ in range(total_mb // 8):
        h.update(block)
    return mbps(total_mb * MiB, time.perf_counter() - start)


def scan(root: str) -> dict:
    start = time.perf_counter()
    result = core.scan_files(root)
    seconds = time.perf_counter() - start
    entries = result.entries
    return {
        "entries": entries,
        "files": len(entries),
        "bytes": sum(e.size for e in entries),
        "errors": len(result.errors),
        "seconds": seconds,
        "files_per_s": len(entries) / seconds if seconds else 0.0,
    }


def split_samples(entries, sample_bytes: int, partial_files: int, seed: int):
    """서로 겹치지 않는 파일 묶음들을 고른다.

    돌려주는 값: (큰 파일 묶음 4개[읽기, 해시, 차례, 동시], 부분 해시용 경로,
    동시 열기용 작은 파일 경로). 세 가지는 서로 겹치지 않는다.
    """
    rng = random.Random(seed)
    big = [e for e in entries if e.size >= MIN_SAMPLE_FILE]
    rng.shuffle(big)
    sets = [[], [], [], []]
    sizes = [0, 0, 0, 0]
    used = set()
    for e in big:
        open_sets = [i for i in range(4) if sizes[i] < sample_bytes]
        if not open_sets:
            break
        i = min(open_sets, key=lambda k: sizes[k])
        sets[i].append(e.path)
        sizes[i] += e.size
        used.add(e.path)
    small = [e for e in entries if e.path not in used and e.size > 0]
    rng.shuffle(small)
    partial = [e.path for e in small[:partial_files]]
    pool = [e.path for e in small[partial_files:] if e.size <= SMALL_FILE]
    return sets, partial, pool


def per_root_reads(sets) -> dict:
    raw_set, hash_set = sets[0], sets[1]
    cold = read_set(raw_set)
    warm = read_set(raw_set)           # 같은 파일을 바로 다시 읽음
    hashed = read_set(hash_set, True)
    return {
        "cold_mb_s": mbps(cold[0], cold[1]), "cold_mb": cold[0] / MiB,
        "warm_mb_s": mbps(warm[0], warm[1]),
        "hash_mb_s": mbps(hashed[0], hashed[1]), "hash_mb": hashed[0] / MiB,
        "failed": cold[2] + hashed[2],
    }


def partial_rate(paths) -> dict:
    start = time.perf_counter()
    done = failed = 0
    for path in paths:
        try:
            core.partial_digest(path)
            done += 1
        except OSError:
            failed += 1
    seconds = time.perf_counter() - start
    return {"files": done, "failed": failed, "seconds": seconds,
            "files_per_s": done / seconds if seconds else 0.0}


def _digest_ok(path: str) -> bool:
    try:
        core.partial_digest(path)
        return True
    except OSError:
        return False


def small_concurrency(pool, levels, per_level: int):
    """작은 파일을 스레드 수만 바꿔 가며 해시한다. 단계마다 다른 파일을 쓴다.

    2MB 이하 파일은 부분 해시가 파일 전체를 읽으므로 앱이 실제로 하는
    일과 같다. 파일이 모자라면 단계당 개수를 줄이고, 그래도 부족하면 None.
    """
    levels = sorted({t for t in levels if t >= 1})
    if not levels:
        return None
    per_level = min(per_level, len(pool) // len(levels))
    if per_level < MIN_SMALL_PER_LEVEL:
        return None
    rows = []
    for index, threads in enumerate(levels):
        paths = pool[index * per_level:(index + 1) * per_level]
        start = time.perf_counter()
        if threads == 1:
            done = sum(map(_digest_ok, paths))
        else:
            with ThreadPoolExecutor(max_workers=threads) as executor:
                done = sum(executor.map(_digest_ok, paths))
        seconds = time.perf_counter() - start
        rows.append({"threads": threads, "files": done,
                     "failed": len(paths) - done, "seconds": seconds,
                     "files_per_s": done / seconds if seconds else 0.0})
    base = rows[0]["files_per_s"]
    for row in rows:
        row["speedup"] = row["files_per_s"] / base if base else 0.0
    best = max(rows, key=lambda r: r["files_per_s"])
    return {"files_per_level": per_level, "levels": rows,
            "best_threads": best["threads"], "best_speedup": best["speedup"]}


def parse_levels(text: str):
    try:
        levels = sorted({int(part) for part in text.split(",") if part.strip()})
    except ValueError:
        raise argparse.ArgumentTypeError(f"숫자를 쉼표로 이어 주세요: {text}")
    if not levels or levels[0] < 1 or levels[-1] > 64:
        raise argparse.ArgumentTypeError("스레드 수는 1~64 사이로 주세요")
    return levels


def parallel_vs_sequential(per_root_sets) -> dict:
    seq_sets = [s[2] for s in per_root_sets]
    par_sets = [s[3] for s in per_root_sets]

    start = time.perf_counter()
    seq_bytes = sum(read_set(paths)[0] for paths in seq_sets)
    seq_seconds = time.perf_counter() - start

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(par_sets)) as pool:
        par_bytes = sum(r[0] for r in pool.map(read_set, par_sets))
    par_seconds = time.perf_counter() - start

    seq = mbps(seq_bytes, seq_seconds)
    par = mbps(par_bytes, par_seconds)
    return {"sequential_mb_s": seq, "parallel_mb_s": par,
            "speedup": par / seq if seq else 0.0,
            "sequential_mb": seq_bytes / MiB, "parallel_mb": par_bytes / MiB}


# ----------------------------------------------------------------------
# 7. SQLite
# ----------------------------------------------------------------------

def sqlite_speed(directory: Path, rows: int = 20000) -> dict:
    result = {}
    for mode in ("one_by_one", "batched"):
        db = sqlite3.connect(str(directory / f"bench-{mode}.db"),
                             isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("CREATE TABLE t (path TEXT, stage TEXT, stamp TEXT, "
                       "digest TEXT, seen INTEGER, PRIMARY KEY(path, stage))")
            data = [(f"C:\\bench\\{i:08d}.bin", "sha256:full", "k", "0" * 64, 0)
                    for i in range(rows)]
            start = time.perf_counter()
            if mode == "batched":
                db.execute("BEGIN")
                db.executemany("INSERT INTO t VALUES(?,?,?,?,?)", data)
                db.execute("COMMIT")
            else:
                for row in data:
                    db.execute("INSERT INTO t VALUES(?,?,?,?,?)", row)
            seconds = time.perf_counter() - start
        finally:
            db.close()
        result[mode] = {"rows": rows, "seconds": seconds,
                        "rows_per_s": rows / seconds if seconds else 0.0}
    return result


# ----------------------------------------------------------------------
# 8. 실제 검사 전체
# ----------------------------------------------------------------------

def candidate_bytes(entries) -> int:
    """같은 크기 파일이 2개 이상인 파일들의 합(해시해야 할 최대 양)."""
    groups = core.group_by_size(entries)
    return sum(size * len(es) for size, es in groups.items() if len(es) >= 2)


def pipeline(roots, directory: Path) -> dict:
    runs = {}
    for name in ("first", "with_history"):
        cache = state.Cache(roots, directory)
        start = time.perf_counter()
        try:
            if len(roots) > 1:
                result = core.compare_folders(*roots, combined=True, cache=cache)
            else:
                result = core.find_duplicates(roots[0], cache=cache)
        finally:
            cache.close()
        runs[name] = {
            "seconds": time.perf_counter() - start,
            "timings": {k: round(v, 3) for k, v in result.timings.items()},
            "groups": len(result.clusters),
            "plan": len(result.plan),
            "history_hits": cache.hits,
            "history_writes": cache.writes,
            "history_error": cache.error,
        }
    return runs


# ----------------------------------------------------------------------
# 보고서
# ----------------------------------------------------------------------

def render_markdown(report: dict) -> str:
    env = report["environment"]
    lines = [
        "# 중복 파일 정리 벤치마크",
        "",
        f"- 날짜: {report['started']}",
        f"- Python {env['python']} · {env['os']} · CPU {env['cpu_count']}개",
        f"- 샘플: 루트마다 측정당 약 {report['options']['sample_mb']} MiB",
        "",
        "## 디스크",
        "",
        "| 루트 | 디스크 | 종류 | 연결 | 파일 시스템 | 드라이브 |",
        "|---|---|---|---|---|---|",
    ]
    for r in env["roots"]:
        disk = f"{r['disk_key'][0]} {r['disk_key'][1]}"
        lines.append(f"| {r['label']} | {disk} | {r.get('media', '?')} | "
                     f"{r.get('bus', '?')} | {r['filesystem']} | {r['drive_type']} |")

    lines += ["", f"CPU만으로 낸 SHA-256 속도: **{report['cpu_sha256_mb_s']:.0f} MiB/s**",
              "", "## 루트별", "",
              "| 루트 | 파일 수 | 용량 | 찾기 (개/초) | 처음 읽기 | 다시 읽기 "
              "| 읽기+해시 | 부분 해시 (개/초) |",
              "|---|---|---|---|---|---|---|---|"]
    for r in report["roots"]:
        reads = r.get("reads") or {}
        part = r.get("partial") or {}
        partial = (f"{part['files_per_s']:,.0f}" if part.get("files") else "-")
        lines.append(
            f"| {r['label']} | {r['scan']['files']:,} | "
            f"{core.human_size(r['scan']['bytes'])} | "
            f"{r['scan']['files_per_s']:,.0f} | "
            f"{reads.get('cold_mb_s', 0):.0f} MiB/s | "
            f"{reads.get('warm_mb_s', 0):.0f} MiB/s | "
            f"{reads.get('hash_mb_s', 0):.0f} MiB/s | {partial} |")

    conc = [(r["label"], r["concurrency"]) for r in report["roots"]
            if r.get("concurrency")]
    if conc:
        levels = [row["threads"] for row in conc[0][1]["levels"]]
        lines += ["", "## 작은 파일 동시 열기 (2MB 이하, 초당 파일 수)", "",
                  "| 루트 | " + " | ".join(f"{t}개 동시" for t in levels) + " |",
                  "|---|" + "---|" * len(levels)]
        for label, c in conc:
            cells = [f"{row['files_per_s']:,.0f} ({row['speedup']:.1f}배)"
                     for row in c["levels"]]
            lines.append(f"| {label} | " + " | ".join(cells) + " |")
        lines += ["", "괄호 안은 1개씩 열 때 대비 배율입니다. 단계마다 서로 다른 "
                  f"파일 {conc[0][1]['files_per_level']:,}개를 썼습니다."]

    par = report.get("parallel")
    if par:
        where = "같은 물리 디스크" if par.get("same_disk") else "서로 다른 물리 디스크"
        lines += ["", "## 차례로 읽기 vs 동시에 읽기", "",
                  f"- 루트 위치: {where}",
                  f"- 차례로: {par['sequential_mb_s']:.0f} MiB/s",
                  f"- 동시에: {par['parallel_mb_s']:.0f} MiB/s",
                  f"- 배율: **{par['speedup']:.2f}배**"]

    sq = report.get("sqlite")
    if sq:
        lines += ["", "## 검사 기록(SQLite) 저장", "",
                  f"- 한 건씩: {sq['one_by_one']['rows_per_s']:,.0f}건/초",
                  f"- 묶어서: {sq['batched']['rows_per_s']:,.0f}건/초"]

    pipe = report.get("pipeline")
    lines += ["", "## 실제 검사 전체", ""]
    if isinstance(pipe, dict) and "first" in pipe:
        for name, title in (("first", "처음(기록 없음)"),
                            ("with_history", "두 번째(기록 재사용)")):
            run = pipe[name]
            t = run["timings"]
            lines.append(
                f"- {title}: **{run['seconds']:.1f}초** "
                f"(찾기 {t.get('scan', 0):.1f} · 해시 {t.get('hash', 0):.1f}) · "
                f"그룹 {run['groups']:,}개 · 기록 재사용 {run['history_hits']:,}회")
            if run["history_error"]:
                lines.append(f"  - 기록 오류: {run['history_error']}")
    else:
        lines.append(f"- 건너뜀: {pipe}")

    lines += ["", f"최대 메모리: {core.human_size(report['peak_memory'])}"]
    if report.get("interrupted"):
        lines += ["", "> 중간에 멈춰서 일부 결과만 있습니다."]
    lines += ["", "## 읽는 법", "",
              "- '다시 읽기'가 '처음 읽기'보다 훨씬 빠르면 Windows 캐시 효과입니다.",
              "- '처음 읽기'도 지나치게 빠르면 최근에 연 파일이라 캐시에 있었을 "
              "수 있습니다. PC를 다시 켠 직후에 재면 더 정확합니다.",
              "- '읽기+해시'가 '처음 읽기'보다 많이 느리면 CPU가 병목입니다.",
              "- '작은 파일 동시 열기' 배율이 크면 파일을 여는 대기 시간(보안 "
              "프로그램 검사 등)이 병목입니다. 앱은 지금 물리 디스크마다 파일을 "
              "하나씩 열므로, SSD에서 배율이 크면 개선 여지가 큽니다.",
              "- 하드디스크(HDD)는 같은 디스크의 두 폴더를 동시에 읽으면 오히려 "
              "느려지는 것이 보통입니다.",
              "- SSD는 같은 디스크에서도 동시에 읽으면 빨라질 수 있습니다. 앱은 "
              "지금 같은 물리 디스크를 한 번에 하나씩 읽으므로, 같은 SSD에서 "
              "배율이 크게 나오면 개선 여지가 있다는 뜻입니다."]
    return "\n".join(lines) + "\n"


def strip_entries(report: dict) -> dict:
    """파일 목록은 보고서에 남기지 않는다."""
    for r in report.get("roots", []):
        r.get("scan", {}).pop("entries", None)
    return report


# ----------------------------------------------------------------------
# 실행
# ----------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="중복 파일 정리 실제 디스크 벤치마크 (파일은 읽기만 합니다)")
    parser.add_argument("roots", nargs="+", help="측정할 폴더(1순위, 2순위 …)")
    parser.add_argument("--sample-mb", type=int, default=256,
                        help="루트마다 측정 하나에 읽을 양(MiB). 기본 256")
    parser.add_argument("--partial-files", type=int, default=500,
                        help="부분 해시를 잴 파일 수. 기본 500")
    parser.add_argument("--threads", type=parse_levels, default=[1, 2, 4, 8, 16],
                        help="작은 파일 동시 열기에서 비교할 스레드 수. 기본 1,2,4,8,16")
    parser.add_argument("--small-files", type=int, default=300,
                        help="작은 파일 동시 열기에서 단계마다 열 파일 수. 기본 300")
    parser.add_argument("--pipeline-limit-gb", type=float, default=50.0,
                        help="실제 검사에서 해시할 양이 이보다 크면 건너뜀. 기본 50")
    parser.add_argument("--skip-pipeline", action="store_true",
                        help="실제 검사 전체 측정을 건너뜀")
    parser.add_argument("--out", default=str(HERE / "bench-results"),
                        help="결과를 남길 폴더")
    parser.add_argument("--show-paths", action="store_true",
                        help="보고서에 폴더 전체 경로를 남김(기본은 드라이브 문자만)")
    parser.add_argument("--seed", type=int, default=0, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def check_roots(roots) -> str:
    for root in roots:
        if not os.path.isdir(root):
            return f"폴더가 아닙니다: {root}"
        reason = core.check_scan_root(root)
        if reason:
            return f"측정할 수 없는 폴더입니다: {root}\n  {reason}"
    return ""


def measure(roots, args, report: dict, work: Path) -> None:
    sample_bytes = args.sample_mb * MiB

    say("\n[1/9] 환경 확인")
    report["environment"] = environment(roots, args.show_paths)
    for r in report["environment"]["roots"]:
        say(f"  {r['label']}: {r['disk_key'][0]} {r['disk_key'][1]} · "
            f"{r.get('media', '?')} · {r['filesystem']}")

    say("\n[2/9] CPU 해시 속도")
    report["cpu_sha256_mb_s"] = cpu_hash_speed()
    say(f"  SHA-256 {report['cpu_sha256_mb_s']:.0f} MiB/s")

    per_root_sets = []
    all_entries = []
    for index, root in enumerate(roots):
        label = report["environment"]["roots"][index]["label"]
        say(f"\n[3/9] 파일 찾기 · {label}")
        scanned = scan(root)
        say(f"  {scanned['files']:,}개 · {core.human_size(scanned['bytes'])} · "
            f"{scanned['seconds']:.1f}초 ({scanned['files_per_s']:,.0f}개/초)")
        entry = {"label": label, "scan": scanned}
        report["roots"].append(entry)
        all_entries.extend(scanned["entries"])
        sets, small, pool = split_samples(scanned["entries"], sample_bytes,
                                          args.partial_files, args.seed + index)
        per_root_sets.append(sets)

        say(f"[4/9] 읽기 속도 · {label}")
        if not sets[0]:
            say("  1MiB 이상 파일이 없어 건너뜁니다")
        else:
            entry["reads"] = per_root_reads(sets)
            r = entry["reads"]
            say(f"  처음 {r['cold_mb_s']:.0f} · 다시 {r['warm_mb_s']:.0f} · "
                f"해시 포함 {r['hash_mb_s']:.0f} MiB/s")

        say(f"[5/9] 부분 해시 · {label}")
        entry["partial"] = partial_rate(small)
        if entry["partial"]["files"]:
            say(f"  {entry['partial']['files']:,}개 · "
                f"{entry['partial']['files_per_s']:,.0f}개/초")
        else:
            say("  잴 파일이 남지 않아 건너뜁니다(--sample-mb를 줄여 보세요)")

        say(f"[6/9] 작은 파일 동시 열기 · {label}")
        entry["concurrency"] = small_concurrency(pool, args.threads,
                                                 args.small_files)
        if entry["concurrency"]:
            say("  " + " · ".join(
                f"{row['threads']}개 {row['files_per_s']:,.0f}개/초"
                for row in entry["concurrency"]["levels"]))
            say(f"  가장 빠름: {entry['concurrency']['best_threads']}개 동시 "
                f"({entry['concurrency']['best_speedup']:.1f}배)")
        else:
            say("  2MB 이하 파일이 모자라 건너뜁니다")

    if len(roots) > 1 and all(s[2] and s[3] for s in per_root_sets):
        say("\n[7/9] 차례로 읽기 vs 동시에 읽기")
        report["parallel"] = parallel_vs_sequential(per_root_sets)
        keys = {tuple(r["disk_key"]) for r in report["environment"]["roots"]}
        report["parallel"]["same_disk"] = len(keys) < len(roots)
        p = report["parallel"]
        say(f"  차례로 {p['sequential_mb_s']:.0f} · 동시에 {p['parallel_mb_s']:.0f} "
            f"MiB/s ({p['speedup']:.2f}배)")
    else:
        say("\n[7/9] 동시 읽기: 루트가 하나이거나 큰 파일이 부족해 건너뜁니다")

    say("\n[8/9] 검사 기록(SQLite) 저장 속도")
    report["sqlite"] = sqlite_speed(work)
    sq = report["sqlite"]
    say(f"  한 건씩 {sq['one_by_one']['rows_per_s']:,.0f}건/초 · "
        f"묶어서 {sq['batched']['rows_per_s']:,.0f}건/초")

    say("\n[9/9] 실제 검사 전체")
    need = candidate_bytes(all_entries)
    limit = args.pipeline_limit_gb * 1024 ** 3
    if args.skip_pipeline:
        report["pipeline"] = "--skip-pipeline"
        say("  건너뜀(--skip-pipeline)")
    elif need > limit:
        report["pipeline"] = (f"해시할 양 {core.human_size(need)}이 한도 "
                              f"{args.pipeline_limit_gb:g} GB보다 큼")
        say(f"  건너뜀: {report['pipeline']} (--pipeline-limit-gb로 조정)")
    else:
        say(f"  최대 {core.human_size(need)}를 두 번 해시합니다")
        report["pipeline"] = pipeline(roots, work / "history")
        for name, run in report["pipeline"].items():
            say(f"  {name}: {run['seconds']:.1f}초 · 그룹 {run['groups']:,}개 · "
                f"기록 재사용 {run['history_hits']:,}회")


def save(report: dict, out_dir: str) -> tuple:
    report["peak_memory"] = peak_memory()
    report.setdefault("environment", {"python": sys.version.split()[0],
                                      "os": platform.platform(),
                                      "cpu_count": os.cpu_count(), "roots": []})
    report.setdefault("cpu_sha256_mb_s", 0.0)
    report.setdefault("pipeline", "측정 전 중단")
    strip_entries(report)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    json_path = out / f"benchmark-{stamp}.json"
    md_path = out / f"benchmark-{stamp}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    md_path.write_text(render_markdown(report), "utf-8")
    return md_path, json_path


def main(argv=None) -> int:
    args = parse_args(argv)
    roots = [os.path.normpath(os.path.abspath(r)) for r in args.roots]
    problem = check_roots(roots)
    if problem:
        say(problem)
        return 2

    report = {"started": time.strftime("%Y-%m-%d %H:%M:%S"),
              "options": {"sample_mb": args.sample_mb,
                          "partial_files": args.partial_files,
                          "threads": args.threads,
                          "small_files": args.small_files,
                          "roots": len(roots)},
              "roots": []}
    work = Path(tempfile.mkdtemp(prefix="dupfinder-bench-"))
    say("중복 파일 정리 벤치마크 · 파일은 읽기만 합니다 (Ctrl+C로 중단)")
    try:
        measure(roots, args, report, work)
    except KeyboardInterrupt:
        report["interrupted"] = True
        say("\n중단했습니다. 여기까지의 결과를 저장합니다.")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    md_path, json_path = save(report, args.out)
    say(f"\n결과: {md_path}")
    say(f"      {json_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
