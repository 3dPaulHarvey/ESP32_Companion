<#
.SYNOPSIS
Enable on-demand access, open a warm window, close, or inspect Modal voice.
.EXAMPLE
.\tools\modal_voice_control.ps1 -Action Warm -Gpu A10 -Minutes 15
.EXAMPLE
.\tools\modal_voice_control.ps1 -Action Status -Gpu A10
.EXAMPLE
.\tools\modal_voice_control.ps1 -Action Open -Minutes 15
.EXAMPLE
.\tools\modal_voice_control.ps1 -Action Close
.EXAMPLE
.\tools\modal_voice_control.ps1 -Action OnDemand
.EXAMPLE
.\tools\modal_voice_control.ps1 -Action Login
.NOTES
Open restores the A10 deployment if closed, starts a bounded cloud warm window,
and waits for readiness. Close blocks voice access and releases the GPU while
preserving the deployment's startup cache; uncertainty triggers a full stop.
OnDemand enables robot-triggered startup with zero minimum GPU containers,
stops any bounded warm controller, and sends no GPU readiness request.
These controls do not switch the robot route or start/stop the local clone.
Warm is an alias for Open on A10. Status never wakes a GPU.
Login renews the esp32-companion management profile through a browser.
#>
param(
    [Parameter(Mandatory=$true)][ValidateSet('Open', 'OnDemand', 'Close', 'Warm', 'Status', 'Login')][string]$Action,
    [ValidateSet('A10', 'L40S')][string]$Gpu = 'A10',
    [ValidateSet(15, 30)][int]$Minutes = 15,
    [switch]$NoPause
)
$ErrorActionPreference = 'Stop'
$modalPython = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\modal-client\Scripts\python.exe'
$previousUtf8 = $env:PYTHONUTF8
$previousIoEncoding = $env:PYTHONIOENCODING
$previousProfile = $env:MODAL_PROFILE
$controlExit = 0
try {
    $host.UI.RawUI.WindowTitle = "Modal Voice - $Action"
    if (-not (Test-Path -LiteralPath $modalPython -PathType Leaf)) {
        throw 'The isolated Modal client is not installed on this PC.'
    }
    $env:PYTHONUTF8 = '1'
    $env:PYTHONIOENCODING = 'utf-8'
    if ($Action -in @('Open', 'OnDemand', 'Close') -and $Gpu -ne 'A10') {
        throw 'Open, OnDemand and Close manage the selected A10 voice only.'
    }
    if ($Action -eq 'Login') {
        Write-Host 'Sign in to the robot workspace to renew the esp32-companion profile.'
    } elseif ($Action -in @('Open', 'Warm')) {
        Write-Host "Opening Modal $Gpu with a bounded $Minutes-minute warm window..."
    } elseif ($Action -eq 'OnDemand') {
        Write-Host 'Enabling automatic Modal A10 startup from the robot...'
    } elseif ($Action -eq 'Close') {
        Write-Host 'Closing Modal A10 voice and stopping its cloud compute...'
    } else {
        Write-Host "Checking Modal $Gpu without waking its GPU..."
    }
    if ($Action -eq 'Login') {
        # Modal's token writer selects the storage profile from this variable.
        $env:MODAL_PROFILE = 'esp32-companion'
        & $modalPython -I -X utf8 -m modal token new --no-activate --verify --expires-in 7d
    } elseif ($Gpu -eq 'A10') {
        $desktopAction = if ($Action -eq 'Warm') { 'open' } else { $Action.ToLowerInvariant() }
        & $modalPython -X utf8 (Join-Path $PSScriptRoot 'modal_voice_desktop.py') `
            $desktopAction --minutes $Minutes
    } else {
        & $modalPython -X utf8 (Join-Path $PSScriptRoot 'modal_voice_control.py') `
            ($Action.ToLowerInvariant()) --gpu $Gpu --minutes $Minutes
    }
    $controlExit = $LASTEXITCODE
    if ($controlExit -ne 0 -and $Action -ne 'Login') {
        Write-Host 'If your management login expired, run Renew Modal Login and then Check Status.' -ForegroundColor Yellow
    }
} catch {
    Write-Host ('Modal voice control did not complete: ' + $_.Exception.Message) -ForegroundColor Red
    $controlExit = 1
} finally {
    $env:PYTHONUTF8 = $previousUtf8
    $env:PYTHONIOENCODING = $previousIoEncoding
    $env:MODAL_PROFILE = $previousProfile
}
if (-not $NoPause) {
    [void](Read-Host 'Press Enter to close this window')
}
exit $controlExit
