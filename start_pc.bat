@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" bot.py
) else (
    python bot_mobile.py
)
if errorlevel 1 (
    echo.
    echo Bot exited with an error. Press any key to close...
    pause >nul
)
