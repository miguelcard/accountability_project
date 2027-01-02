#!/bin/sh
# What the image runs when deployed. docker-compose overrides it with runserver for local development.
set -e

export DJANGO_SETTINGS_MODULE="${DJANGO_SETTINGS_MODULE:-accountability_project.settings.production}"

python manage.py migrate --noinput
python manage.py collectstatic --noinput

exec gunicorn accountability_project.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers "${WEB_CONCURRENCY:-2}" \
    --access-logfile -
