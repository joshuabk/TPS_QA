@echo off
rem Double-click this file to run the TPS QA app as a server for the hospital network (port 2010).
rem Close this window to stop it.
rem To use another port, change 2010 below. To listen on one IP address of this computer only,
rem change 0.0.0.0 to that address (0.0.0.0 means every address this computer has).
set TPSQA_PORT=2010
set TPSQA_BIND=0.0.0.0
cd /d "%~dp0"
title TPS QA server
if not exist ".venv\Scripts\python.exe" (
  echo First start: setting up Python packages. This takes a few minutes...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  if not exist ".venv\Scripts\python.exe" (
    echo Python was not found. Install Python 3.11 or newer from python.org, then start this file again.
    pause
    exit /b 1
  )
  if exist wheels (
    ".venv\Scripts\python" -m pip install --no-index --find-links wheels -r requirements.txt
  ) else (
    ".venv\Scripts\python" -m pip install -r requirements.txt
  )
  if errorlevel 1 (
    echo Installing the packages failed. See the README, section "Setting it up".
    pause
    exit /b 1
  )
)
".venv\Scripts\python" -c "import waitress" 2>nul
if errorlevel 1 (
  echo Installing the web server package...
  if exist wheels (
    ".venv\Scripts\python" -m pip install --no-index --find-links wheels waitress
  ) else (
    ".venv\Scripts\python" -m pip install waitress
  )
  if errorlevel 1 (
    echo Installing waitress failed. See the README, section "Running it on a server".
    pause
    exit /b 1
  )
)
".venv\Scripts\python" manage.py migrate --noinput
if errorlevel 1 ( pause & exit /b 1 )
echo.
".venv\Scripts\python" serve.py %TPSQA_PORT%
pause
