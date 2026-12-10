#!/bin/bash
# Coolify/Docker entrypoint: run migrations, collectstatic, then gunicorn

set +e
echo "Running migrations..."
python manage.py migrate --noinput 2>&1 || true
echo "Collecting static files..."
python manage.py collectstatic --noinput 2>&1 || true
set -e

PORT=${PORT:-8000}
echo "Starting gunicorn on port $PORT"
exec gunicorn backend.wsgi:application --config gunicorn.conf.py
