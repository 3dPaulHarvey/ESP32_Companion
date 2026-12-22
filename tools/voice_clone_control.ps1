param(
    [Parameter(Mandatory=$true)][ValidateSet('Open', 'Close')][string]$Action,
    [switch]$NoPause
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\voice-bridge'
$pausePath = Join-Path $runtime 'supervisor-paused.flag'
$statePath = Join-Path $runtime 'state.json'
$supervisorStatePath = Join-Path $runtime 'supervisor-state.json'
$taskName = 'ESP32 Companion Voice Bridge'
$voicePython = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\voice-preview\.venv\Scripts\python.exe'
$tunnelExe = Join-Path $runtime 'cloudflared-2026.12.0.exe'
. (Join-Path $PSScriptRoot 'voice_tunnel_config.ps1')

function Read-ControlJson([string]$Path) {
    if (Test-Path -LiteralPath $Path) {
        return [IO.File]::ReadAllText($Path) | ConvertFrom-Json
    }
    return $null
}
function Test-ControlProcess($IdValue, $Started, [string]$ExpectedPath) {
    if (-not $IdValue -or -not $Started) { return $false }
    $process = Get-Process -Id $IdValue -ErrorAction SilentlyContinue
    return [bool]($process -and $process.Path -eq $ExpectedPath -and
        $process.StartTime.ToUniversalTime().ToString('o') -eq $Started)
}
function Get-ControlHealth {
    try { return Invoke-RestMethod -Uri 'http://127.0.0.1:8789/health' -TimeoutSec 2 }
    catch { return $null }
}

try {
    $host.UI.RawUI.WindowTitle = "Voice Clone - $Action"
    if ($Action -eq 'Close') {
        Write-Host 'Closing the voice clone and freeing its GPU memory...'
        Write-Host 'This closes the PC voice service; a configured cloud voice keeps running.'
        # The managed stop writes its persistent pause flag before stopping only
        # the recorded processes. The supervisor therefore cannot relaunch them.
        & (Join-Path $PSHOME 'powershell.exe') -NoProfile -NonInteractive -ExecutionPolicy Bypass `
            -File (Join-Path $PSScriptRoot 'voice_bridge.ps1') -Action stop | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'The managed stop failed.' }
        $deadline = (Get-Date).AddSeconds(20)
        do {
            $state = Read-ControlJson $statePath
            $stillRunning = $state -and (
                (Test-ControlProcess $state.service_pid $state.service_started $voicePython) -or
                (Test-ControlProcess $state.tunnel_pid $state.tunnel_started $tunnelExe))
            if (-not $stillRunning -and -not (Get-ControlHealth)) { break }
            if ((Get-Date) -ge $deadline) { throw 'The service has not finished closing.' }
            Start-Sleep -Milliseconds 500
        } while ($true)
        Write-Host 'CLOSED. Voice model unloaded; automatic recovery is paused.' -ForegroundColor Green
        Write-Host 'This stays closed across Windows sign-ins until you use Open.'
    } else {
        $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        if (-not $task -or $task.Description -ne "ESP32 Companion voice supervisor managed by $projectRoot") {
            throw 'This workspace voice supervisor is not installed.'
        }
        $configuration = Get-VoiceTunnelConfiguration $projectRoot
        Write-Host 'Opening the voice clone. Model loading may take a minute or more...'
        Write-Host 'Wait for READY before asking the robot a question.'
        # Let the single-instance supervisor own startup, tunnel readiness and
        # activation. Repeated Open clicks cannot start extra model copies.
        if (Test-Path -LiteralPath $pausePath) { Remove-Item -LiteralPath $pausePath }
        if ($task.State -ne 'Running') { Start-ScheduledTask -TaskName $taskName }
        $deadline = (Get-Date).AddSeconds(420)
        do {
            if (Test-Path -LiteralPath $pausePath) { throw 'Startup was paused or cancelled. The clone remains closed.' }
            $state = Read-ControlJson $statePath
            $supervisor = Read-ControlJson $supervisorStatePath
            $health = Get-ControlHealth
            if ($state -and $health.ready -and $supervisor.status -eq 'healthy' -and
                (Test-ControlProcess $state.service_pid $state.service_started $voicePython) -and
                (Test-ControlProcess $state.tunnel_pid $state.tunnel_started $tunnelExe) -and
                (Test-VoiceTunnelState $state $configuration) -and
                (Test-VoiceTunnelReady $configuration -Public -ExpectedPipeline $health.pipeline -MetricsPort (Get-VoiceTunnelMetricsPort $state))) {
                break
            }
            if ((Get-Date) -ge $deadline) { throw 'Startup is taking longer than expected; inspect the voice bridge status.' }
            Start-Sleep -Seconds 2
        } while ($true)
        Write-Host 'READY. Voice clone, tunnel and automatic recovery are running.' -ForegroundColor Green
    }
    if (-not $NoPause) { Start-Sleep -Seconds 3 }
} catch {
    Write-Host ('Voice Clone ' + $Action + ' did not complete: ' + $_.Exception.Message) -ForegroundColor Red
    Write-Host 'Check status with tools\voice_bridge.ps1 -Action status.'
    if (-not $NoPause) { [void](Read-Host 'Press Enter to close this window') }
    exit 1
}
