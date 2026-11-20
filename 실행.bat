@echo off
rem ---------------------------------------------------------------
rem  Duplicate file finder - launcher (double-click this file)
rem  ASCII only on purpose: cmd.exe can garble non-ASCII text
rem  depending on the active code page.
rem ---------------------------------------------------------------
cd /d "%~dp0"
setlocal

set "PY_CMD="

rem Prefer the "py" launcher, then plain "python".
rem Run a probe so we never pick the Microsoft Store stub.
where py >nul 2>nul && py -c "import sys" >nul 2>nul && set "PY_CMD=py"
if not defined PY_CMD (
    where python >nul 2>nul && python -c "import sys" >nul 2>nul && set "PY_CMD=python"
)

if not defined PY_CMD (
    echo.
    echo [ERROR] Python 3 was not found.
    echo         Install it from https://www.python.org/downloads/
    echo         and check "Add python.exe to PATH".
    echo.
    pause
    exit /b 1
)

"%PY_CMD%" "%~dp0dup_finder_app.py"
if errorlevel 1 (
    echo.
    echo [ERROR] The program exited with an error.
    echo         Please copy the message above.
    echo.
    pause
)
