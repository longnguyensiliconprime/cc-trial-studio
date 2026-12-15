#!/bin/sh
# App container: apply pending migrations, then serve with gunicorn.
set -e
python manage.py migrate --noinput
exec gunicorn config.wsgi:application --bind 0.0.0.0:8080 --workers 3 --threads 4 --timeout 60 \
  --access-logfile -
