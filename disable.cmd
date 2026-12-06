@echo off
chcp 65001 >nul
where python.exe >nul 2>nul
if not errorlevel 1 (
    python.exe "%~dp0resume.py" disable
) else (
    py.exe -3 "%~dp0resume.py" disable
)
pause
