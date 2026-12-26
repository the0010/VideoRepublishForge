@echo off
rem LinguaForge Qt launcher (compatibility frontend) -- double-click this instead of
rem running "python main.py --frontend qt". The default frontend is WinUI; see
rem LinguaForge-WinUI.bat.
rem
rem Why this file exists: the global Python 3.12 install carries the PySide6 build
rem of qfluentwidgets. Launching this project with it imports fine and then dies
rem inside MainWindow() while building the navigation bar, printing forty lines of
rem PySide6 function signatures that never mention the real cause. This project
rem must run on its own venv, so the interpreter path is pinned here.
rem
rem Keep this file ASCII-only. cmd.exe parses a .bat line by line using the console
rem code page, so UTF-8 bytes get split mid-character and comment lines turn into
rem commands. Chinese user-facing text belongs in main.py, which prints it fine.

setlocal

rem Run elevated by default: relaunch through UAC when this was started without
rem administrator rights, then continue in the elevated copy.
rem "fltmc" needs administrator rights and, unlike "net session", does not depend
rem on the Server service being running -- a stopped service would otherwise look
rem like "not admin" forever and bounce this script through UAC on every start.
rem LF_ELEVATED is a second belt: if the relaunched copy still fails the test, it
rem runs anyway instead of spawning another child.
fltmc >nul 2>&1
if "%ERRORLEVEL%"=="0" goto :elevated
if defined LF_ELEVATED goto :elevated

echo Requesting administrator privileges...
set "LF_SELF=%~f0"
set "LF_ELEVATED=1"
rem The path travels through the environment rather than the command line, so
rem spaces and quotes inside it cannot break the PowerShell parse. -Verb RunAs is
rem what raises the UAC prompt; the child inherits LF_ELEVATED.
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:LF_SELF -Verb RunAs" >nul 2>&1
if errorlevel 1 (
    echo.
    echo Elevation was declined or failed. LinguaForge did not start.
    echo Right-click this file and choose "Run as administrator" to retry.
    echo.
    pause
)
exit /b

:elevated

rem %~dp0 is this script's own directory, so double-clicking works from anywhere.
rem An elevated relaunch starts in C:\Windows\System32, so this matters twice over.
pushd "%~dp0"

set "PYTHON=.venv\Scripts\python.exe"

if not exist "%PYTHON%" (
    echo Project venv not found: %CD%\%PYTHON%
    echo.
    echo Create it first, from this directory:
    echo     py -3.11 -m venv .venv
    echo     .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    popd
    pause
    exit /b 1
)

"%PYTHON%" main.py --frontend qt
set "CODE=%ERRORLEVEL%"
popd

rem A clean exit closes the window; a failure keeps it open so the message above
rem does not vanish in a flash.
if not "%CODE%"=="0" (
    echo.
    echo LinguaForge exited with code %CODE%
    pause
)
exit /b %CODE%
