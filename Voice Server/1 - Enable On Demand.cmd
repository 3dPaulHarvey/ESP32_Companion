@echo off
setlocal EnableExtensions DisableDelayedExpansion
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\tools\modal_voice_control.ps1" -Action OnDemand -NoPause
set "result=%errorlevel%"
pause
exit /b %result%
