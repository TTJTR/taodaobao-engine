#!/bin/sh
# Keep this file LF-only; it is the Linux container entrypoint.
set -eu

echo "Applying database migrations..."
alembic upgrade head

echo "Starting FastAPI application..."
# Docker forwards published ports via the container network interface.
default_host=127.0.0.1
if [ -f /.dockerenv ]; then
  default_host=0.0.0.0
fi
exec uvicorn app.main:app \
  --host "${APP_HOST:-$default_host}" \
  --port "${APP_PORT:-8000}" \
  --log-level "$(printf '%s' "${APP_LOG_LEVEL:-INFO}" | tr '[:upper:]' '[:lower:]')" \
  --no-access-log
