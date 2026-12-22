@echo off
setlocal EnableExtensions DisableDelayedExpansion
echo Starting or reusing a 15-minute warm window. This uses Modal compute credits.
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\tools\modal_voice_control.ps1" -Action Open -Minutes 15 -NoPause
set "result=%errorlevel%"
pause
exit /b %result%
