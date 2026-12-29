@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "YTAP_UNATTENDED=1"
if not exist logs mkdir logs
".venv\Scripts\python.exe" main.py --mode full >> "logs\scheduler.log" 2>&1
exit /b %errorlevel%
