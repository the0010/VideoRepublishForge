@echo off
rem Double-click to create a timestamped source backup in backups\.
setlocal

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Backup-LinguaForge.ps1"
set "CODE=%ERRORLEVEL%"

if not "%CODE%"=="0" (
    echo.
    echo Backup failed with code %CODE%.
)

pause
exit /b %CODE%
