param(
    [ValidateSet('start', 'restart-tunnel', 'cleanup-tunnel', 'status', 'stop', 'activate', 'deactivate')][string]$Action = 'status',
    [string]$Profile,
    [string]$Personality,
    [int]$Port = 8789,
    [switch]$SupervisorAction
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\voice-bridge'
$statePath = Join-Path $runtime 'state.json'
$pausePath = Join-Path $runtime 'supervisor-paused.flag'
$activationPath = Join-Path $runtime 'activation-state.json'
$startFailurePath = Join-Path $runtime 'start-failure.json'
$tokenPath = Join-Path $projectRoot 'private\voice-bridge-token.txt'
$voicePython = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\voice-preview\.venv\Scripts\python.exe'
$bridgeScript = Join-Path $PSScriptRoot 'voice_bridge.py'
$tunnelExe = Join-Path $runtime 'cloudflared-2026.12.0.exe'
$utf8 = New-Object System.Text.UTF8Encoding($false)
New-Item -ItemType Directory -Force -Path $runtime | Out-Null
. (Join-Path $PSScriptRoot 'voice_bridge_policy.ps1')
. (Join-Path $PSScriptRoot 'voice_tunnel_config.ps1')

function Read-State {
    if (Test-Path -LiteralPath $statePath) { return Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json }
    return $null
}
function Managed-Process($idValue, $startValue, $expectedPath) {
    if (-not $idValue -or -not $startValue) { return $null }
    $process = Get-Process -Id $idValue -ErrorAction SilentlyContinue
    if ($process -and $process.Path -eq $expectedPath -and $process.StartTime.ToUniversalTime().ToString('o') -eq $startValue) { return $process }
    return $null
}
function Bridge-Health($state) {
    try { return Invoke-RestMethod -Uri "http://127.0.0.1:$($state.port)/health" -TimeoutSec 3 } catch { return $null }
}
function Save-BridgeState($ServiceProcess, $TunnelProcess, [string]$Origin, [string]$Mode = '', [int]$MetricsPort = 0) {
    if (-not $Mode) { $Mode = $tunnelConfiguration.mode }
    if (-not $MetricsPort) { $MetricsPort = $tunnelMetricsPort }
    $value = @{port=$Port; origin=$Origin; tunnel_mode=$Mode; tunnel_metrics_port=$MetricsPort; service_pid=0; service_started=''; tunnel_pid=0; tunnel_started=''}
    if ($fallbackTunnelRecord) { $value.fallback_tunnel = $fallbackTunnelRecord }
    if ($ServiceProcess) { $value.service_pid=$ServiceProcess.Id; $value.service_started=$ServiceProcess.StartTime.ToUniversalTime().ToString('o') }
    if ($TunnelProcess) { $value.tunnel_pid=$TunnelProcess.Id; $value.tunnel_started=$TunnelProcess.StartTime.ToUniversalTime().ToString('o') }
    $temporary = $statePath + '.tmp'
    [IO.File]::WriteAllText($temporary, ($value | ConvertTo-Json), $utf8)
    Move-Item -LiteralPath $temporary -Destination $statePath -Force
}
function Remove-IdleFallbackTunnel($CurrentState) {
    if (-not $CurrentState.fallback_tunnel) { return }
    $receipt = if (Test-Path -LiteralPath $activationPath) { Get-Content -LiteralPath $activationPath -Raw | ConvertFrom-Json } else { $null }
    if (-not $receipt -or $receipt.origin -cne $CurrentState.origin -or $receipt.tunnel_mode -cne $CurrentState.tunnel_mode) { return }
    $currentService = Managed-Process $CurrentState.service_pid $CurrentState.service_started $voicePython
    $currentTunnel = Managed-Process $CurrentState.tunnel_pid $CurrentState.tunnel_started $tunnelExe
    $health = Bridge-Health $CurrentState
    if (-not $currentService -or -not $currentTunnel -or -not $health.ready -or
        -not ($health.active_sessions -is [int] -or $health.active_sessions -is [long]) -or $health.active_sessions -ne 0 -or
        -not (Test-VoiceTunnelState $CurrentState $tunnelConfiguration) -or
        -not (Test-VoiceTunnelReady $tunnelConfiguration -Public -ExpectedPipeline $health.pipeline -MetricsPort (Get-VoiceTunnelMetricsPort $CurrentState))) { return }
    $fallback = $CurrentState.fallback_tunnel
    $old = Managed-Process $fallback.tunnel_pid $fallback.tunnel_started $tunnelExe
    if ($old) {
        Stop-Process -Id $old.Id
        if (-not $old.WaitForExit(5000)) { return }
    }
    $script:fallbackTunnelRecord = $null
    Save-BridgeState $currentService $currentTunnel $CurrentState.origin $CurrentState.tunnel_mode (Get-VoiceTunnelMetricsPort $CurrentState)
    Write-Output 'Previous tunnel retired after successful activation and idle voice service.'
}
function Run-Wrangler([string[]]$Arguments) {
    $node = Join-Path $projectRoot '.tools\node-v24.22.3-win-x64\node.exe'
    if (-not (Test-Path -LiteralPath $node)) { $node = (Get-Command node.exe).Source }
    $cli = Join-Path $projectRoot 'cloudflare-worker\node_modules\wrangler\bin\wrangler.js'
    $oldMetrics = $env:WRANGLER_SEND_METRICS
    $oldFetch = $env:CLOUDFLARE_CF_FETCH_ENABLED
    $env:WRANGLER_SEND_METRICS = 'false'
    $env:CLOUDFLARE_CF_FETCH_ENABLED = 'false'
    Push-Location (Join-Path $projectRoot 'cloudflare-worker')
    try {
        & $node $cli @Arguments
        if ($LASTEXITCODE -ne 0) { throw 'Worker configuration update failed.' }
    } finally {
        Pop-Location
        $env:WRANGLER_SEND_METRICS = $oldMetrics
        $env:CLOUDFLARE_CF_FETCH_ENABLED = $oldFetch
    }
}

$state = Read-State
$fallbackTunnelRecord = if ($state) { $state.fallback_tunnel } else { $null }
if ($Action -eq 'status') {
    if (-not $state) { Write-Output 'Voice bridge has not been started with this tool.'; exit 0 }
    $service = Managed-Process $state.service_pid $state.service_started $voicePython
    $tunnel = Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe
    [pscustomobject]@{service_running=[bool]$service; tunnel_running=[bool]$tunnel; tunnel_mode=$(if ($state.tunnel_mode) {$state.tunnel_mode} else {'quick'}); origin=$state.origin; health=(Bridge-Health $state)} | ConvertTo-Json -Depth 5
    exit 0
}
if ($Action -eq 'stop') {
    if (-not $SupervisorAction) { [IO.File]::WriteAllText($pausePath, 'Manual stop', $utf8) }
    if ($state) {
        foreach ($process in @((Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe), (Managed-Process $state.fallback_tunnel.tunnel_pid $state.fallback_tunnel.tunnel_started $tunnelExe), (Managed-Process $state.service_pid $state.service_started $voicePython))) {
            if ($process) { Stop-Process -Id $process.Id }
        }
    }
    Write-Output 'Stopped this tool''s bridge and tunnel processes. Worker configuration is unchanged; use deactivate for native voice.'
    exit 0
}
if ($Action -eq 'deactivate') {
    if (-not $SupervisorAction) { [IO.File]::WriteAllText($pausePath, 'Manual deactivation', $utf8) }
    # Removing both bridge settings returns new sessions to native Gemini audio.
    foreach ($name in @('VOICE_BRIDGE_URL', 'VOICE_BRIDGE_TOKEN', 'CHARACTER_SYSTEM_INSTRUCTION', 'VOICE_BRIDGE_TRANSPORT')) {
        Run-Wrangler @('secret', 'delete', $name, '--force')
    }
    if (Test-Path -LiteralPath $activationPath) { Remove-Item -LiteralPath $activationPath }
    Write-Output 'New sessions use the default personality and native Gemini voice.'
    exit 0
}
$tunnelConfiguration = Get-VoiceTunnelConfiguration $projectRoot
$tunnelMetricsPort = if ($state) { Get-VoiceTunnelMetricsPort $state } else { $tunnelConfiguration.metrics_port }
if ($Action -eq 'cleanup-tunnel') {
    if ($state) { $Port = $state.port; Remove-IdleFallbackTunnel $state }
    exit 0
}
if ($Action -eq 'activate') {
    if (-not $state -or -not (Managed-Process $state.service_pid $state.service_started $voicePython) -or -not (Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe)) { throw 'Start the bridge first.' }
    $health = Bridge-Health $state
    if (-not $health -or -not $health.ready) { throw 'Bridge is not ready.' }
    if (-not (Test-VoiceTunnelState $state $tunnelConfiguration)) { throw 'The running tunnel does not match the selected private configuration.' }
    if (-not (Test-VoiceTunnelReady $tunnelConfiguration -Public -ExpectedPipeline $health.pipeline -MetricsPort $tunnelMetricsPort)) { throw 'Selected tunnel route is not healthy; Worker configuration is unchanged.' }
    if (-not $Personality) { throw 'Supply -Personality with the private runtime instruction file.' }
    $instruction = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $Personality).Path)
    if ([string]::IsNullOrWhiteSpace($instruction) -or $utf8.GetByteCount($instruction) -gt 5000 -or $instruction -match '[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]') { throw 'Personality must be nonempty, valid text within 5000 UTF-8 bytes.' }
    $secret = [IO.File]::ReadAllText($tokenPath).Trim()
    if ($secret -cnotmatch '^[0-9a-f]{64}$') { throw 'Bridge token file is invalid.' }
    $values = @{VOICE_BRIDGE_TOKEN=$secret; CHARACTER_SYSTEM_INSTRUCTION=$instruction; VOICE_BRIDGE_TRANSPORT='public'}
    if ($tunnelConfiguration.mode -eq 'vpc') { $values.VOICE_BRIDGE_TRANSPORT='vpc' }
    else { $values.VOICE_BRIDGE_URL=$state.origin }
    $bulkFile = Join-Path $projectRoot ('private\voice-bridge-activation-' + [guid]::NewGuid().ToString('N') + '.json')
    try {
        [IO.File]::WriteAllText($bulkFile, ($values | ConvertTo-Json -Compress), $utf8)
        Run-Wrangler @('secret', 'bulk', $bulkFile)
    } finally {
        if (Test-Path -LiteralPath $bulkFile) { Remove-Item -LiteralPath $bulkFile }
    }
    $receipt = @{origin=$state.origin; tunnel_mode=$tunnelConfiguration.mode; personality_sha256=(Get-FileHash -Algorithm SHA256 -LiteralPath $Personality).Hash; activated_utc=(Get-Date).ToUniversalTime().ToString('o')}
    [IO.File]::WriteAllText($activationPath, ($receipt | ConvertTo-Json), $utf8)
    # Keep the previous connector through the full post-activation voice check.
    # Explicit cleanup, or the resumed supervisor once idle, retires it later.
    if (-not $SupervisorAction -and (Test-Path -LiteralPath $pausePath)) { Remove-Item -LiteralPath $pausePath }
    Write-Output 'New robot sessions now use the private character and local cloned voice.'
    exit 0
}

if (-not $Profile) { throw 'Supply -Profile with the private XTTS voice profile.' }
$profilePath = (Resolve-Path -LiteralPath $Profile).Path
if (-not (Test-Path -LiteralPath $voicePython)) { throw 'Install the character voice runtime first.' }
$service = $null
$tunnel = $null
$origin = ''
$serviceReady = $false
$replaceTunnel = $Action -eq 'restart-tunnel'
$oldTunnel = $null
$oldTunnelState = $null
$wasPaused = Test-Path -LiteralPath $pausePath
if ($state) {
    $service = Managed-Process $state.service_pid $state.service_started $voicePython
    $tunnel = Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe
    if ($service -or $tunnel) {
        if ($state.port -ne $Port) { throw 'A managed component is running on another port; stop it before changing ports.' }
        $serviceReady = [bool]($service -and (Bridge-Health $state).ready)
        if ($tunnel) {
            if ($replaceTunnel) {
                if (-not $serviceReady) { throw 'Restore the local voice service before staging a tunnel changeover.' }
                if ($fallbackTunnelRecord -and (Managed-Process $fallbackTunnelRecord.tunnel_pid $fallbackTunnelRecord.tunnel_started $tunnelExe)) { throw 'Finish or clean up the previous tunnel changeover before starting another.' }
                $oldTunnel = $tunnel
                $oldTunnelState = @{tunnel_pid=$state.tunnel_pid; tunnel_started=$state.tunnel_started; origin=$state.origin;
                    tunnel_mode=$(if ($state.tunnel_mode) {$state.tunnel_mode} else {'quick'}); tunnel_metrics_port=(Get-VoiceTunnelMetricsPort $state)}
                $tunnelMetricsPort = if ($oldTunnelState.tunnel_metrics_port -eq 8790) { 8791 } else { 8790 }
                $tunnel = $null
            } else {
                if (-not (Test-VoiceTunnelState $state $tunnelConfiguration)) { throw 'The running tunnel differs from private configuration; use restart-tunnel for an explicit changeover.' }
                $origin = $state.origin
            }
        }
        if ($serviceReady -and $tunnel -and (Test-VoiceTunnelReady $tunnelConfiguration -Public -ExpectedPipeline (Bridge-Health $state).pipeline -MetricsPort $tunnelMetricsPort)) {
            if (-not $SupervisorAction -and (Test-Path -LiteralPath $pausePath)) { Remove-Item -LiteralPath $pausePath }
            Write-Output "Bridge already running at $($state.origin)"; exit 0
        }
    }
}
if ($Port -lt 1024 -or $Port -gt 65535) { throw 'Use an unprivileged TCP port.' }
if ($tunnelConfiguration.mode -eq 'vpc' -and $Port -ne 8789) { throw 'The VPC service is pinned to loopback port 8789.' }
$plan = Get-VoiceBridgeRepairPlan ([bool]$service) $serviceReady ([bool]$tunnel)
if ($tunnelConfiguration.mode -eq 'quick' -and $plan.start_tunnel -and (Test-Path -LiteralPath $startFailurePath)) {
    $failure = Get-Content -LiteralPath $startFailurePath -Raw | ConvertFrom-Json
    $cooldown = Get-VoiceBridgeCooldownUntil $failure (Get-Date).ToUniversalTime()
    if ($cooldown -gt (Get-Date).ToUniversalTime()) { throw 'Quick tunnel provisioning is in this tool''s five-minute retry cooldown.' }
}
if (-not (Test-Path -LiteralPath $tunnelExe)) {
    Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/cloudflare/cloudflared/releases/download/2026.12.0/cloudflared-windows-amd64.exe' -OutFile $tunnelExe
}
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $tunnelExe).Hash -ne 'd0e5ea55d46d0d28e5b55029f5a960b08751594634eb75e43652aeeb0082bcba') { throw 'Pinned cloudflared checksum mismatch.' }
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $tokenPath) | Out-Null
if (-not (Test-Path -LiteralPath $tokenPath)) {
    $bytes = New-Object byte[] 32
    $random = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $random.GetBytes($bytes) } finally { $random.Dispose() }
    [IO.File]::WriteAllText($tokenPath, ([BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()), $utf8)
}
if ([IO.File]::ReadAllText($tokenPath).Trim() -cnotmatch '^[0-9a-f]{64}$') { throw 'Bridge token file is invalid.' }
$createdTunnel = $false
$stage = 'service'
try {
    if ($replaceTunnel -and -not $SupervisorAction) { [IO.File]::WriteAllText($pausePath, 'Manual tunnel changeover', $utf8) }
    if ($plan.stop_service) { Stop-Process -Id $service.Id; $service.WaitForExit(5000) | Out-Null; $service=$null }
    if ($plan.start_service) {
        if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) { throw 'The selected local port is already in use.' }
        $serviceArgs = @('-u', ('"' + $bridgeScript + '"'), '--profile', ('"' + $profilePath + '"'), '--token-file', ('"' + $tokenPath + '"'), '--host', '127.0.0.1', '--port', "$Port")
        $service = Start-Process -FilePath $voicePython -ArgumentList ($serviceArgs -join ' ') -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $runtime 'service.stdout.log') -RedirectStandardError (Join-Path $runtime 'service.stderr.log')
        if (-not $oldTunnel) { Save-BridgeState $service $tunnel $origin }
        $startupClock = [Diagnostics.Stopwatch]::StartNew()
        do {
            Start-Sleep -Milliseconds 500
            $health = Bridge-Health ([pscustomobject]@{port=$Port})
            $service.Refresh()
            $startupDecision = Get-VoiceBridgeStartupDecision $service.HasExited ([bool]($health -and $health.ready)) $startupClock.Elapsed.TotalSeconds
            if ($startupDecision -eq 'exited') { throw 'Bridge exited during startup; inspect the local service log.' }
        } until ($startupDecision -ne 'waiting')
        $startupClock.Stop()
        if ($startupDecision -ne 'ready') { throw 'Bridge did not become ready within 300 seconds; inspect the local startup phase log.' }
        $serviceReady = $true
    }
    if (-not $oldTunnel) { Save-BridgeState $service $tunnel $origin }
    if ($plan.start_tunnel) {
        $stage = 'tunnel'
        $tunnelLog = Join-Path $runtime "tunnel-$tunnelMetricsPort.stderr.log"
        $tunnelArguments = Get-VoiceTunnelArguments $tunnelConfiguration $Port -MetricsPort $tunnelMetricsPort
        $quotedTunnelArguments = ($tunnelArguments | ForEach-Object { '"' + $_ + '"' }) -join ' '
        # A pre-existing TUNNEL_TOKEN environment variable must not override the
        # explicitly selected token file. Never place the token itself in argv.
        $inheritedTunnelToken = $env:TUNNEL_TOKEN
        try {
            $env:TUNNEL_TOKEN = $null
            $tunnel = Start-Process -FilePath $tunnelExe -ArgumentList $quotedTunnelArguments -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $runtime "tunnel-$tunnelMetricsPort.stdout.log") -RedirectStandardError $tunnelLog
        } finally { $env:TUNNEL_TOKEN = $inheritedTunnelToken; $inheritedTunnelToken = $null }
        $createdTunnel = $true
        $deadline = (Get-Date).AddSeconds(40)
        if ($tunnelConfiguration.mode -in @('named','vpc')) {
            $origin = $tunnelConfiguration.origin
        } else {
            $origin = ''
            do {
                Start-Sleep -Milliseconds 500
                $log = Get-Content -LiteralPath $tunnelLog -Raw -ErrorAction SilentlyContinue
                if ($log -match 'https://[a-z0-9-]+\.trycloudflare\.com') { $origin = $Matches[0] }
                $tunnel.Refresh()
                if ($tunnel.HasExited) { throw 'Tunnel exited during startup; inspect its local log.' }
            } until ($origin -or (Get-Date) -ge $deadline)
            if (-not $origin) { throw 'Tunnel did not return a public origin.' }
        }
    }
    if ($tunnelConfiguration.mode -in @('named','vpc')) {
        $deadline = (Get-Date).AddSeconds(60)
        do {
            $tunnel.Refresh()
            if ($tunnel.HasExited) { throw 'Managed tunnel exited during startup; Worker configuration is unchanged.' }
            $publicReady = Test-VoiceTunnelReady $tunnelConfiguration -Public -ExpectedPipeline (Bridge-Health ([pscustomobject]@{port=$Port})).pipeline -MetricsPort $tunnelMetricsPort
            if (-not $publicReady) { Start-Sleep -Milliseconds 500 }
        } until ($publicReady -or (Get-Date) -ge $deadline)
        if (-not $publicReady) { throw 'Selected tunnel route did not become healthy; Worker configuration is unchanged.' }
    }
    if ($oldTunnel) { $fallbackTunnelRecord = $oldTunnelState }
    Save-BridgeState $service $tunnel $origin
    if (Test-Path -LiteralPath $startFailurePath) { Remove-Item -LiteralPath $startFailurePath }
    if (-not $SupervisorAction -and -not $replaceTunnel -and (Test-Path -LiteralPath $pausePath)) { Remove-Item -LiteralPath $pausePath }
    Write-Output "Voice bridge ready at $origin. Use activate to point new robot sessions here."
    if ($replaceTunnel) { Write-Output 'Candidate is staged; supervision remains paused until explicit activation. The previous tunnel remains running.' }
} catch {
    if ($createdTunnel) {
        if ($tunnel -and -not $tunnel.HasExited) { Stop-Process -Id $tunnel.Id }
        $tunnel=$null; $origin=''
    }
    if ($service -and -not $serviceReady) {
        if (-not $service.HasExited) { Stop-Process -Id $service.Id }
        $service=$null
    }
    if ($oldTunnel) {
        $fallbackTunnelRecord = $null
        Save-BridgeState $service $oldTunnel $oldTunnelState.origin $oldTunnelState.tunnel_mode $oldTunnelState.tunnel_metrics_port
        if (-not $SupervisorAction -and -not $wasPaused -and (Test-Path -LiteralPath $pausePath)) { Remove-Item -LiteralPath $pausePath }
    } else { Save-BridgeState $service $tunnel $origin }
    if ($tunnelConfiguration.mode -eq 'quick' -and $stage -eq 'tunnel' -and $tunnelLog -and (Test-Path -LiteralPath $tunnelLog)) {
        $failureLog = Get-Content -LiteralPath $tunnelLog -Raw
        if ($failureLog -match 'quick tunnel provisioning failed with status 429') {
            # Our retry policy, not a claim about the provider's reset time.
            $failure = @{kind='tunnel_provisioning_429'; failed_utc=(Get-Date).ToUniversalTime().ToString('o'); next_attempt_utc=(Get-Date).ToUniversalTime().AddMinutes(5).ToString('o')}
            [IO.File]::WriteAllText($startFailurePath, ($failure | ConvertTo-Json), $utf8)
        }
    }
    throw
}
