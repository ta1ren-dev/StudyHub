<#
.SYNOPSIS
    Register (or remove with -Uninstall) hidden Windows 10 / 11 Task Scheduler jobs for StudyHub.
    Uses pythonw.exe directly so NO console window ever flashes or steals fullscreen focus.
    Compatible with both Windows PowerShell 5.1 (powershell.exe) and PowerShell 7+ (pwsh).
    NEVER auto-executed during development — review and run manually after verifying `--dry-run` and `--bootstrap`.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_tasks.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_tasks.ps1 -MonitorIntervalMinutes 15 -DigestTime "07:30"
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install_tasks.ps1 -Uninstall
#>
param(
    [int]$MonitorIntervalMinutes = 15,
    [string]$DigestTime = "07:30",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$MonitorTaskName = "StudyHub-Monitor"
$DigestTaskName  = "StudyHub-MorningDigest"

if ($Uninstall) {
    foreach ($name in @($MonitorTaskName, $DigestTaskName)) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Host "Removed scheduled task: $name" -ForegroundColor Yellow
        } else {
            Write-Host "Scheduled task not found: $name"
        }
    }
    exit 0
}

$RepoRoot  = (Resolve-Path -LiteralPath (Split-Path -Parent $PSScriptRoot)).Path
$PythonW   = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
$StateFile = Join-Path $RepoRoot "state\monitor_state.json"

if (-not (Test-Path -LiteralPath $PythonW)) {
    throw "pythonw.exe not found at $PythonW. Set up .venv and install studyhub first."
}

if (-not (Test-Path -LiteralPath $StateFile)) {
    Write-Warning "state\monitor_state.json does not exist yet. Run '.\.venv\Scripts\studyhub.exe monitor run --bootstrap' once first so old Moodle notifications are baselined silently."
}

try {
    $DigestAt = [DateTime]::ParseExact(
        $DigestTime.Trim(),
        "HH:mm",
        [System.Globalization.CultureInfo]::InvariantCulture
    )
} catch {
    throw "Invalid -DigestTime '$DigestTime'. Expected HH:MM (24-hour format, e.g. 07:30)."
}

# Resolve current interactive Windows user (handles Win11 Microsoft / Entra ID accounts too).
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
if ([string]::IsNullOrWhiteSpace($CurrentUser)) {
    $CurrentUser = $env:USERNAME
}

# Quote pythonw.exe path when it contains spaces so Task Scheduler parses it safely on Win10/11.
$ExecutePath = if ($PythonW -match '\s') { "`"$PythonW`"" } else { $PythonW }

# Interactive principal gives background agy.exe access to Windows Credential Manager.
$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

$CommonSettings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -Hidden

# 1. Event-driven Monitor (every N minutes, hidden via pythonw.exe)
$MonitorAction = New-ScheduledTaskAction `
    -Execute $ExecutePath `
    -Argument "-m studyhub monitor run" `
    -WorkingDirectory $RepoRoot

$MonitorTrigger = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $MonitorIntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

Register-ScheduledTask `
    -TaskName $MonitorTaskName `
    -Description "StudyHub event-driven Moodle & InTime monitor (0 tokens when idle)" `
    -Action $MonitorAction `
    -Trigger $MonitorTrigger `
    -Principal $Principal `
    -Settings $CommonSettings `
    -Force | Out-Null

# 2. Morning Digest (daily at HH:MM, 0 tokens, catches up after sleep via StartWhenAvailable)
$DigestAction = New-ScheduledTaskAction `
    -Execute $ExecutePath `
    -Argument "-m studyhub digest" `
    -WorkingDirectory $RepoRoot

$DigestTrigger = New-ScheduledTaskTrigger `
    -Daily `
    -At $DigestAt

Register-ScheduledTask `
    -TaskName $DigestTaskName `
    -Description "StudyHub 0-token Morning Digest (schedule + deadlines + 24h file changes)" `
    -Action $DigestAction `
    -Trigger $DigestTrigger `
    -Principal $Principal `
    -Settings $CommonSettings `
    -Force | Out-Null

Write-Host "Registered hidden Windows Task Scheduler tasks:" -ForegroundColor Green
Write-Host "  - $MonitorTaskName (every $MonitorIntervalMinutes min via pythonw.exe)"
Write-Host "  - $DigestTaskName (daily at $DigestTime via pythonw.exe)"
Write-Host "Operational logs are written to: $(Join-Path $RepoRoot 'state\studyhub.log')"
