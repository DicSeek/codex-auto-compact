@echo off
setlocal
cd /d "%~dp0" || exit /b 1
chcp 65001 >nul
echo Codex background mode: 127.0.0.1:19222
rem Second profile: add --remote-debugging-port=19223 to launch-codex-account.cmd.
echo For launch-codex-account.cmd add --remote-debugging-port=19223 and set the monitor port to 19223.
py -3 -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 (
    py -3 -X utf8 "%~dp0codex_launcher.py"
    goto done
)
python -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 (
    python -X utf8 "%~dp0codex_launcher.py"
    goto done
)
for %%V in (315 314 313 312 311 310 39) do (
    if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" (
        "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" -X utf8 "%~dp0codex_launcher.py"
        goto done
    )
)
echo Python 3.9 or newer is required.
pause
exit /b 1

:done
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
