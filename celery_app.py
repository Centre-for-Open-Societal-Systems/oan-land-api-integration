"""Celery application: Redis broker, queues, time limits, Beat schedule.

Settings that matter for this workload:
  - acks_late + prefetch 1: a killed worker's drain task is redelivered rather
    than lost, and one worker cannot hoard the queue.
  - visibility_timeout > task_time_limit: Redis has no ack protocol and
    redelivers anything not acked inside that window. A drain task is long
    (it works at the NRLAIS rate limit), so this must be generous.
  - no result store is needed for correctness: terminal state lives in
    land_lookup_queue, and a redelivered drain simply claims nothing.
"""

from __future__ import annotations

from celery import Celery
from celery.schedules import schedule
from kombu import Queue

from config import get_config

_config = get_config()

app = Celery("land_api_service")

app.conf.update(
    broker_url=_config.broker_url,
    result_backend=_config.result_backend,
    task_default_queue=_config.lookup_queue,
    task_queues=(
        Queue(_config.lookup_queue),
        Queue(_config.control_queue),
    ),
    task_routes={
        "land.drain": {"queue": _config.lookup_queue},
        "land.enqueue": {"queue": _config.control_queue},
        "land.reclaim_stuck": {"queue": _config.control_queue},
        "land.approvals": {"queue": _config.control_queue},
        "land.refresh_analytics": {"queue": _config.control_queue},
        "land.refresh_analytics": {"queue": _config.control_queue},
        "land.requeue": {"queue": _config.control_queue},
    },
    # Reliability
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_reject_on_worker_lost=True,
    task_soft_time_limit=_config.task_soft_time_limit,
    task_time_limit=_config.task_time_limit,
    broker_transport_options={
        "visibility_timeout": max(_config.task_time_limit * 2, 3600),
    },
    result_expires=3600,
    timezone="UTC",
    enable_utc=True,
    worker_concurrency=_config.worker_concurrency,
    imports=("tasks",),
)


if _config.beat_enabled:
    beat_schedule = {
        "enqueue-pending": {
            "task": "land.enqueue",
            "schedule": schedule(run_every=_config.enqueue_schedule_seconds),
            "options": {"queue": _config.control_queue},
        },
        "reclaim-stuck": {
            "task": "land.reclaim_stuck",
            "schedule": schedule(run_every=_config.reclaim_schedule_seconds),
            "options": {"queue": _config.control_queue},
        },
        "approvals": {
            "task": "land.approvals",
            "schedule": schedule(run_every=_config.approvals_schedule_seconds),
            "options": {"queue": _config.control_queue},
        },
        # keeps the dashboard's stored snapshot current
        "refresh-analytics": {
            "task": "land.refresh_analytics",
            "schedule": schedule(run_every=_config.analytics_schedule_seconds),
            "options": {"queue": _config.control_queue},
        },
    }
    # Opt-in: re-try land_ids NRLAIS did not know about last time. Off by
    # default because nothing changes until new parcels are published there.
    if _config.requeue_schedule_seconds > 0:
        beat_schedule["requeue-invalid"] = {
            "task": "land.requeue",
            "schedule": schedule(run_every=_config.requeue_schedule_seconds),
            "options": {"queue": _config.control_queue},
        }
    app.conf.beat_schedule = beat_schedule
