# Shared helper: loads ../.env into a hashtable. Dot-source it: . "$PSScriptRoot\_env.ps1"
$RepoRoot = Split-Path $PSScriptRoot -Parent

function Read-DotEnv {
    $envFile = Join-Path $RepoRoot ".env"
    if (-not (Test-Path $envFile)) { throw ".env not found at $envFile. Copy .env.example to .env and fill it in." }
    $vals = @{}
    foreach ($line in Get-Content $envFile) {
        $t = $line.Trim()
        if ($t -eq "" -or $t.StartsWith("#")) { continue }
        $i = $t.IndexOf("=")
        if ($i -lt 1) { continue }
        $k = $t.Substring(0, $i).Trim()
        $v = $t.Substring($i + 1).Trim().Trim('"').Trim("'")
        $vals[$k] = $v
    }
    return $vals
}

function Get-EnvOr($vals, $key, $default) {
    if ($vals.ContainsKey($key) -and $vals[$key] -ne "") { return $vals[$key] }
    return $default
}

# Finds a Python that has the app's dependencies (same order launch.ps1 uses).
function Find-AppPython {
    foreach ($cand in @((Join-Path $RepoRoot ".venv\Scripts\python.exe"), "python", "py")) {
        if (Get-Command $cand -ErrorAction SilentlyContinue) {
            & $cand -c "import sqlalchemy, openai, dotenv" 2>$null
            if ($LASTEXITCODE -eq 0) { return $cand }
        }
    }
    throw "No Python with the app's packages found. Run: python scripts\setup.py"
}
