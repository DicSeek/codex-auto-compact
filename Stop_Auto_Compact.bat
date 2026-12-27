@echo off
setlocal
call "%~dp0Start_Auto_Compact.bat" --stop
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
