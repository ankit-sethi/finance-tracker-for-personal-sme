# Nightly backup: pg_dump (custom format) into backups\, keeping the newest N files.
# Restore into a scratch DB to test:
#   docker exec expense_postgres createdb -U expense_user restore_test
#   docker cp backups\<file>.dump expense_postgres:/tmp/r.dump
#   docker exec expense_postgres pg_restore -U expense_user -d restore_test /tmp/r.dump

$ErrorActionPreference = "Stop"
. "$PSScriptRoot\_env.ps1"
$cfg  = Read-DotEnv
$user = Get-EnvOr $cfg "DB_USER" "expense_user"
$db   = Get-EnvOr $cfg "DB_NAME" "expenses_db"
$dir  = Get-EnvOr $cfg "BACKUP_DIR" (Join-Path $RepoRoot "backups")
$keep = [int](Get-EnvOr $cfg "BACKUP_KEEP" "14")

New-Item -ItemType Directory -Force -Path $dir | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmm"
$name  = "expenses_$stamp.dump"
$tmp   = "/tmp/$name"

# Dump inside the container, then copy out (piping binary through PowerShell corrupts it).
docker exec expense_postgres pg_dump -U $user -d $db -Fc -f $tmp
if ($LASTEXITCODE -ne 0) { throw "pg_dump failed" }
docker cp "expense_postgres:$tmp" (Join-Path $dir $name)
if ($LASTEXITCODE -ne 0) { throw "docker cp failed" }
docker exec expense_postgres rm -f $tmp | Out-Null

Get-ChildItem $dir -Filter "expenses_*.dump" | Sort-Object LastWriteTime -Descending |
    Select-Object -Skip $keep | Remove-Item -Force

Write-Host "Backup written: $(Join-Path $dir $name)"
