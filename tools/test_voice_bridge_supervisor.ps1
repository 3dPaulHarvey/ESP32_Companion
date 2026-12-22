$ErrorActionPreference = 'Stop'

# Exercise only the operation launcher; loading the full supervisor would read
# or manipulate the real scheduled task. Extract its exact function by AST.
$parseErrors = $null
$supervisorAst = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'voice_bridge_supervisor.ps1'), [ref]$null, [ref]$parseErrors)
if ($parseErrors) { throw 'Supervisor PowerShell parsing failed.' }
$launcher = $supervisorAst.Find({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Invoke-Bridge' }, $true)
if (-not $launcher) { throw 'Operation launcher was not found.' }
Invoke-Expression $launcher.Extent.Text

$temporaryParent = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$testDirectory = Join-Path $temporaryParent ('esp32-bridge-supervisor-test-' + [guid]::NewGuid().ToString('N'))
$runtime = New-Item -ItemType Directory -Path $testDirectory | Select-Object -ExpandProperty FullName
$wrapper = Join-Path $runtime 'mock wrapper.ps1'
$shellExe = Join-Path $PSHOME 'powershell.exe'
$utf8 = New-Object System.Text.UTF8Encoding($false)
$childReceipt = Join-Path $runtime 'child.json'

function Stop-TestChild {
    if (Test-Path -LiteralPath $childReceipt) {
        $receipt = Get-Content -LiteralPath $childReceipt -Raw | ConvertFrom-Json
        $child = Get-Process -Id $receipt.id -ErrorAction SilentlyContinue
        if ($child -and $child.Path -eq $shellExe -and $child.StartTime.ToUniversalTime().ToString('o') -eq $receipt.started) {
            Stop-Process -InputObject $child
            $child.WaitForExit(5000) | Out-Null
        }
        Remove-Item -LiteralPath $childReceipt
    }
}

try {
    [IO.File]::WriteAllText($wrapper, @'
param([string]$Action, [switch]$SupervisorAction, [string]$Profile, [int]$Port, [string]$Personality)
$child = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -ArgumentList '-NoProfile -NonInteractive -WindowStyle Hidden -Command "Start-Sleep -Seconds 30"' -WindowStyle Hidden -PassThru
@{id=$child.Id; started=$child.StartTime.ToUniversalTime().ToString('o')} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $PSScriptRoot 'child.json')
Write-Output 'private-test-marker-must-not-escape'
[Console]::Error.WriteLine('private-test-marker-must-not-escape')
if ($Action -eq 'activate') { exit 17 }
if (-not $SupervisorAction -or $Profile -ne 'profile path with spaces' -or $Port -ne 8789) { exit 18 }
exit 0
'@, $utf8)
    $configuration = @{profile='profile path with spaces'; personality='personality path with spaces'; port=8789}
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $output = @(Invoke-Bridge 'start' $configuration)
    $timer.Stop()
    if ($timer.Elapsed.TotalSeconds -ge 15) { throw 'Operation waited for the long-lived descendant.' }
    if ($output.Count) { throw 'Operation leaked native command output.' }
    $receipt = Get-Content -LiteralPath $childReceipt -Raw | ConvertFrom-Json
    if (-not (Get-Process -Id $receipt.id -ErrorAction SilentlyContinue)) { throw 'Operation killed its long-lived descendant.' }
    Write-Output 'PASS successful wrapper returns while its descendant remains running'
    Write-Output 'PASS quoted wrapper/profile paths and explicit supervisor arguments survive launch'
    Stop-TestChild

    $caught = $null
    try { Invoke-Bridge 'activate' $configuration } catch { $caught = $_.Exception.Message }
    if ($caught -ne 'Bridge operation failed: activate (exit 17).') { throw 'Wrapper failure did not preserve its sanitized exit code.' }
    Write-Output 'PASS failed wrapper reports exit code without exposing native output'
    Stop-TestChild
    if (Get-ChildItem -LiteralPath $runtime -Filter 'operation-*.log') { throw 'Temporary native output was retained.' }
    Write-Output 'PASS temporary operation output files are discarded'
} finally {
    Stop-TestChild
    $resolvedTestDirectory = [IO.Path]::GetFullPath($testDirectory)
    if ($resolvedTestDirectory.StartsWith($temporaryParent, [StringComparison]::OrdinalIgnoreCase) -and
        [IO.Path]::GetFileName($resolvedTestDirectory) -match '^esp32-bridge-supervisor-test-[0-9a-f]{32}$') {
        Remove-Item -LiteralPath $resolvedTestDirectory -Recurse -Force
    }
}
