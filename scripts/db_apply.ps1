# Applies migrations 001-007, the views and the read-only role (008) to the EXISTING database. Safe to run more than once:
# every file it runs uses IF NOT EXISTS / CREATE OR REPLACE. It never drops data,
# never touches init.sql and never changes the main DB password.
#
#   .\scripts\db_apply.ps1

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\_env.ps1"
$cfg    = Read-DotEnv
$user   = Get-EnvOr $cfg "DB_USER" "expense_user"
$db     = Get-EnvOr $cfg "DB_NAME" "expenses_db"
$roUser = Get-EnvOr $cfg "DB_READONLY_USER" "expense_reader"
$roPass = Get-EnvOr $cfg "DB_READONLY_PASSWORD" ""

function Apply($file, [string[]]$extra = @()) {
    Write-Host "Applying $file" -ForegroundColor Cyan
    Get-Content (Join-Path $RepoRoot $file) -Raw |
        docker exec -i expense_postgres psql -v ON_ERROR_STOP=1 @extra -U $user -d $db
    if ($LASTEXITCODE -ne 0) { throw "Failed on $file" }
}

# Every numbered migration in order (all use IF NOT EXISTS), except the read-only role below.
Get-ChildItem (Join-Path $RepoRoot "db\migrations") -Filter "0*.sql" | Sort-Object Name |
    Where-Object { $_.Name -ne "008_readonly_role.sql" } |
    ForEach-Object { Apply ("db\migrations\" + $_.Name) }
Apply "db\views.sql"

if ($roPass -eq "") {
    Write-Host "DB_READONLY_PASSWORD is empty in .env: skipping the read-only role." -ForegroundColor Yellow
} else {
    Apply "db\migrations\008_readonly_role.sql" @("-v", "ro_user=$roUser", "-v", "ro_password=$roPass")
}

Write-Host "Done." -ForegroundColor Green
