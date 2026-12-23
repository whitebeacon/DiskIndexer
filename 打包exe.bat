@echo off
setlocal
cd /d "%~dp0"
python scripts\build.py
if errorlevel 1 (
    echo Build failed. See the error above.
    pause
    exit /b 1
)
echo Build finished. See dist\
pause
