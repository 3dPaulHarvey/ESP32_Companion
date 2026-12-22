@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "voicePython=%LOCALAPPDATA%\ESP32_Companion\voice-preview\.venv\Scripts\python.exe"
if not exist "%voicePython%" (
    echo The project's Python environment with aiohttp is not installed.
    pause
    exit /b 1
)
"%voicePython%" -X utf8 "%~dp0tools\venice_trial.py"
set "result=%errorlevel%"
pause
exit /b %result%
