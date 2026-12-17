# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 설정: 폴더형(onedir) 창 앱. build_exe.py가 이 파일로 빌드한다.
# 파일 하나짜리(onefile)는 실행할 때마다 임시 폴더에 풀어 시작이 느리고
# 백신 오탐도 잦아서 쓰지 않는다.

a = Analysis(
    ["dup_finder_app.py"],
    datas=[("fonts", "fonts")],           # Pretendard 글꼴과 라이선스
    hiddenimports=["selftest"],           # main()에서 필요할 때만 import
    excludes=["test", "unittest.test", "pydoc_data"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DupFinder",
    console=False,                        # 검은 콘솔 창 없이 실행
    upx=False,                            # UPX 압축은 백신 오탐을 늘린다
    version="build/version_info.txt",     # build_exe.py가 VERSION으로 만든다
)
coll = COLLECT(exe, a.binaries, a.datas, name="DupFinder", upx=False)
