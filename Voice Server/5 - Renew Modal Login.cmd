@echo off
setlocal EnableExtensions DisableDelayedExpansion
echo This replaces the saved esp32-companion management login on this PC.
echo Choose the robot's Modal workspace in the browser.
"%SystemRoot%\System32\choice.exe" /C YN /M "Continue to Modal sign-in"
if not "%errorlevel%"=="1" exit /b 0
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\tools\modal_voice_control.ps1" -Action Login -NoPause
set "result=%errorlevel%"
pause
exit /b %result%
