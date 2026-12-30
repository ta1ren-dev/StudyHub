<#
.SYNOPSIS
    Run the 0-token StudyHub Morning Digest manually (hidden by default via pythonw.exe, or -Console for visible output).
#>
param(
    [switch]$Console,
    [switch]$Force,
    [switch]$DryRun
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

$ArgsList = @("-m", "studyhub", "digest")
if ($Force)  { $ArgsList += "--force" }
if ($DryRun) { $ArgsList += "--dry-run" }

Push-Location $RepoRoot
try {
    & $Exe @ArgsList
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
