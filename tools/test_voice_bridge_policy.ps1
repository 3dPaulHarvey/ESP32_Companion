$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'voice_bridge_policy.ps1')
function Assert-Policy([bool]$Condition, [string]$Name) {
    if (-not $Condition) { throw "FAIL $Name" }
    Write-Output "PASS $Name"
}
$plan = Get-VoiceBridgeRepairPlan $true $true $false
Assert-Policy ($plan.reuse_service -and -not $plan.stop_service -and -not $plan.start_service -and $plan.start_tunnel) 'Missing tunnel preserves resident GPU'
$plan = Get-VoiceBridgeRepairPlan $false $false $true
Assert-Policy ($plan.start_service -and $plan.reuse_tunnel -and -not $plan.start_tunnel) 'Missing GPU service preserves tunnel'
$plan = Get-VoiceBridgeRepairPlan $true $false $true
Assert-Policy ($plan.stop_service -and $plan.start_service -and $plan.reuse_tunnel) 'Unhealthy GPU service restarts without provisioning tunnel'
$plan = Get-VoiceBridgeRepairPlan $true $true $true
Assert-Policy ($plan.reuse_service -and $plan.reuse_tunnel -and -not $plan.start_service -and -not $plan.start_tunnel) 'Healthy pair is untouched'
$now = ([datetime]'2026-12-10T09:00:00Z').ToUniversalTime()
$failure = @{kind='tunnel_provisioning_429'; next_attempt_utc=$now.AddMinutes(5).ToString('o')}
$until = Get-VoiceBridgeCooldownUntil $failure $now
Assert-Policy ($until -eq $now.AddMinutes(5)) '429 cooldown survives supervisor restart'
Assert-Policy ((Get-VoiceBridgeCooldownUntil $failure $now.AddMinutes(2)) -eq $until) 'Checking cooldown never extends it'
Assert-Policy ((Get-VoiceBridgeCooldownUntil $failure $now.AddMinutes(5)) -eq [datetime]::MinValue) 'Elapsed cooldown permits recovery'
Assert-Policy ((Get-VoiceBridgeCooldownUntil @{kind='other'; next_attempt_utc=$until} $now) -eq [datetime]::MinValue) 'Unrelated failure does not impose 429 cooldown'
