$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'voice_tunnel_config.ps1')
$script:checks = 0
function Assert-Tunnel([bool]$Condition, [string]$Name) {
    if (-not $Condition) { throw "FAIL $Name" }
    $script:checks++
    Write-Output "PASS $Name"
}
function Assert-Rejected([scriptblock]$Operation, [string]$Name) {
    $rejected = $false
    try { $null = & $Operation } catch { $rejected = $true }
    Assert-Tunnel $rejected $Name
}
$temporaryRoot = Join-Path ([IO.Path]::GetTempPath()) ('voice-tunnel-tests-' + [guid]::NewGuid().ToString('N'))
$privateRoot = Join-Path $temporaryRoot 'private'
$utf8 = New-Object System.Text.UTF8Encoding($false)
New-Item -ItemType Directory -Path $privateRoot -Force | Out-Null
$configurationPath = Join-Path $privateRoot 'voice-tunnel.json'
$testToken = 'example_token_' + ('A' * 96)
$testTokenFile = Join-Path $privateRoot 'tunnel-token.txt'
[IO.File]::WriteAllText($testTokenFile, $testToken, $utf8)
[IO.File]::WriteAllText((Join-Path $privateRoot 'voice-bridge-token.txt'), ('a' * 64), $utf8)
function Write-TestConfiguration($Value) {
    [IO.File]::WriteAllText($configurationPath, ($Value | ConvertTo-Json), $utf8)
}
function New-TestProcess([int]$Number) {
    $process = [pscustomobject]@{Id=$Number; StartTime=[datetime]'2026-12-10T09:00:00Z'; HasExited=$false}
    $process | Add-Member -MemberType ScriptMethod -Name Refresh -Value { }
    $process | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($Milliseconds) return $true }
    return $process
}
try {
    $quick = Get-VoiceTunnelConfiguration $temporaryRoot
    Assert-Tunnel ($quick.mode -eq 'quick' -and $quick.metrics_port -eq 8790) 'Missing private configuration retains Quick Tunnel'
    Assert-Tunnel (Test-VoiceTunnelState @{origin='https://old-pair.trycloudflare.com'} $quick) 'Legacy Quick Tunnel state remains valid'
    Assert-Tunnel ((Get-VoiceTunnelMetricsPort @{}) -eq 8790) 'Legacy metrics port remains 8790'
    Assert-Tunnel ((Get-VoiceTunnelArguments $quick 8789) -contains 'http://127.0.0.1:8789') 'Quick launch keeps loopback service target'
    foreach ($badOrigin in @('http://voice.example.com','https://voice.example.com/','https://voice.example.com:443','https://user@voice.example.com','https://127.0.0.1','https://voice.local','https://other.workers.dev','https://a.trycloudflare.com','https://voice.example.com?x=1')) {
        Assert-Tunnel (-not (Test-VoiceTunnelOrigin $badOrigin 'named')) "Reject unsuitable public origin $badOrigin"
    }
    $namedValue = @{schema_version=1; mode='named'; origin='https://voice.example.com'; token_file='tunnel-token.txt'}
    Write-TestConfiguration $namedValue
    $named = Get-VoiceTunnelConfiguration $temporaryRoot
    $arguments = Get-VoiceTunnelArguments $named 8789
    Assert-Tunnel ($named.mode -eq 'named' -and $named.origin -eq 'https://voice.example.com') 'Named configuration selects explicit public origin'
    Assert-Tunnel (($arguments -contains '--token-file') -and ($arguments -contains $testTokenFile) -and -not (($arguments -join ' ') -like "*$testToken*")) 'Named launch uses token-file without token in arguments'
    Assert-Tunnel (-not (($named | ConvertTo-Json) -like "*$testToken*")) 'Returned configuration contains no token value'
    Assert-Tunnel (Test-VoiceTunnelTokenFileMetadata ([pscustomobject]@{PSIsContainer=$false;Length=185;Attributes=525344;LinkType=$null;Target=@()})) 'Hydrated Dropbox reparse files remain valid credential files'
    Assert-Tunnel (-not (Test-VoiceTunnelTokenFileMetadata ([pscustomobject]@{PSIsContainer=$false;Length=185;Attributes=1024;LinkType='SymbolicLink';Target=@('C:\outside\token.txt')}))) 'Actual symbolic-link credential files are rejected'
    Assert-Tunnel (-not (Test-VoiceTunnelTokenFileMetadata ([pscustomobject]@{PSIsContainer=$true;Length=0;Attributes=1024;LinkType='Junction';Target=@('C:\outside')}))) 'Directory junctions cannot become credential files'
    Assert-Tunnel (-not (Test-VoiceTunnelTokenFileMetadata ([pscustomobject]@{PSIsContainer=$false;Length=185;LinkType=$null;Target=@('C:\outside\token.txt')}))) 'An exposed link target is rejected even without a link type'
    foreach ($badName in @('../outside.txt','..\outside.txt','C:\secret.txt','token.txt:stream','folder/token.txt')) {
        $bad = $namedValue.Clone(); $bad.token_file = $badName; Write-TestConfiguration $bad
        Assert-Rejected { Get-VoiceTunnelConfiguration $temporaryRoot } "Reject token path $badName"
    }
    $bad = $namedValue.Clone(); $bad.extra='unrecognized'; Write-TestConfiguration $bad
    Assert-Rejected { Get-VoiceTunnelConfiguration $temporaryRoot } 'Reject unexpected configuration fields'
    $bad = $namedValue.Clone(); $bad.schema_version='1'; Write-TestConfiguration $bad
    Assert-Rejected { Get-VoiceTunnelConfiguration $temporaryRoot } 'Reject string schema version'
    [IO.File]::WriteAllText($configurationPath, '{ broken PRIVATE_VALUE', $utf8)
    $errorMessage=''
    try { $null=Get-VoiceTunnelConfiguration $temporaryRoot } catch { $errorMessage=$_.Exception.Message }
    Assert-Tunnel ($errorMessage -eq 'Invalid private voice-tunnel.json or named-tunnel token file.') 'Malformed JSON emits only sanitized error'
    $vpcValue = @{schema_version=1; mode='vpc'; worker_origin='https://esp32-companion-control.stiener.workers.dev'; token_file='tunnel-token.txt'}
    Write-TestConfiguration $vpcValue
    $vpc = Get-VoiceTunnelConfiguration $temporaryRoot
    $arguments = Get-VoiceTunnelArguments $vpc 8789
    Assert-Tunnel (($arguments -contains 'quic') -and -not ($arguments -contains '--url')) 'VPC connector requires QUIC and no public service URL'
    Assert-Rejected { Get-VoiceTunnelArguments $vpc 8799 } 'VPC service port cannot drift from 8789'
    Assert-Rejected { Get-VoiceTunnelArguments $vpc 8789 -MetricsPort 9999 } 'Connector metrics cannot move outside reserved loopback ports'
    Assert-Tunnel ((Get-VoiceTunnelArguments $vpc 8789 -MetricsPort 8790) -contains '127.0.0.1:8790') 'Staging can alternate between reserved metrics ports'
    $bad=$vpcValue.Clone(); $bad.worker_origin='https://other.workers.dev'; Write-TestConfiguration $bad
    Assert-Rejected { Get-VoiceTunnelConfiguration $temporaryRoot } 'VPC probe credentials cannot be sent to another Worker'
    Write-TestConfiguration $vpcValue
    Assert-Tunnel (-not (Test-VoiceTunnelState @{origin='https://old-pair.trycloudflare.com'} $vpc)) 'A private config change cannot silently adopt the old connector'
    Assert-Tunnel (Test-VoiceTunnelState @{origin=$vpc.origin; tunnel_mode='vpc'} $vpc) 'VPC state uses fixed Worker origin without making it a public bridge URL'

    # Network functions are mocks: these tests never contact a local listener or Cloudflare.
    $script:requests=@(); $script:connectorStatus=200; $script:probeThrows=$false
    $script:probeHealth=[pscustomobject]@{ready=$true; transport='vpc'; pipeline='streaming_xtts_demon_tone'}
    function Invoke-WebRequest {
        param([switch]$UseBasicParsing,[string]$Uri,[int]$TimeoutSec,[int]$MaximumRedirection)
        $script:requests += @{uri=$Uri; redirect=$MaximumRedirection; timeout=$TimeoutSec; method='GET'}
        return [pscustomobject]@{StatusCode=$script:connectorStatus}
    }
    function Invoke-RestMethod {
        param([string]$Uri,[string]$Method='Get',[int]$TimeoutSec,[int]$MaximumRedirection,$Headers)
        $script:requests += @{uri=$Uri; redirect=$MaximumRedirection; timeout=$TimeoutSec; method=$Method; headers=$Headers}
        if ($script:probeThrows) { throw 'simulated network failure' }
        return $script:probeHealth
    }
    Assert-Tunnel (Test-VoiceTunnelReady $vpc -Public -ExpectedPipeline 'streaming_xtts_demon_tone') 'VPC route needs connector and authenticated candidate readiness'
    Assert-Tunnel ($script:requests[0].uri -eq 'http://127.0.0.1:8791/ready' -and $script:requests[1].uri -eq ($vpc.origin+'/admin/voice/ready')) 'Readiness reaches only loopback metrics and fixed Worker candidate route'
    Assert-Tunnel ($script:requests[1].method -eq 'Post' -and $script:requests[1].headers.Authorization -eq ('Bearer '+('a'*64)) -and $script:requests[1].redirect -eq 0) 'VPC probe sends bearer only in header with redirects disabled'
    Assert-Tunnel (-not (Test-VoiceTunnelReady $vpc -Public -ExpectedPipeline 'raw_xtts_clone')) 'A different voice pipeline cannot satisfy activation readiness'
    $script:connectorStatus=503
    $script:requests=@()
    Assert-Tunnel (-not (Test-VoiceTunnelReady $vpc -Public)) 'Disconnected connector rejects readiness'
    Assert-Tunnel ($script:requests.Count -eq 1) 'Disconnected connector skips authenticated remote probe'
    $script:connectorStatus=200; $script:probeHealth.ready='true'
    Assert-Tunnel (-not (Test-VoiceTunnelReady $vpc -Public)) 'String readiness is not accepted as a boolean'
    $script:probeHealth.ready=$true; $script:probeThrows=$true
    Assert-Tunnel (-not (Test-VoiceTunnelReady $vpc -Public)) 'Probe timeout or network error fails closed'
    $script:probeThrows=$false
    $script:probeHealth=[pscustomobject]@{ready=$true; pipeline='streaming_xtts_demon_tone'; active_sessions=0}
    $script:requests=@()
    Assert-Tunnel (Test-VoiceTunnelReady $named -Public) 'Public named tunnel verifies service readiness'
    Assert-Tunnel (-not $script:requests[1].headers -and $script:requests[1].redirect -eq 0) 'Public hostname health probe sends no credentials and follows no redirects'
    $script:probeHealth.active_sessions=11
    Assert-Tunnel (-not (Test-VoiceTunnelReady $named -Public)) 'Public probe rejects an unexpected health shape'

    # Extract the actual state writer and staging body without executing manager
    # setup/actions. All process, timing, and health calls below are mocks.
    $tokens=$null; $parseErrors=$null
    $managerAst=[Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'voice_bridge.ps1'),[ref]$tokens,[ref]$parseErrors)
    Assert-Tunnel ($parseErrors.Count -eq 0) 'Manager parses'
    foreach ($name in @('Save-BridgeState','Remove-IdleFallbackTunnel')) {
        $functionAst=$managerAst.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name},$true)
        Invoke-Expression $functionAst.Extent.Text
    }
    $stagingAst=@($managerAst.EndBlock.Statements | Where-Object { $_ -is [Management.Automation.Language.TryStatementAst] })[-1]
    $stagingBody=[scriptblock]::Create($stagingAst.Extent.Text)
    function Invoke-StagingScenario([bool]$Ready) {
        $runtime=$temporaryRoot; $pausePath=Join-Path $temporaryRoot 'stage-paused.flag'; $statePath=Join-Path $temporaryRoot 'stage-state.json'
        $startFailurePath=Join-Path $temporaryRoot 'no-start-failure.json'
        if (Test-Path -LiteralPath $pausePath) { Remove-Item -LiteralPath $pausePath }
        $tunnelConfiguration=$vpc; $tunnelMetricsPort=8791; $Port=8789; $tunnelExe='fake-cloudflared.exe'
        $oldTunnel=New-TestProcess 303; $service=New-TestProcess 101; $tunnel=$null; $origin=''
        $oldTunnelState=@{tunnel_pid=303; tunnel_started=$oldTunnel.StartTime.ToUniversalTime().ToString('o'); origin='https://old-pair.trycloudflare.com'; tunnel_mode='quick'; tunnel_metrics_port=8790}
        $fallbackTunnelRecord=$null; $serviceReady=$true; $createdTunnel=$false; $stage='service'
        $replaceTunnel=$true; $SupervisorAction=$false; $wasPaused=$false
        $plan=@{stop_service=$false; start_service=$false; start_tunnel=$true}
        $script:stopIds=@(); $script:launches=@(); $script:clockTick=0
        function Start-Process {
            param($FilePath,$ArgumentList,$WindowStyle,[switch]$PassThru,$RedirectStandardOutput,$RedirectStandardError)
            $script:launches += @{file=$FilePath; arguments=$ArgumentList; window=$WindowStyle}
            return (New-TestProcess 202)
        }
        function Stop-Process { param($Id) $script:stopIds += $Id }
        function Start-Sleep { param($Milliseconds) }
        function Get-Date { $script:clockTick++; return ([datetime]'2026-12-10T09:00:00Z').AddSeconds(120*$script:clockTick) }
        function Bridge-Health { param($State) return @{ready=$true; pipeline='streaming_xtts_demon_tone'} }
        function Test-VoiceTunnelReady { param($Configuration,[switch]$Public,$ExpectedPipeline,$MetricsPort) return $Ready }
        $failed=$false
        try { $null = . $stagingBody } catch { $failed=$true }
        return @{state=([IO.File]::ReadAllText($statePath)|ConvertFrom-Json); failed=$failed; stopped=$script:stopIds; launches=$script:launches; paused=(Test-Path -LiteralPath $pausePath)}
    }
    $staged=Invoke-StagingScenario $true
    Assert-Tunnel (-not $staged.failed -and $staged.state.tunnel_pid -eq 202 -and $staged.state.service_pid -eq 101) 'Healthy candidate commits new connector while retaining the GPU process'
    Assert-Tunnel ($staged.state.fallback_tunnel.tunnel_pid -eq 303 -and $staged.stopped.Count -eq 0) 'Staging retains old Quick Tunnel for active sessions and rollback'
    Assert-Tunnel ($staged.paused) 'Successful staging remains paused until explicit activation'
    Assert-Tunnel ($staged.launches.Count -eq 1 -and $staged.launches[0].window -eq 'Hidden' -and $staged.launches[0].arguments -notlike "*$testToken*") 'Staging launches only one hidden connector without inline credentials'
    $failed=Invoke-StagingScenario $false
    Assert-Tunnel ($failed.failed -and $failed.state.tunnel_pid -eq 303 -and $failed.state.tunnel_mode -eq 'quick' -and $failed.state.service_pid -eq 101) 'Candidate readiness timeout restores old Quick state and GPU process'
    Assert-Tunnel ($failed.stopped.Count -eq 1 -and $failed.stopped[0] -eq 202) 'Failed staging terminates only the new candidate'
    Assert-Tunnel (-not $failed.paused) 'Failed staging restores previously unpaused supervision'

    # Exercise the actual activate branch, omitting only its process-level exit.
    # Worker writes are captured in a mock and private inputs are synthetic.
    $activateAst=@($managerAst.EndBlock.Statements | Where-Object { $_ -is [Management.Automation.Language.IfStatementAst] -and $_.Extent.Text.StartsWith('if ($Action -eq ''activate'')') })[0]
    $activateBody=[scriptblock]::Create((@($activateAst.Clauses[0].Item2.Statements | Where-Object { $_ -isnot [Management.Automation.Language.ExitStatementAst] } | ForEach-Object { $_.Extent.Text }) -join [Environment]::NewLine))
    function Invoke-ActivationScenario {
        $state=$staged.state; $tunnelConfiguration=$vpc; $tunnelMetricsPort=8791
        $voicePython='fake-python.exe'; $tunnelExe='fake-cloudflared.exe'; $projectRoot=$temporaryRoot
        $activationPath=Join-Path $temporaryRoot 'tested-activation.json'; $pausePath=Join-Path $temporaryRoot 'activation-paused.flag'
        $tokenPath=Join-Path $privateRoot 'voice-bridge-token.txt'; $Personality=Join-Path $privateRoot 'test-personality.txt'; $SupervisorAction=$true
        [IO.File]::WriteAllText($Personality,'synthetic test character',$utf8)
        [IO.File]::WriteAllText($pausePath,'Manual tunnel changeover',$utf8)
        $script:workerWrites=@(); $script:cleanupCalled=$false
        function Managed-Process { param($IdValue,$StartValue,$ExpectedPath) return (New-TestProcess $IdValue) }
        function Bridge-Health { param($State) return @{ready=$true; pipeline='streaming_xtts_demon_tone'} }
        function Test-VoiceTunnelReady { param($Configuration,[switch]$Public,$ExpectedPipeline,$MetricsPort) return $true }
        function Run-Wrangler { param([string[]]$Arguments) $script:workerWrites += [IO.File]::ReadAllText($Arguments[2])|ConvertFrom-Json }
        function Remove-IdleFallbackTunnel { param($State) $script:cleanupCalled=$true; throw 'Early connector cleanup is forbidden' }
        $null = . $activateBody
        return @{writes=$script:workerWrites;cleanup=$script:cleanupCalled;paused=(Test-Path -LiteralPath $pausePath);receipt=([IO.File]::ReadAllText($activationPath)|ConvertFrom-Json)}
    }
    $activated=Invoke-ActivationScenario
    Assert-Tunnel ($activated.writes.Count -eq 1 -and $activated.writes[0].VOICE_BRIDGE_TRANSPORT -eq 'vpc' -and -not $activated.writes[0].VOICE_BRIDGE_URL) 'VPC activation selects private transport without overwriting retained public URL'
    Assert-Tunnel (-not $activated.cleanup -and $activated.paused -and $activated.receipt.tunnel_mode -eq 'vpc') 'Paused activation retains fallback for the full WebSocket and voice check'

    $statePath=Join-Path $temporaryRoot 'cleanup-state.json'; $activationPath=Join-Path $temporaryRoot 'activation-state.json'
    $Port=8789; $tunnelConfiguration=$vpc; $tunnelMetricsPort=8791; $voicePython='fake-python.exe'; $tunnelExe='fake-cloudflared.exe'
    $script:fallbackTunnelRecord=$staged.state.fallback_tunnel; $script:stopIds=@(); $script:healthSessions=1; $script:routeReady=$true
    $script:processes=@{101=(New-TestProcess 101);202=(New-TestProcess 202);303=(New-TestProcess 303)}
    function Managed-Process { param($IdValue,$StartValue,$ExpectedPath) return $script:processes[[int]$IdValue] }
    function Bridge-Health { param($State) return @{ready=$true; active_sessions=$script:healthSessions; pipeline='streaming_xtts_demon_tone'} }
    function Test-VoiceTunnelReady { param($Configuration,[switch]$Public,$ExpectedPipeline,$MetricsPort) return $script:routeReady }
    function Stop-Process { param($Id) $script:stopIds += $Id }
    [IO.File]::WriteAllText($activationPath, (@{origin=$vpc.origin;tunnel_mode='vpc'}|ConvertTo-Json),$utf8)
    Remove-IdleFallbackTunnel $staged.state | Out-Null
    Assert-Tunnel ($script:stopIds.Count -eq 0 -and $script:fallbackTunnelRecord) 'Busy voice service retains old connector after activation'
    $script:healthSessions=0; $script:routeReady=$false
    Remove-IdleFallbackTunnel $staged.state | Out-Null
    Assert-Tunnel ($script:stopIds.Count -eq 0) 'Unhealthy candidate route retains the fallback connector'
    $script:routeReady=$true
    [IO.File]::WriteAllText($activationPath, (@{origin='https://old-pair.trycloudflare.com';tunnel_mode='quick'}|ConvertTo-Json),$utf8)
    Remove-IdleFallbackTunnel $staged.state | Out-Null
    Assert-Tunnel ($script:stopIds.Count -eq 0) 'Unactivated candidate cannot retire active public connector'
    [IO.File]::WriteAllText($activationPath, (@{origin=$vpc.origin;tunnel_mode='vpc'}|ConvertTo-Json),$utf8)
    Remove-IdleFallbackTunnel $staged.state | Out-Null
    $cleaned=[IO.File]::ReadAllText($statePath)|ConvertFrom-Json
    Assert-Tunnel ($script:stopIds.Count -eq 1 -and $script:stopIds[0] -eq 303 -and -not $cleaned.fallback_tunnel -and $cleaned.service_pid -eq 101 -and $cleaned.tunnel_pid -eq 202) 'Activated healthy idle candidate retires only the previous connector'

    $supervisorAst=[Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'voice_bridge_supervisor.ps1'),[ref]$tokens,[ref]$parseErrors)
    Assert-Tunnel ($parseErrors.Count -eq 0) 'Supervisor parses'
    foreach ($name in @('Test-PauseRequiresStop','Activation-Matches')) {
        $functionAst=$supervisorAst.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name},$true)
        Invoke-Expression $functionAst.Extent.Text
    }
    $pausePath=Join-Path $temporaryRoot 'supervisor-paused.flag'
    [IO.File]::WriteAllText($pausePath,'Manual tunnel changeover',$utf8)
    Assert-Tunnel (-not (Test-PauseRequiresStop)) 'Staging pause never triggers supervisor stop'
    [IO.File]::WriteAllText($pausePath,'Manual stop',$utf8)
    Assert-Tunnel (Test-PauseRequiresStop) 'Manual stop still wins over an in-flight repair'
    function Read-Json { param($Path) return [IO.File]::ReadAllText($Path)|ConvertFrom-Json }
    $personalityPath=Join-Path $temporaryRoot 'personality.txt'; [IO.File]::WriteAllText($personalityPath,'test character',$utf8)
    $receipt=@{origin='https://old-pair.trycloudflare.com';personality_sha256=(Get-FileHash -LiteralPath $personalityPath -Algorithm SHA256).Hash}
    [IO.File]::WriteAllText($activationPath,($receipt|ConvertTo-Json),$utf8)
    Assert-Tunnel (Activation-Matches @{origin=$receipt.origin} $personalityPath) 'Legacy Quick activation receipt remains compatible'
    Assert-Tunnel (-not (Activation-Matches @{origin=$receipt.origin;tunnel_mode='vpc'} $personalityPath)) 'Activation receipt must match selected transport mode'
    Write-Output "All $script:checks tunnel checks passed; no network, service, deployment, or process actions were performed."
} finally {
    $resolvedTemporary=[IO.Path]::GetFullPath($temporaryRoot)
    $expectedParent=[IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')+'\'
    if ($resolvedTemporary.StartsWith($expectedParent,[StringComparison]::OrdinalIgnoreCase) -and (Split-Path -Leaf $resolvedTemporary) -like 'voice-tunnel-tests-*') {
        Remove-Item -LiteralPath $resolvedTemporary -Recurse -Force
    }
}
