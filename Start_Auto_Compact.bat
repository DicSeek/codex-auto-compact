@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if "%~1"=="" title Codex Auto Compact

py -3 -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 (
    py -3 -X utf8 "%~dp0auto_compact.py" %*
    goto done
)
python -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1
if not errorlevel 1 (
    python -X utf8 "%~dp0auto_compact.py" %*
    goto done
)
for %%V in (315 314 313 312 311 310 39) do (
    if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" (
        "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" -X utf8 "%~dp0auto_compact.py" %*
        goto done
    )
)
echo Python 3.9 or newer is required. Install Python with the py launcher or add it to PATH.
if "%~1"=="" pause
exit /b 1

:done
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" if "%~1"=="" pause
exit /b %RC%
