param(
    [ValidateSet('start', 'status', 'stop', 'activate', 'deactivate')][string]$Action = 'status',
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
function Save-BridgeState($ServiceProcess, $TunnelProcess, [string]$Origin) {
    $value = @{port=$Port; origin=$Origin; service_pid=0; service_started=''; tunnel_pid=0; tunnel_started=''}
    if ($ServiceProcess) { $value.service_pid=$ServiceProcess.Id; $value.service_started=$ServiceProcess.StartTime.ToUniversalTime().ToString('o') }
    if ($TunnelProcess) { $value.tunnel_pid=$TunnelProcess.Id; $value.tunnel_started=$TunnelProcess.StartTime.ToUniversalTime().ToString('o') }
    $temporary = $statePath + '.tmp'
    [IO.File]::WriteAllText($temporary, ($value | ConvertTo-Json), $utf8)
    Move-Item -LiteralPath $temporary -Destination $statePath -Force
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
if ($Action -eq 'status') {
    if (-not $state) { Write-Output 'Voice bridge has not been started with this tool.'; exit 0 }
    $service = Managed-Process $state.service_pid $state.service_started $voicePython
    $tunnel = Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe
    [pscustomobject]@{service_running=[bool]$service; tunnel_running=[bool]$tunnel; origin=$state.origin; health=(Bridge-Health $state)} | ConvertTo-Json -Depth 5
    exit 0
}
if ($Action -eq 'stop') {
    if (-not $SupervisorAction) { [IO.File]::WriteAllText($pausePath, 'Manual stop', $utf8) }
    if ($state) {
        foreach ($process in @((Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe), (Managed-Process $state.service_pid $state.service_started $voicePython))) {
            if ($process) { Stop-Process -Id $process.Id }
        }
    }
    Write-Output 'Stopped this tool''s bridge and tunnel processes. Worker configuration is unchanged; use deactivate for native voice.'
    exit 0
}
if ($Action -eq 'deactivate') {
    if (-not $SupervisorAction) { [IO.File]::WriteAllText($pausePath, 'Manual deactivation', $utf8) }
    # Removing both bridge settings returns new sessions to native Gemini audio.
    foreach ($name in @('VOICE_BRIDGE_URL', 'VOICE_BRIDGE_TOKEN', 'CHARACTER_SYSTEM_INSTRUCTION')) {
        Run-Wrangler @('secret', 'delete', $name, '--force')
    }
    if (Test-Path -LiteralPath $activationPath) { Remove-Item -LiteralPath $activationPath }
    Write-Output 'New sessions use the default personality and native Gemini voice.'
    exit 0
}
if ($Action -eq 'activate') {
    if (-not $state -or -not (Managed-Process $state.service_pid $state.service_started $voicePython) -or -not (Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe)) { throw 'Start the bridge first.' }
    $health = Bridge-Health $state
    if (-not $health -or -not $health.ready) { throw 'Bridge is not ready.' }
    if (-not $Personality) { throw 'Supply -Personality with the private runtime instruction file.' }
    $instruction = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $Personality).Path)
    if ([string]::IsNullOrWhiteSpace($instruction) -or $utf8.GetByteCount($instruction) -gt 5000 -or $instruction -match '[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]') { throw 'Personality must be nonempty, valid text within 5000 UTF-8 bytes.' }
    $secret = [IO.File]::ReadAllText($tokenPath).Trim()
    if ($secret -cnotmatch '^[0-9a-f]{64}$') { throw 'Bridge token file is invalid.' }
    $values = @{VOICE_BRIDGE_URL=$state.origin; VOICE_BRIDGE_TOKEN=$secret; CHARACTER_SYSTEM_INSTRUCTION=$instruction}
    $bulkFile = Join-Path $projectRoot ('private\voice-bridge-activation-' + [guid]::NewGuid().ToString('N') + '.json')
    try {
        [IO.File]::WriteAllText($bulkFile, ($values | ConvertTo-Json -Compress), $utf8)
        Run-Wrangler @('secret', 'bulk', $bulkFile)
    } finally {
        if (Test-Path -LiteralPath $bulkFile) { Remove-Item -LiteralPath $bulkFile }
    }
    $receipt = @{origin=$state.origin; personality_sha256=(Get-FileHash -Algorithm SHA256 -LiteralPath $Personality).Hash; activated_utc=(Get-Date).ToUniversalTime().ToString('o')}
    [IO.File]::WriteAllText($activationPath, ($receipt | ConvertTo-Json), $utf8)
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
if ($state) {
    $service = Managed-Process $state.service_pid $state.service_started $voicePython
    $tunnel = Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe
    if ($service -or $tunnel) {
        if ($state.port -ne $Port) { throw 'A managed component is running on another port; stop it before changing ports.' }
        $serviceReady = [bool]($service -and (Bridge-Health $state).ready)
        if ($tunnel) {
            if ($state.origin -notmatch '^https://[a-z0-9-]+\.trycloudflare\.com$') { throw 'The managed tunnel has no valid recorded origin.' }
            $origin = $state.origin
        }
        if ($serviceReady -and $tunnel) {
            if (-not $SupervisorAction -and (Test-Path -LiteralPath $pausePath)) { Remove-Item -LiteralPath $pausePath }
            Write-Output "Bridge already running at $($state.origin)"; exit 0
        }
    }
}
if ($Port -lt 1024 -or $Port -gt 65535) { throw 'Use an unprivileged TCP port.' }
$plan = Get-VoiceBridgeRepairPlan ([bool]$service) $serviceReady ([bool]$tunnel)
if ($plan.start_tunnel -and (Test-Path -LiteralPath $startFailurePath)) {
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
    if ($plan.stop_service) { Stop-Process -Id $service.Id; $service.WaitForExit(5000) | Out-Null; $service=$null }
    if ($plan.start_service) {
        if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) { throw 'The selected local port is already in use.' }
        $serviceArgs = @('"' + $bridgeScript + '"', '--profile', '"' + $profilePath + '"', '--token-file', '"' + $tokenPath + '"', '--host', '127.0.0.1', '--port', "$Port")
        $service = Start-Process -FilePath $voicePython -ArgumentList ($serviceArgs -join ' ') -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $runtime 'service.stdout.log') -RedirectStandardError (Join-Path $runtime 'service.stderr.log')
        Save-BridgeState $service $tunnel $origin
        $deadline = (Get-Date).AddSeconds(90)
        do {
            Start-Sleep -Milliseconds 500
            $health = Bridge-Health ([pscustomobject]@{port=$Port})
            $service.Refresh()
            if ($service.HasExited) { throw 'Bridge exited during startup; inspect the local service log.' }
        } until (($health -and $health.ready) -or (Get-Date) -ge $deadline)
        if (-not $health -or -not $health.ready) { throw 'Bridge did not become ready within 90 seconds.' }
        $serviceReady = $true
    }
    Save-BridgeState $service $tunnel $origin
    if ($plan.start_tunnel) {
        $stage = 'tunnel'
        $tunnelLog = Join-Path $runtime 'tunnel.stderr.log'
        $tunnel = Start-Process -FilePath $tunnelExe -ArgumentList @('tunnel', '--url', "http://127.0.0.1:$Port", '--no-autoupdate', '--metrics', '127.0.0.1:8790') -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $runtime 'tunnel.stdout.log') -RedirectStandardError $tunnelLog
        $createdTunnel = $true
        $deadline = (Get-Date).AddSeconds(40)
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
    Save-BridgeState $service $tunnel $origin
    if (Test-Path -LiteralPath $startFailurePath) { Remove-Item -LiteralPath $startFailurePath }
    if (-not $SupervisorAction -and (Test-Path -LiteralPath $pausePath)) { Remove-Item -LiteralPath $pausePath }
    Write-Output "Voice bridge ready at $origin. Use activate to point new robot sessions here."
} catch {
    if ($createdTunnel) {
        if ($tunnel -and -not $tunnel.HasExited) { Stop-Process -Id $tunnel.Id }
        $tunnel=$null; $origin=''
    }
    if ($service -and -not $serviceReady) {
        if (-not $service.HasExited) { Stop-Process -Id $service.Id }
        $service=$null
    }
    Save-BridgeState $service $tunnel $origin
    if ($stage -eq 'tunnel' -and $tunnelLog -and (Test-Path -LiteralPath $tunnelLog)) {
        $failureLog = Get-Content -LiteralPath $tunnelLog -Raw
        if ($failureLog -match 'quick tunnel provisioning failed with status 429') {
            # Our retry policy, not a claim about the provider's reset time.
            $failure = @{kind='tunnel_provisioning_429'; failed_utc=(Get-Date).ToUniversalTime().ToString('o'); next_attempt_utc=(Get-Date).ToUniversalTime().AddMinutes(5).ToString('o')}
            [IO.File]::WriteAllText($startFailurePath, ($failure | ConvertTo-Json), $utf8)
        }
    }
    throw
}
