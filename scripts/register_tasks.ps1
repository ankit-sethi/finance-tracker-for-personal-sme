# Registers three Windows scheduled tasks for the current user (no admin needed):
#   ExpenseAssist-Startup      at log-on: launch.ps1 (Docker, API + dashboard, bot, watcher)
#   ExpenseAssist-Backup       every day at -BackupTime: database backup
#   ExpenseAssist-DailyIngest  every day at -IngestTime: Gmail alert ingestion, ONLY with -IncludeGmail
#
# Gmail alerts and statement PDFs have different source keys, so the same purchase imported
# from both is counted twice. Leave -IncludeGmail off while statements are the books.
#
#   .\scripts\register_tasks.ps1                       # startup + backup at 23:30
#   .\scripts\register_tasks.ps1 -SkipStartup          # backup only (start the app yourself with launch.ps1)
#   .\scripts\register_tasks.ps1 -SkipBackup           # startup only
#   .\scripts\register_tasks.ps1 -IncludeGmail -IngestTime 20:00
#   .\scripts\register_tasks.ps1 -Remove               # unregister all three

param(
    [string]$IngestTime = "21:00",
    [string]$BackupTime = "23:30",
    [switch]$IncludeGmail,
    [switch]$SkipStartup,
    [switch]$SkipBackup,
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$root  = Split-Path $PSScriptRoot -Parent
$names = "ExpenseAssist-Startup", "ExpenseAssist-DailyIngest", "ExpenseAssist-Backup"

if ($Remove) {
    foreach ($n in $names) { Unregister-ScheduledTask -TaskName $n -Confirm:$false -ErrorAction SilentlyContinue }
    Write-Host "Removed scheduled tasks."
    exit 0
}

function Ps($file, $extraArgs = "") {
    New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$file`" $extraArgs" -WorkingDirectory $root
}

# Run missed jobs when the laptop wakes up, and only when on the network.
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

if ($SkipStartup) {
    Unregister-ScheduledTask -TaskName "ExpenseAssist-Startup" -Confirm:$false -ErrorAction SilentlyContinue
} else {
    Register-ScheduledTask -TaskName "ExpenseAssist-Startup" -Force `
        -Action (Ps "$root\launch.ps1" "-NoBrowser") -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME) `
        -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)) | Out-Null
}

if ($IncludeGmail) {
    Register-ScheduledTask -TaskName "ExpenseAssist-DailyIngest" -Force `
        -Action (Ps "$root\scripts\run_daily_ingest.ps1") -Trigger (New-ScheduledTaskTrigger -Daily -At $IngestTime) `
        -Settings $settings | Out-Null
} else {
    Unregister-ScheduledTask -TaskName "ExpenseAssist-DailyIngest" -Confirm:$false -ErrorAction SilentlyContinue
    $names = $names | Where-Object { $_ -ne "ExpenseAssist-DailyIngest" }
}

if ($SkipBackup) {
    Unregister-ScheduledTask -TaskName "ExpenseAssist-Backup" -Confirm:$false -ErrorAction SilentlyContinue
} else {
    Register-ScheduledTask -TaskName "ExpenseAssist-Backup" -Force `
        -Action (Ps "$root\scripts\backup_db.ps1") -Trigger (New-ScheduledTaskTrigger -Daily -At $BackupTime) `
        -Settings $settings | Out-Null
}

$now = $names | Where-Object { Get-ScheduledTask -TaskName $_ -ErrorAction SilentlyContinue }
if ($now) { Write-Host "Registered: $($now -join ', ')" } else { Write-Host "No scheduled tasks registered." }
Write-Host "Check them in Task Scheduler, or: Get-ScheduledTask -TaskName 'ExpenseAssist-*'"
