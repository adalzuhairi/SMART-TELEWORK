#!/usr/bin/env sh
set -eu

export POSTGRES_USER="${POSTGRES_USER:-smart_telework_test}"
export POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-test_only_local_password}"
export POSTGRES_DB="${POSTGRES_DB:-smart_telework_test}"
export POSTGRES_HOST_PORT="${POSTGRES_HOST_PORT:-55432}"

echo "Démarrage d'un conteneur PostgreSQL de test (127.0.0.1:${POSTGRES_HOST_PORT})..."
docker compose up -d --force-recreate db

echo "Attente de disponibilité de PostgreSQL..."
until docker compose exec -T db pg_isready -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" >/dev/null 2>&1; do
    sleep 1
done

echo "Exécution complète de pytest sur PostgreSQL..."
TEST_DATABASE_URL="postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@127.0.0.1:${POSTGRES_HOST_PORT}/${POSTGRES_DB}" pytest
