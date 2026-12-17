"""배포용 EXE를 만들고 점검한 뒤 zip과 SHA-256 체크섬을 남긴다.

    py -m pip install -r requirements-build.txt
    py build_exe.py

결과: dist/DupFinder-v<버전>-windows-x64.zip 과 같은 이름의 .sha256.
GitHub Actions의 릴리스 워크플로우도 이 스크립트를 그대로 쓴다.

    py build_exe.py --notes 노트.md   # 릴리스 노트만 만든다(CHANGELOG에서)
"""
import hashlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"
APP = DIST / "DupFinder"
EXE = APP / "DupFinder.exe"

VERSION_INFO = """VSVersionInfo(
  ffi=FixedFileInfo(filevers={t}, prodvers={t}),
  kids=[
    StringFileInfo([StringTable('041204B0', [
      StringStruct('ProductName', '중복 파일 정리'),
      StringStruct('FileDescription', '중복 파일 정리'),
      StringStruct('FileVersion', '{v}'),
      StringStruct('ProductVersion', '{v}'),
      StringStruct('OriginalFilename', 'DupFinder.exe')])]),
    VarFileInfo([VarStruct('Translation', [0x0412, 1200])])
  ]
)
"""


def version() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def write_version_info(ver: str) -> None:
    parts = [int(p) for p in ver.split(".")[:3]]
    numbers = tuple(parts + [0] * (4 - len(parts)))
    BUILD.mkdir(exist_ok=True)
    (BUILD / "version_info.txt").write_text(
        VERSION_INFO.format(t=numbers, v=ver), encoding="utf-8")


def build() -> None:
    shutil.rmtree(APP, ignore_errors=True)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                    "--distpath", str(DIST), "--workpath", str(BUILD / "pyinstaller"),
                    str(ROOT / "dupfinder.spec")], cwd=ROOT, check=True)
    if not EXE.is_file():
        raise SystemExit(f"빌드 결과가 없습니다: {EXE}")


def self_test() -> None:
    """묶은 EXE를 점검 모드로 실행한다. 창 앱이라 결과는 보고서 파일로 받는다."""
    report = BUILD / "self-test.txt"
    report.unlink(missing_ok=True)
    done = subprocess.run([str(EXE), "--self-test", str(report)], timeout=300)
    text = report.read_text(encoding="utf-8") if report.exists() else "(보고서 없음)"
    print(text)
    if done.returncode != 0 or "SELF-TEST PASSED" not in text:
        raise SystemExit(f"EXE 점검 실패 (종료 코드 {done.returncode})")


def package(ver: str) -> Path:
    for extra in ("README.md", "CHANGELOG.md"):
        shutil.copy2(ROOT / extra, APP / extra)
    archive = DIST / f"DupFinder-v{ver}-windows-x64.zip"
    archive.unlink(missing_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(APP.rglob("*")):
            if path.is_file():
                zf.write(path, Path("DupFinder") / path.relative_to(APP))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (DIST / (archive.name + ".sha256")).write_text(
        f"{digest}  {archive.name}\n", encoding="ascii")
    return archive


NOTES_HEAD = """## 설치

**DupFinder-v{v}-windows-x64.zip**을 받아 원하는 폴더에 풀고 `DupFinder\\DupFinder.exe`를 실행하세요. Python은 필요 없습니다. 검사 기록·설정·삭제 기록은 이전 버전과 같은 위치(`%LOCALAPPDATA%\\dupfinder`)를 그대로 씁니다.

- 처음 실행할 때 "Windows의 PC 보호" 창이 뜨면 **추가 정보 → 실행**을 누르세요. 코드 서명을 하지 않은 프로그램이라 뜨는 안내입니다.
- 받은 파일이 손상되지 않았는지는 `.sha256` 파일의 값과 PowerShell의 `Get-FileHash <zip 파일>` 결과를 비교해 확인할 수 있습니다.
- Python이 있다면 지금처럼 **Source code (zip)**을 받아 `실행.bat`으로 실행해도 됩니다.

"""


def changelog_section(ver: str) -> str:
    """CHANGELOG.md에서 '## [버전]' 부분만 꺼낸다."""
    lines = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.startswith(f"## [{ver}]")), None)
    if start is None:
        raise SystemExit(f"CHANGELOG.md에 [{ver}] 항목이 없습니다")
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith("## [")), len(lines))
    return "\n".join(lines[start + 1:end]).strip() + "\n"


def write_notes(path: str) -> None:
    ver = version()
    Path(path).write_text(NOTES_HEAD.format(v=ver) + "## 변경 사항\n\n"
                          + changelog_section(ver), encoding="utf-8")


def main() -> None:
    if "--notes" in sys.argv:
        write_notes(sys.argv[sys.argv.index("--notes") + 1])
        return
    ver = version()
    write_version_info(ver)
    build()
    self_test()
    archive = package(ver)
    size = archive.stat().st_size / 1048576
    print(f"완료: {archive} ({size:.1f} MB)")


if __name__ == "__main__":
    main()
