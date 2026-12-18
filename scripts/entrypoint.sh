#!/usr/bin/env sh
set -eu

echo "Application des migrations PostgreSQL..."
python manage.py migrate --noinput

echo "Initialisation de la table de cache PostgreSQL..."
python manage.py createcachetable

echo "Vérification de l'administrateur initial..."
python manage.py create_initial_admin --auto

echo "Collecte des fichiers statiques..."
python manage.py collectstatic --noinput

echo "Démarrage de Gunicorn sur le port ${PORT:-8000}..."
exec gunicorn smart_telework.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers "${WEB_CONCURRENCY:-2}" \
    --threads "${GUNICORN_THREADS:-4}" \
    --timeout 60 \
    --access-logfile - \
    --error-logfile -
