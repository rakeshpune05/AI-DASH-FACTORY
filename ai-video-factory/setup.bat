@echo off
setlocal
cd /d "%~dp0"
echo === YT_AutoPilot setup ===

set "PY="
py -3.11 -c "import sys" >nul 2>&1 && set "PY=py -3.11"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info[:2]==(3,11) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY (
    echo Python 3.11 was not found. Install 3.11.9 from python.org and tick "Add python.exe to PATH".
    goto :fail
)

if not exist ".venv\Scripts\python.exe" %PY% -m venv .venv
if not exist ".venv\Scripts\python.exe" goto :fail

".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :fail

if not exist ".env" copy ".env.example" ".env" >nul
for %%D in (output logs assets\broll assets\music assets\fonts) do if not exist "%%D" mkdir "%%D"

echo.
echo Checking FFmpeg and keys...
".venv\Scripts\python.exe" main.py --mode check
if errorlevel 1 goto :fail

echo.
echo Setup finished. Next: fill in .env, then run  .venv\Scripts\python main.py --mode preview
pause
exit /b 0

:fail
echo.
echo Setup did not finish. Fix the message above and run setup.bat again.
pause
exit /b 1
