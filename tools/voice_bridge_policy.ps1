# Pure decisions shared by the wrapper and supervisor; no process or network IO.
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
