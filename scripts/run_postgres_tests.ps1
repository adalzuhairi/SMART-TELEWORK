$ErrorActionPreference = "Stop"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
}

$pgUser = if ($env:POSTGRES_USER) { $env:POSTGRES_USER } else { "smart_telework_test" }
$pgPass = if ($env:POSTGRES_PASSWORD) { $env:POSTGRES_PASSWORD } else { "test_only_local_password" }
$pgDb = if ($env:POSTGRES_DB) { $env:POSTGRES_DB } else { "smart_telework_test" }
$pgPort = if ($env:POSTGRES_HOST_PORT) { $env:POSTGRES_HOST_PORT } else { "55432" }

$env:POSTGRES_USER = $pgUser
$env:POSTGRES_PASSWORD = $pgPass
$env:POSTGRES_DB = $pgDb
$env:POSTGRES_HOST_PORT = $pgPort

Write-Host "Démarrage du conteneur PostgreSQL de test (127.0.0.1:${pgPort}, base ${pgDb})..."
docker compose up -d --force-recreate db
if ($LASTEXITCODE -ne 0) {
    throw "Échec de 'docker compose up -d db' (vérifiez que Docker Desktop est bien démarré)."
}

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

$env:TEST_DATABASE_URL = "postgresql://${pgUser}:${pgPass}@127.0.0.1:${pgPort}/${pgDb}"
Write-Host "Exécution complète de pytest contre PostgreSQL..."
.\.venv\Scripts\pytest.exe
