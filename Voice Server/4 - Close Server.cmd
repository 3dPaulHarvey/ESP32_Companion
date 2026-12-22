@echo off
setlocal EnableExtensions DisableDelayedExpansion
echo Closing interrupts conversations and blocks the robot from starting voice.
echo Use Enable On Demand to restore normal operation.
"%SystemRoot%\System32\choice.exe" /C YN /M "Close the voice server"
if not "%errorlevel%"=="1" exit /b 0
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\tools\modal_voice_control.ps1" -Action Close -NoPause
set "result=%errorlevel%"
pause
exit /b %result%
