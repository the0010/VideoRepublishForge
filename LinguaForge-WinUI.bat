@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem ASCII-only launcher for the real WinUI frontend. No automatic build or install.

pushd "%~dp0"
if errorlevel 1 (
    echo Cannot open the project directory.
    pause
    exit /b 1
)

set "VRF_PYTHON=%CD%\.venv\Scripts\python.exe"
if not exist "%VRF_PYTHON%" (
    echo Project venv not found. Create it from the project directory:
    echo     py -3.12 -m venv .venv
    echo     .venv\Scripts\python.exe -m pip install -r requirements-dev.txt
    popd
    pause
    exit /b 1
)

"%VRF_PYTHON%" main.py --frontend winui %*
set "VRF_EXIT_CODE=%ERRORLEVEL%"
popd

if not "%VRF_EXIT_CODE%"=="0" (
    echo.
    echo VideoRepublishForge WinUI exited with code %VRF_EXIT_CODE%.
    pause
)
exit /b %VRF_EXIT_CODE%
