# Shared Quick, named-public and VPC tunnel configuration/readiness checks. Dot-sourcing
# defines helpers only; it never reads credentials or starts a process.
function Test-VoiceTunnelOrigin([string]$Origin, [string]$Mode) {
    if ($Mode -eq 'quick') { return $Origin -cmatch '^https://[a-z0-9-]+\.trycloudflare\.com$' }
    if ($Mode -eq 'vpc') { return $Origin -ceq 'https://esp32-companion-control.stiener.workers.dev' }
    if ($Mode -ne 'named' -or $Origin.Length -gt 253) { return $false }
    # A remotely managed tunnel must use its explicitly configured public DNS
    # hostname. Never accept paths, credentials, ports, IP literals or local names.
    if ($Origin -cnotmatch '^https://(?<host>[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+)$') { return $false }
    $hostName = $Matches.host
    $ip = $null
    if ([Net.IPAddress]::TryParse($hostName, [ref]$ip)) { return $false }
    if ($hostName -match '\.(localhost|local|internal|invalid|test|trycloudflare\.com|cfargotunnel\.com|workers\.dev)$') { return $false }
    return -not ($hostName.Split('.') | Where-Object { $_.Length -gt 63 })
}

function Test-VoiceTunnelTokenFileMetadata($Item) {
    # Dropbox/OneDrive hydrated files can carry ReparsePoint without being a
    # filesystem link. Reject link destinations, not the cloud-file marker.
    if (-not $Item -or $Item.PSIsContainer -or $Item.Length -gt 8192 -or
        -not [string]::IsNullOrWhiteSpace([string]$Item.LinkType)) { return $false }
    $targets = @($Item.Target | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })
    return $targets.Count -eq 0
}

function Get-VoiceTunnelConfiguration([string]$WorkspaceRoot) {
    $privateRoot = Join-Path $WorkspaceRoot 'private'
    $configurationPath = Join-Path $privateRoot 'voice-tunnel.json'
    if (-not (Test-Path -LiteralPath $configurationPath)) {
        return @{mode='quick'; origin=''; token_file=''; health_token_file=''; metrics_port=8790}
    }
    try {
        $configurationFile = Get-Item -LiteralPath $configurationPath
        if ($configurationFile.Length -gt 4096 -or $configurationFile.PSIsContainer) { throw 'invalid' }
        $value = [IO.File]::ReadAllText($configurationPath) | ConvertFrom-Json
        $fields = @($value.PSObject.Properties.Name | Sort-Object)
        $expectedFields = if ($value.mode -ceq 'vpc') { 'mode,schema_version,token_file,worker_origin' } else { 'mode,origin,schema_version,token_file' }
        $origin = if ($value.mode -ceq 'vpc') { $value.worker_origin } else { $value.origin }
        if (($fields -join ',') -ne $expectedFields -or
            -not ($value.schema_version -is [int] -or $value.schema_version -is [long]) -or
            $value.schema_version -ne 1 -or $value.mode -cnotin @('named','vpc') -or
            -not ($origin -is [string]) -or -not (Test-VoiceTunnelOrigin $origin $value.mode) -or
            -not ($value.token_file -is [string]) -or $value.token_file -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$') { throw 'invalid' }
        $tokenFile = Join-Path $privateRoot $value.token_file
        $tokenItem = Get-Item -LiteralPath $tokenFile
        if (-not (Test-VoiceTunnelTokenFileMetadata $tokenItem)) { throw 'invalid' }
        # Validate a token without retaining it in returned configuration, argv,
        # state, logs, errors, or the supervisor's public settings.
        $tokenValue = [IO.File]::ReadAllText($tokenFile).Trim()
        if ($tokenValue.Length -lt 64 -or $tokenValue -cnotmatch '^[A-Za-z0-9_+/=-]+$') { throw 'invalid' }
        return @{mode=[string]$value.mode; origin=[string]$origin; token_file=[IO.Path]::GetFullPath($tokenFile);
            health_token_file=(Join-Path $privateRoot 'voice-bridge-token.txt'); metrics_port=8791}
    } catch {
        # ConvertFrom-Json and filesystem errors can contain private input.
        throw 'Invalid private voice-tunnel.json or named-tunnel token file.'
    } finally {
        $tokenValue = $null
    }
}

function Get-VoiceTunnelArguments($Configuration, [int]$Port, [int]$MetricsPort = 0) {
    if (-not $MetricsPort) { $MetricsPort = $Configuration.metrics_port }
    if ($MetricsPort -notin @(8790,8791)) { throw 'Invalid tunnel metrics port.' }
    if ($Configuration.mode -eq 'quick') {
        return @('tunnel', '--url', "http://127.0.0.1:$Port", '--no-autoupdate', '--metrics', "127.0.0.1:$MetricsPort")
    }
    if ($Configuration.mode -notin @('named','vpc') -or -not (Test-VoiceTunnelOrigin $Configuration.origin $Configuration.mode) -or
        [string]::IsNullOrWhiteSpace($Configuration.token_file)) { throw 'Invalid tunnel launch configuration.' }
    $arguments = @('tunnel', '--no-autoupdate', '--metrics', "127.0.0.1:$MetricsPort", '--loglevel', 'warn')
    if ($Configuration.mode -eq 'vpc') {
        if ($Port -ne 8789) { throw 'The VPC service is pinned to loopback port 8789.' }
        $arguments += @('--protocol','quic')
    }
    return $arguments + @('run', '--token-file', $Configuration.token_file)
}

function Get-VoiceTunnelMetricsPort($State) {
    if ($State.tunnel_metrics_port -in @(8790,8791)) { return [int]$State.tunnel_metrics_port }
    return 8790 # State written by the original Quick Tunnel manager.
}

function Test-VoiceTunnelState($State, $Configuration) {
    if (-not $State) { return $false }
    $recordedMode = if ($State.tunnel_mode) { [string]$State.tunnel_mode } else { 'quick' }
    return $recordedMode -eq $Configuration.mode -and
        (Test-VoiceTunnelOrigin ([string]$State.origin) $recordedMode) -and
        ($recordedMode -eq 'quick' -or $State.origin -ceq $Configuration.origin)
}

function Test-VoiceTunnelReady($Configuration, [switch]$Public, [string]$ExpectedPipeline = '', [int]$MetricsPort = 0) {
    if ($Configuration.mode -eq 'quick') { return $true }
    if ($Configuration.mode -notin @('named','vpc') -or -not (Test-VoiceTunnelOrigin $Configuration.origin $Configuration.mode)) { return $false }
    if (-not $MetricsPort) { $MetricsPort = $Configuration.metrics_port }
    if ($MetricsPort -notin @(8790,8791)) { return $false }
    try {
        $ready = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$MetricsPort/ready" -TimeoutSec 3 -MaximumRedirection 0
        if ($ready.StatusCode -ne 200) { return $false }
        if ($Public) {
            if ($Configuration.mode -eq 'vpc') {
                $probeToken = [IO.File]::ReadAllText($Configuration.health_token_file).Trim()
                if ($probeToken -cnotmatch '^[0-9a-f]{64}$') { return $false }
                $health = Invoke-RestMethod -Method Post -Uri ($Configuration.origin + '/admin/voice/ready') -TimeoutSec 5 -MaximumRedirection 0 -Headers @{Authorization=('Bearer ' + $probeToken)}
                if ($health.transport -cne 'vpc') { return $false }
            } else {
                # Public hostname probe sends no credentials. Neither path follows redirects.
                $health = Invoke-RestMethod -Uri ($Configuration.origin + '/health') -TimeoutSec 3 -MaximumRedirection 0
                if (-not ($health.active_sessions -is [int] -or $health.active_sessions -is [long]) -or
                    $health.active_sessions -lt 0 -or $health.active_sessions -gt 10) { return $false }
            }
            if (-not ($health.ready -is [bool]) -or -not $health.ready -or
                -not ($health.pipeline -is [string]) -or [string]::IsNullOrWhiteSpace($health.pipeline)) { return $false }
            if ($ExpectedPipeline -and $health.pipeline -cne $ExpectedPipeline) { return $false }
        }
        return $true
    } catch { return $false } finally { $probeToken = $null }
}
