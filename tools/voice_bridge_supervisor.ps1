param(
    [ValidateSet('install', 'run', 'status', 'uninstall', 'validate')][string]$Action = 'status',
    [string]$Profile,
    [string]$Personality,
    [int]$Port = 8789,
    [switch]$AdoptRunningPair
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\voice-bridge'
$configPath = Join-Path $runtime 'supervisor-config.json'
$statePath = Join-Path $runtime 'state.json'
$activationPath = Join-Path $runtime 'activation-state.json'
$pausePath = Join-Path $runtime 'supervisor-paused.flag'
$supervisorState = Join-Path $runtime 'supervisor-state.json'
$supervisorLog = Join-Path $runtime 'supervisor.log'
$startFailurePath = Join-Path $runtime 'start-failure.json'
$wrapper = Join-Path $PSScriptRoot 'voice_bridge.ps1'
$taskName = 'ESP32 Companion Voice Bridge'
$taskDescription = "ESP32 Companion voice supervisor managed by $projectRoot"
$shellExe = Join-Path $PSHOME 'powershell.exe'
$voicePython = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\voice-preview\.venv\Scripts\python.exe'
$tunnelExe = Join-Path $runtime 'cloudflared-2026.12.0.exe'
$utf8 = New-Object System.Text.UTF8Encoding($false)
. (Join-Path $PSScriptRoot 'voice_bridge_policy.ps1')
. (Join-Path $PSScriptRoot 'voice_tunnel_config.ps1')

function Read-Json([string]$Path) {
    if (Test-Path -LiteralPath $Path) { return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json }
    return $null
}
function Save-Json([string]$Path, $Value) {
    # Only paths in this tool's fixed runtime directory reach this helper.
    $temporary = $Path + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    [IO.File]::WriteAllText($temporary, ($Value | ConvertTo-Json -Depth 4), $utf8)
    Move-Item -LiteralPath $temporary -Destination $Path -Force
}
function Validate-Configuration([string]$ProfilePath, [string]$PersonalityPath, [int]$ListenPort) {
    if ($ListenPort -lt 1024 -or $ListenPort -gt 65535) { throw 'Use an unprivileged TCP port.' }
    $tunnelConfiguration = Get-VoiceTunnelConfiguration $projectRoot
    if ($tunnelConfiguration.mode -eq 'vpc' -and $ListenPort -ne 8789) { throw 'The VPC service is pinned to loopback port 8789.' }
    if ([string]::IsNullOrWhiteSpace($ProfilePath) -or [string]::IsNullOrWhiteSpace($PersonalityPath)) { throw 'Supply both Profile and Personality paths.' }
    $resolvedProfile = (Resolve-Path -LiteralPath $ProfilePath).Path
    $resolvedPersonality = (Resolve-Path -LiteralPath $PersonalityPath).Path
    if (-not (Test-Path -LiteralPath $resolvedProfile -PathType Leaf) -or -not (Test-Path -LiteralPath $resolvedPersonality -PathType Leaf)) { throw 'Character inputs must be files.' }
    $profileValue = Read-Json $resolvedProfile
    if ($profileValue.schema_version -ne 1 -or $profileValue.synthesis.engine -ne 'xtts_v2') { throw 'Expected a version 1 XTTS voice profile.' }
    $instruction = [IO.File]::ReadAllText($resolvedPersonality)
    if ([string]::IsNullOrWhiteSpace($instruction) -or $utf8.GetByteCount($instruction) -gt 5000 -or $instruction -match '[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]') { throw 'Personality must be valid text within 5000 UTF-8 bytes.' }
    if (-not (Test-Path -LiteralPath $voicePython -PathType Leaf)) { throw 'The isolated voice runtime is missing.' }
    return @{schema_version=1; workspace=$projectRoot; profile=$resolvedProfile; personality=$resolvedPersonality; port=$ListenPort}
}
function Managed-Process($IdValue, $StartValue, [string]$ExpectedPath) {
    if (-not $IdValue -or -not $StartValue) { return $null }
    $process = Get-Process -Id $IdValue -ErrorAction SilentlyContinue
    if ($process -and $process.Path -eq $ExpectedPath -and $process.StartTime.ToUniversalTime().ToString('o') -eq $StartValue) { return $process }
    return $null
}
function Inspect-Pair([int]$ListenPort) {
    $tunnelConfiguration = Get-VoiceTunnelConfiguration $projectRoot
    $state = Read-Json $statePath
    if (-not $state -or $state.port -ne $ListenPort) {
        return @{healthy=$false; processes_running=$false; state=$null; tunnel_mode=$tunnelConfiguration.mode}
    }
    $service = Managed-Process $state.service_pid $state.service_started $voicePython
    $tunnel = Managed-Process $state.tunnel_pid $state.tunnel_started $tunnelExe
    $health = $null
    if ($service) {
        try { $health = Invoke-RestMethod -Uri "http://127.0.0.1:$ListenPort/health" -TimeoutSec 3 } catch { }
    }
    $validOrigin = Test-VoiceTunnelState $state $tunnelConfiguration
    $connectorReady = $tunnel -and $validOrigin -and (Test-VoiceTunnelReady $tunnelConfiguration -MetricsPort (Get-VoiceTunnelMetricsPort $state))
    $idle = $health -and ($health.active_sessions -is [int] -or $health.active_sessions -is [long]) -and $health.active_sessions -eq 0
    return @{healthy=[bool]($service -and $tunnel -and $validOrigin -and $connectorReady -and $health -and $health.ready); idle=[bool]$idle; processes_running=[bool]($service -and $tunnel); state=$state; tunnel_mode=$tunnelConfiguration.mode}
}
function Record-Activation($State, [string]$PersonalityPath) {
    $mode = if ($State.tunnel_mode) { $State.tunnel_mode } else { 'quick' }
    Save-Json $activationPath @{origin=$State.origin; tunnel_mode=$mode; personality_sha256=(Get-FileHash -Algorithm SHA256 -LiteralPath $PersonalityPath).Hash; activated_utc=(Get-Date).ToUniversalTime().ToString('o')}
}
function Activation-Matches($State, [string]$PersonalityPath) {
    $receipt = Read-Json $activationPath
    $stateMode = if ($State.tunnel_mode) { $State.tunnel_mode } else { 'quick' }
    $receiptMode = if ($receipt.tunnel_mode) { $receipt.tunnel_mode } else { 'quick' }
    return [bool]($receipt -and $receiptMode -ceq $stateMode -and $receipt.origin -eq $State.origin -and $receipt.personality_sha256 -eq (Get-FileHash -Algorithm SHA256 -LiteralPath $PersonalityPath).Hash)
}
function Supervisor-Event([string]$Message) {
    $entry = (Get-Date).ToUniversalTime().ToString('o') + ' ' + $Message
    [IO.File]::AppendAllText($supervisorLog, $entry + [Environment]::NewLine, $utf8)
    Write-Output $entry
}
function Publish-State([string]$Status, [string]$Origin = '') {
    Save-Json $supervisorState @{status=$Status; updated_utc=(Get-Date).ToUniversalTime().ToString('o'); supervisor_pid=$PID; origin=$Origin}
}
function Test-PauseRequiresStop {
    # A staged connector change pauses activation, but both connectors and the
    # GPU service must survive until explicit activation. A normal manual stop
    # still wins over an in-flight supervisor repair.
    if (-not (Test-Path -LiteralPath $pausePath)) { return $false }
    return (Get-Content -LiteralPath $pausePath -Raw) -cne 'Manual tunnel changeover'
}
function Invoke-Bridge([string]$Operation, $Configuration) {
    $arguments = @('-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', $wrapper, '-Action', $Operation, '-SupervisorAction')
    if ($Operation -eq 'start') { $arguments += @('-Profile', $Configuration.profile, '-Port', [string]$Configuration.port) }
    if ($Operation -eq 'activate') { $arguments += @('-Personality', $Configuration.personality) }
    $operationId = [guid]::NewGuid().ToString('N')
    $stdoutPath = Join-Path $runtime ('operation-' + $operationId + '.stdout.log')
    $stderrPath = Join-Path $runtime ('operation-' + $operationId + '.stderr.log')
    $operationProcess = $null
    try {
        # A captured native pipeline can wait for inherited pipe handles held
        # by the resident Python/tunnel children after the wrapper has exited.
        # Start-Process -Wait also waits for descendants. Wait for only this
        # wrapper PID; the timed overload does not await redirected-output EOF.
        $quotedArguments = ($arguments | ForEach-Object { '"' + $_ + '"' }) -join ' '
        $operationProcess = Start-Process -FilePath $shellExe -ArgumentList $quotedArguments -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath
        # Pin the process handle before a short-lived wrapper can disappear;
        # Windows PowerShell otherwise may return an empty ExitCode.
        $null = $operationProcess.Handle
        while (-not $operationProcess.WaitForExit(1000)) { }
        $operationExit = $operationProcess.ExitCode
    } finally {
        if ($operationProcess) { $operationProcess.Dispose() }
        # Native CLI errors can include private configuration. Never copy them
        # to supervisor events; discard these per-operation local files.
        Remove-Item -LiteralPath $stdoutPath,$stderrPath -Force -ErrorAction SilentlyContinue
    }
    if ($operationExit -ne 0) { throw "Bridge operation failed: $Operation (exit $operationExit)." }
}
function Existing-Task {
    $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($task -and $task.Description -ne $taskDescription) { throw 'A different task already uses the requested task name.' }
    return $task
}

if ($Action -eq 'validate') {
    $configuration = Validate-Configuration $Profile $Personality $Port
    [pscustomobject]@{valid=$true; port=$configuration.port; task=$taskName; logon='current interactive user'; run_level='limited'} | ConvertTo-Json
    exit 0
}
if ($Action -eq 'status') {
    $task = Existing-Task
    [pscustomobject]@{installed=[bool]$task; task_state=$(if ($task) { [string]$task.State } else { 'absent' }); paused=(Test-Path -LiteralPath $pausePath); supervisor=(Read-Json $supervisorState)} | ConvertTo-Json -Depth 4
    exit 0
}
New-Item -ItemType Directory -Force -Path $runtime | Out-Null
if ($Action -eq 'uninstall') {
    [IO.File]::WriteAllText($pausePath, 'Startup supervision disabled', $utf8)
    $task = Existing-Task
    if ($task) {
        Stop-ScheduledTask -TaskName $taskName
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    }
    Write-Output 'Removed logon supervision. Worker configuration is unchanged.'
    exit 0
}
if ($Action -eq 'install') {
    $configuration = Validate-Configuration $Profile $Personality $Port
    $existing = Existing-Task
    if ($existing -and $existing.State -eq 'Running') { throw 'The supervisor is already running; stop its task before changing its configuration.' }
    if ($AdoptRunningPair) {
        $pair = Inspect-Pair $configuration.port
        if (-not $pair.healthy) { throw 'Adoption requires an existing healthy pair on the configured port.' }
        # Explicit adoption means the caller already verified this origin was
        # activated. No Cloudflare deployment occurs while adopting it.
        Record-Activation $pair.state $configuration.personality
    }
    Save-Json $configPath $configuration
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
    $trigger.Delay = 'PT20S'
    $taskAction = New-ScheduledTaskAction -Execute $shellExe -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $PSCommandPath + '" -Action run') -WorkingDirectory $projectRoot
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $taskName -Description $taskDescription -Action $taskAction -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    if (Test-Path -LiteralPath $pausePath) { Remove-Item -LiteralPath $pausePath }
    Write-Output "Installed current-user logon task '$taskName'. Start it with Start-ScheduledTask -TaskName '$taskName'."
    exit 0
}

$stored = Read-Json $configPath
if (-not $stored -or $stored.schema_version -ne 1 -or $stored.workspace -ne $projectRoot) { throw 'Install this workspace supervisor before running it.' }
$configuration = Validate-Configuration $stored.profile $stored.personality $stored.port
$supervisorMutex = New-Object Threading.Mutex($false, 'Local\ESP32_Companion_VoiceBridgeSupervisor')
$ownsMutex = $false
try {
    try { $ownsMutex = $supervisorMutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $ownsMutex = $true }
    if (-not $ownsMutex) { Write-Output 'This user session already has a voice supervisor.'; exit 0 }
    Supervisor-Event 'supervisor_started'
    $retrySeconds = 5
    $nextAttempt = [datetime]::MinValue
    $healthFailures = 0
    $lastStatus = ''
    while ($true) {
        if (Test-Path -LiteralPath $pausePath) {
            if ($lastStatus -ne 'paused') { Publish-State 'paused'; Supervisor-Event 'supervision_paused'; $lastStatus = 'paused' }
            Start-Sleep -Seconds 5
            continue
        }
        try {
            $pair = Inspect-Pair $configuration.port
            if ($pair.healthy -and (Activation-Matches $pair.state $configuration.personality)) {
                if ($pair.state.fallback_tunnel -and $pair.idle) { Invoke-Bridge 'cleanup-tunnel' $configuration }
                if ($lastStatus -ne 'healthy') { Publish-State 'healthy' $pair.state.origin; Supervisor-Event 'healthy_pair_adopted'; $lastStatus = 'healthy' }
                $healthFailures = 0
                $retrySeconds = 5
                Start-Sleep -Seconds 5
                continue
            }
            $cooldown = if ($pair.tunnel_mode -eq 'quick') { Get-VoiceBridgeCooldownUntil (Read-Json $startFailurePath) (Get-Date).ToUniversalTime() } else { [datetime]::MinValue }
            if ($cooldown -gt (Get-Date).ToUniversalTime()) {
                if ($lastStatus -ne 'cooldown') { Publish-State 'cooldown'; Supervisor-Event 'tunnel_provisioning_429 five_minute_local_cooldown'; $lastStatus='cooldown' }
                Start-Sleep -Seconds 5
                continue
            }
            if ((Get-Date).ToUniversalTime() -lt $nextAttempt) { Start-Sleep -Seconds 5; continue }
            if (-not $pair.healthy -and $pair.processes_running) {
                $healthFailures++
                if ($healthFailures -lt 3) { Start-Sleep -Seconds 5; continue }
            }
            Publish-State 'recovering'
            $lastStatus = 'recovering'
            if (-not $pair.healthy) {
                Supervisor-Event 'repairing_missing_or_unhealthy_component'
                # Respect a manual stop/deactivate that raced the health check.
                if (Test-Path -LiteralPath $pausePath) { continue }
                Invoke-Bridge 'start' $configuration
                if (Test-Path -LiteralPath $pausePath) {
                    if (Test-PauseRequiresStop) { Invoke-Bridge 'stop' $configuration }
                    continue
                }
                $pair = Inspect-Pair $configuration.port
                if (-not $pair.healthy) { throw 'The restarted pair is not healthy.' }
            }
            if (Test-Path -LiteralPath $pausePath) { continue }
            Invoke-Bridge 'activate' $configuration
            Supervisor-Event 'origin_activated'
            $retrySeconds = 5
            $healthFailures = 0
            $nextAttempt = [datetime]::MinValue
        } catch {
            if (Test-Path -LiteralPath $pausePath) {
                if (Test-PauseRequiresStop) { Invoke-Bridge 'stop' $configuration }
                continue
            }
            # Do not copy native CLI errors, which can include credentials.
            Publish-State 'retrying'
            $lastStatus = 'retrying'
            Supervisor-Event "recovery_failed retry_seconds=$retrySeconds"
            $nextAttempt = (Get-Date).ToUniversalTime().AddSeconds($retrySeconds)
            $retrySeconds = [Math]::Min(60, $retrySeconds * 2)
        }
        Start-Sleep -Seconds 5
    }
} finally {
    if ($ownsMutex) { $supervisorMutex.ReleaseMutex() }
    $supervisorMutex.Dispose()
}
