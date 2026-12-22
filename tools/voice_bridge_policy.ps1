# Pure decisions shared by the wrapper and supervisor; no process or network IO.
function Get-VoiceBridgeStartupDecision([bool]$ServiceExited, [bool]$ServiceReady, [double]$ElapsedSeconds) {
    if ($ServiceExited) { return 'exited' }
    if ($ServiceReady) { return 'ready' }
    # Cold Windows imports/JIT and first speaker conditioning can exceed 90s.
    # Retain a finite startup budget rather than repeatedly killing a loading model.
    if ($ElapsedSeconds -ge 300) { return 'timeout' }
    return 'waiting'
}
function Get-VoiceBridgeRepairPlan([bool]$ServiceRunning, [bool]$ServiceReady, [bool]$TunnelRunning) {
    $reuseService = $ServiceRunning -and $ServiceReady
    return @{reuse_service=$reuseService; stop_service=($ServiceRunning -and -not $ServiceReady); start_service=(-not $reuseService); reuse_tunnel=$TunnelRunning; start_tunnel=(-not $TunnelRunning)}
}
function Get-VoiceBridgeCooldownUntil($Failure, [datetime]$NowUtc) {
    if (-not $Failure -or $Failure.kind -ne 'tunnel_provisioning_429') { return [datetime]::MinValue }
    $until = [datetime]::MinValue
    if ([datetime]::TryParse([string]$Failure.next_attempt_utc, [ref]$until) -and $until.ToUniversalTime() -gt $NowUtc) { return $until.ToUniversalTime() }
    return [datetime]::MinValue
}
