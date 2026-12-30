<#
.SYNOPSIS
    Run a single StudyHub monitor tick manually (hidden by default via pythonw.exe, or -Console for visible output).
#>
param(
    [switch]$Console,
    [switch]$Bootstrap,
    [switch]$DryRun,
    [switch]$NoLlm
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Exe = if ($Console) {
    Join-Path $RepoRoot ".venv\Scripts\python.exe"
} else {
    Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
}

if (-not (Test-Path $Exe)) {
    throw "Python executable not found at $Exe. Create .venv and run 'pip install -e .[dev]' first."
}

$ArgsList = @("-m", "studyhub", "monitor", "run")
if ($Bootstrap) { $ArgsList += "--bootstrap" }
if ($DryRun)    { $ArgsList += "--dry-run" }
if ($NoLlm)     { $ArgsList += "--no-llm" }

Push-Location $RepoRoot
try {
    & $Exe @ArgsList
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
