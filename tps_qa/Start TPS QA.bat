@echo off
rem Double-click this file to start the TPS QA app. Close this window to stop it.
cd /d "%~dp0"
title TPS QA app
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
".venv\Scripts\python" manage.py migrate --noinput
if errorlevel 1 ( pause & exit /b 1 )
echo.
echo TPS QA is running. Leave this window open while you use it; close it to stop the app.
start "" http://127.0.0.1:8000/
".venv\Scripts\python" manage.py runserver 127.0.0.1:8000 --noreload
pause
