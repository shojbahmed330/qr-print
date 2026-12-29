@echo off
REM Fallback: run the desktop app from source (no .exe build).
setlocal
cd /d %~dp0
python --version >nul 2>&1 || (echo Python 3.12 বসান python.org থেকে। & pause & exit /b 1)
if not exist .venv-build python -m venv .venv-build
call .venv-build\Scripts\activate.bat
pip install -r requirements.txt -r requirements-desktop.txt
python desktop_app.py
pause
