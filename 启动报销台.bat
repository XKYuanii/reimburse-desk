@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" -m desktop.app
) else (
    ".venv\Scripts\python.exe" -m desktop.app
)
