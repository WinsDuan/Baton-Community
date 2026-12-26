@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -m scripts.display_host
) else (
    start "" pythonw -m scripts.display_host
)
if errorlevel 1 pause
