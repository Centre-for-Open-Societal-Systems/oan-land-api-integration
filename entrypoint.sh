#!/usr/bin/env bash
# One image, four roles. ROLE picks which process this container runs.
set -euo pipefail

ROLE="${ROLE:-worker}"

case "$ROLE" in
  api)
    # Operator UI + JSON API. Read-only against the registry; the only writes
    # are queue rows set back to 'pending' by a retry.
    exec uvicorn api:app \
      --host "${LAND_SVC_API_HOST:-0.0.0.0}" \
      --port "${LAND_SVC_API_PORT:-8000}"
    ;;
  worker)
    # Creates the control DB + schema on boot (worker_ready signal).
    exec celery -A celery_app.app worker \
      --loglevel="${LAND_SVC_LOG_LEVEL:-INFO}" \
      --concurrency="${LAND_SVC_WORKER_CONCURRENCY:-4}" \
      --queues="${LAND_SVC_LOOKUP_QUEUE:-land.lookup},${LAND_SVC_CONTROL_QUEUE:-land.control}"
    ;;
  beat)
    # Schedules land.enqueue and land.reclaim_stuck. Run exactly ONE, or the
    # queue is refreshed twice per cycle.
    python main.py init-db
    exec celery -A celery_app.app beat --loglevel="${LAND_SVC_LOG_LEVEL:-INFO}"
    ;;
  cli)
    exec python main.py "$@"
    ;;
  *)
    echo "Unknown ROLE '$ROLE' (expected: api | worker | beat | cli)" >&2
    exit 1
    ;;
esac
