$ErrorActionPreference = "Stop"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
}

$pgUser = if ($env:POSTGRES_USER) { $env:POSTGRES_USER } else { "smart_telework" }
$pgPass = if ($env:POSTGRES_PASSWORD) { $env:POSTGRES_PASSWORD } else { "change_me_local_only" }
$pgDb = if ($env:POSTGRES_DB) { $env:POSTGRES_DB } else { "smart_telework" }

Write-Host "Démarrage du conteneur PostgreSQL via Docker Compose..."
docker compose up -d db

$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    docker compose exec -T db pg_isready -U $pgUser -d $pgDb | Out-Null
    if ($LASTEXITCODE -eq 0) {
        $ready = $true
        break
    }
    Start-Sleep -Seconds 1
}

if (-not $ready) {
    throw "PostgreSQL n'a pas répondu dans le délai imparti."
}

Write-Host "Version PostgreSQL :"
docker compose exec -T db psql -U $pgUser -d $pgDb -c "SELECT version();"

$env:TEST_DATABASE_URL = "postgresql://${pgUser}:${pgPass}@127.0.0.1:5432/${pgDb}"
Write-Host "Exécution complète de pytest contre PostgreSQL..."
.\.venv\Scripts\pytest.exe
