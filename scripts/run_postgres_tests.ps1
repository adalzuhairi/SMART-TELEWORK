$ErrorActionPreference = "Stop"

Write-Host "Démarrage du conteneur PostgreSQL via Docker Compose..."
docker compose up -d db

$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    docker compose exec -T db pg_isready -U smart_telework | Out-Null
    if ($LASTEXITCODE -eq 0) {
        $ready = $true
        break
    }
    Start-Sleep -Seconds 1
}

if (-not $ready) {
    throw "PostgreSQL n'a pas répondu dans le délai imparti."
}

$env:TEST_DATABASE_URL = "postgresql://smart_telework:change_me_local_only@localhost:5432/smart_telework"
Write-Host "Exécution complète de pytest contre PostgreSQL..."
.\.venv\Scripts\pytest.exe
