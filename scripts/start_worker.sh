#!/usr/bin/env bash
# Start command của Render Background Worker.
set -euo pipefail

: "${CELERY_BROKER_URL:?CELERY_BROKER_URL must be set}"

export PYTHONPATH="${PYTHONPATH:+${PYTHONPATH}:}src"

# Pool luồng: job ảnh món, quét bỏ lỡ liều và nhắc thuốc chủ yếu chờ mạng/DB; 8 luồng dùng chung
# một engine SQLAlchemy (adhoc-20261209-meal-suggestion-latency). Chỉnh bằng CELERY_CONCURRENCY.
exec celery --app drugtime.worker:celery_app worker --beat \
  --pool=threads --concurrency="${CELERY_CONCURRENCY:-8}" \
  --without-gossip --without-mingle \
  --loglevel="${CELERY_LOG_LEVEL:-INFO}"
