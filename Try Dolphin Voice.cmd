@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "modalPython=%LOCALAPPDATA%\ESP32_Companion\modal-client\Scripts\python.exe"
if not exist "%modalPython%" (
    echo The project's Modal client is not installed.
    pause
    exit /b 1
)
echo This test uses Cloudflare Workers AI and Modal A10 credits. No robot changes.
"%modalPython%" -B -X utf8 "%~dp0tools\dolphin_trial.py"
set "result=%errorlevel%"
pause
exit /b %result%
