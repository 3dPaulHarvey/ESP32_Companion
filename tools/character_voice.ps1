param(
    [ValidateSet('inspect', 'install', 'download', 'render')][string]$Action = 'inspect',
    [Parameter(Mandatory=$true)][string]$Profile,
    [string]$TextFile,
    [string]$Output,
    [ValidateSet('raw', 'guard', 'guard_dsp', 'demon_tone')][string]$Effects,
    [switch]$Play
)
$ErrorActionPreference = 'Stop'
$runtimeRoot = Join-Path $env:LOCALAPPDATA 'ESP32_Companion\voice-preview'
$venvRoot = Join-Path $runtimeRoot '.venv'
$voicePython = Join-Path $venvRoot 'Scripts\python.exe'
$previewScript = Join-Path $PSScriptRoot 'preview_character_voice.py'
if ($Action -eq 'install') {
    if (-not (Test-Path -LiteralPath $voicePython)) {
        & uv venv $venvRoot --python 3.12
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    & uv pip install --python $voicePython 'torch==2.7.1' 'torchaudio==2.7.1' --index-url https://download.pytorch.org/whl/cu128
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & uv pip install --python $voicePython -r (Join-Path $PSScriptRoot 'voice-preview-requirements.txt')
    exit $LASTEXITCODE
}
if ($Action -eq 'inspect') {
    & python $previewScript --profile $Profile --inspect
    exit $LASTEXITCODE
}
if (-not (Test-Path -LiteralPath $voicePython)) { throw 'Run the install action first.' }
$previewArgs = @($previewScript, '--profile', $Profile)
if ($Action -eq 'download') { $previewArgs += '--download-model' }
if ($Action -eq 'render') {
    if (-not $TextFile -or -not $Output) { throw 'Render requires -TextFile and -Output.' }
    $previewArgs += @('--text-file', $TextFile, '--output', $Output)
    if ($Effects) { $previewArgs += @('--effects', $Effects) }
    if ($Play) { $previewArgs += '--play' }
}
& $voicePython @previewArgs
exit $LASTEXITCODE
