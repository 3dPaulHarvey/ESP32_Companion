<# Copy the project's double-click controls to one folder. No startup or cloud changes. #>
param(
    [string]$DesktopDirectory = [Environment]::GetFolderPath('DesktopDirectory')
)
$ErrorActionPreference = 'Stop'
$source = Join-Path (Split-Path -Parent $PSScriptRoot) 'Voice Server'
$control = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'modal_voice_control.ps1')).FullName
$folder = Join-Path $DesktopDirectory 'ESP32 Voice Server'
$utf8 = New-Object System.Text.UTF8Encoding($false)
$relative = '%~dp0..\tools\modal_voice_control.ps1'
$marker = '@rem ESP32 Companion voice server'

if (-not (Test-Path -LiteralPath $folder)) {
    [void][IO.Directory]::CreateDirectory($folder)
}
if (-not (Test-Path -LiteralPath $folder -PathType Container) -or (Get-Item -LiteralPath $folder).LinkType) {
    throw "Expected a regular folder at $folder"
}

$files = @(Get-ChildItem -LiteralPath $source -File -Filter '*.cmd')
$files += Get-Item -LiteralPath (Join-Path $source 'Read Me.txt')
foreach ($file in $files) {
    $destination = Join-Path $folder $file.Name
    $content = [IO.File]::ReadAllText($file.FullName)
    $header = 'ESP32 VOICE SERVER'
    if ($file.Extension -eq '.cmd') {
        if (-not $content.Contains($relative)) { throw "Unexpected launcher in $($file.Name)" }
        $header = $marker
        $content = $marker + "`n" + $content.Replace($relative, $control.Replace('%','%%'))
    }
    if (Test-Path -LiteralPath $destination) {
        $existing = Get-Item -LiteralPath $destination
        if ($existing.LinkType -or $existing.PSIsContainer -or
            (Get-Content -LiteralPath $destination -TotalCount 1) -cne $header) {
            throw "Refusing to overwrite an unrelated file at $destination"
        }
    }
    [IO.File]::WriteAllText($destination, ($content -replace '\r?\n', "`r`n"), $utf8)
}
Write-Output "Installed voice controls in $folder"
