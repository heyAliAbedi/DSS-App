@echo off
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [!] Python was not found in PATH. Please install Python 3.10+ and try again.
    pause
    exit /b 1
)

python launcher.py
set EXIT_CODE=%ERRORLEVEL%
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [!] Launcher exited with error code %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%
