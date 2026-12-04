release: python manage.py migrate --noinput && python manage.py collectstatic --noinput
web: gunicorn smart_telework.wsgi:application --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 60
