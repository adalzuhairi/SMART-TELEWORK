#!/usr/bin/env sh
set -eu

echo "Démarrage d'un conteneur PostgreSQL de test..."
docker compose up -d db

echo "Attente de disponibilité de PostgreSQL..."
until docker compose exec -T db pg_isready -U smart_telework >/dev/null 2>&1; do
    sleep 1
done

echo "Exécution complète de pytest sur PostgreSQL..."
TEST_DATABASE_URL="postgresql://smart_telework:change_me_local_only@localhost:5432/smart_telework" pytest
