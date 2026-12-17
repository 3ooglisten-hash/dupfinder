"""배포용 EXE가 제대로 묶였는지 확인하는 점검 모드 (`--self-test`).

GitHub Actions처럼 사람이 화면을 누를 수 없는 곳에서, 묶은 EXE를 실행해
화면 생성·글꼴·Pillow와 실제 중복 검사 → 격리 → 복원까지 한 번 해 본다.
모두 임시 폴더 안에서만 하고 끝나면 지운다. 사용자의 검사 기록과 삭제
기록(%LOCALAPPDATA%\\dupfinder)은 건드리지 않는다.

성공하면 0, 실패하면 1을 돌려준다. 창 없는 EXE는 표준 출력이 없으므로
결과를 report 파일에도 남긴다.
"""
import shutil
import sys
import tempfile
import traceback
from pathlib import Path


def _checks(work: Path, log) -> None:
    import tkinter as tk

    import dup_core as core
    import dup_finder_app as gui
    import next_features as features
    import scan_state as state

    # 1. 화면: 앱 창을 만들고 그려 본다. 기록 위치는 임시 폴더로 돌린다.
    state.BASE = work / "state"
    root = tk.Tk()
    root.withdraw()
    try:
        app = gui.DupFinderApp(root)
        root.update()
        log(f"화면 생성 OK (글꼴: {gui.FONT})")
        if sys.platform == "win32" and "Pretendard" not in gui.FONT:
            raise RuntimeError(f"번들 글꼴을 불러오지 못했습니다: {gui.FONT}")
        del app
    finally:
        for timer in root.tk.splitlist(root.tk.call("after", "info")):
            try:
                root.after_cancel(str(timer))
            except (TypeError, tk.TclError):
                pass
        root.destroy()

    # 2. 사진 비교에 쓰는 Pillow
    from PIL import Image, ImageTk  # noqa: F401
    log("Pillow OK")

    # 3. 중복 검사 → 격리 → 복원. 임시 폴더는 AppData 아래라 보호 폴더로
    #    걸러지므로, 시스템 폴더 규칙을 뺀 규칙으로 검사한다.
    data = work / "data"
    data.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (data / name).write_bytes(b"dupfinder self-test " * 64)
    (data / "other.txt").write_bytes(b"unique")
    rules = core.ProtectionRules()
    plan = core.find_duplicates(str(data), rules=rules).plan
    if len(plan) != 3 or sum(not it.keep for it in plan) != 2:
        raise RuntimeError(f"중복 검사 결과가 이상합니다: {len(plan)}개")
    log("중복 검사 OK")

    logs = work / "logs"
    with core.DeletionJournal(str(logs)) as journal:
        run = core.verify_and_delete(plan, method="quarantine", journal=journal,
                                     rules=rules)
    if run.delete.deleted != 2:
        raise RuntimeError(f"격리 실패: {run.delete.failures or run.verify.blocked}")
    log("격리 OK")

    entries = features.quarantined(str(logs))
    done, failed = features.restore_quarantined(entries, str(logs))
    if len(done) != 2 or failed:
        raise RuntimeError(f"복원 실패: {failed}")
    if sorted(p.name for p in data.iterdir()) != ["a.txt", "b.txt", "c.txt", "other.txt"]:
        raise RuntimeError("복원 후 파일 목록이 다릅니다")
    log("복원 OK")


def run(report=None) -> int:
    lines = []

    def log(text):
        lines.append(text)
        if sys.stdout is not None:
            print(text, flush=True)

    work = Path(tempfile.mkdtemp(prefix="dupfinder-selftest-"))
    code = 1
    try:
        log(f"dupfinder self-test · Python {sys.version.split()[0]} · "
            f"{'EXE' if getattr(sys, 'frozen', False) else 'source'}")
        _checks(work, log)
        log("SELF-TEST PASSED")
        code = 0
    except Exception:                                     # noqa: BLE001
        log(traceback.format_exc())
        log("SELF-TEST FAILED")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if report:
            Path(report).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return code


def report_arg(argv):
    """`--self-test [보고서 경로]`의 보고서 경로."""
    i = argv.index("--self-test")
    return argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("-") else None


if __name__ == "__main__":
    sys.exit(run(report_arg(sys.argv) if "--self-test" in sys.argv else None))
