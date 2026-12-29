# Runs the Gmail ingestion once. Task Scheduler calls this daily (see register_tasks.ps1).
$ErrorActionPreference = "Stop"
. "$PSScriptRoot\_env.ps1"

# Make sure Docker / Postgres is up before ingesting.
$running = docker ps --filter "name=expense_postgres" --format "{{.Names}}" 2>$null
if ($running -notmatch "expense_postgres") {
    Set-Location $RepoRoot
    docker-compose up -d | Out-Null
    Start-Sleep -Seconds 10
}

$py = Find-AppPython
Set-Location (Join-Path $RepoRoot "app")
& $py run_daily.py
exit $LASTEXITCODE
