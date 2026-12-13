"""Celery end-to-end: real Redis broker, real worker, real beat."""
import os, subprocess, time

import psycopg2
import psycopg2.extras

import seed
from common import CELERY, ENV, PY, REDIS_CONTAINER, STUB_URL, SVC, q

WORKER_ENV = {
    **ENV,
    "LAND_SVC_BATCH_SIZE": "3",          # 8 land_ids -> drain must self-dispatch
    "LAND_SVC_WORKER_CONCURRENCY": "2",
    "LAND_SVC_RATE_LIMIT_WEIGHT_PER_MINUTE": "100000",
    "LAND_SVC_BEAT_ENABLED": "false",
    "LAND_SVC_MAX_ATTEMPTS": "2",
    "LAND_SVC_BACKOFF_SECONDS": "0",
}


def wait_for(predicate, timeout=90, what=""):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {what}")


def flush_broker():
    subprocess.run(["docker", "exec", REDIS_CONTAINER, "redis-cli", "FLUSHALL"],
                   capture_output=True)


import urllib.request
urllib.request.urlopen(f"{STUB_URL}/__reset?after=99").read()  # stub: A-BOOM keeps failing

seed.recreate_databases()
seed.seed_registry()
flush_broker()
subprocess.run([PY, "main.py", "init-db"], cwd=SVC, env=ENV, capture_output=True)

print("--- start worker ---")
worker = subprocess.Popen(
    [CELERY, "-A", "celery_app.app", "worker",
     "--loglevel=INFO", "--concurrency=2", "--queues=land.lookup,land.control"],
    cwd=SVC, env=WORKER_ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
try:
    wait_for(lambda: subprocess.run(
        [CELERY, "-A", "celery_app.app", "inspect", "ping"],
        cwd=SVC, env=WORKER_ENV, capture_output=True, text=True).returncode == 0,
        timeout=60, what="worker to come up")
    print("OK  worker online")

    print("--- call land.enqueue ---")
    called = subprocess.run(
        [CELERY, "-A", "celery_app.app", "call", "land.enqueue"],
        cwd=SVC, env=WORKER_ENV, capture_output=True, text=True)
    assert called.returncode == 0, called.stdout + called.stderr
    print("task id", called.stdout.strip())

    def terminal():
        rows = q("land_api_service_db",
                 "SELECT state, count(*) n FROM land_lookup_queue GROUP BY state")
        states = {r["state"]: r["n"] for r in rows}
        done = sum(n for s, n in states.items() if s in ("awaiting", "valid", "invalid", "dead", "skipped"))
        return states if done == 8 else None

    states = wait_for(terminal, timeout=120, what="all 8 land_ids to reach a terminal state")
    print("queue:", states)
    assert states.get("awaiting") == 4 and states.get("invalid") == 3 and states.get("dead") == 1, states
    print("OK  worker drained the queue (drain self-dispatched past one batch)")

    subprocess.run([PY, "main.py", "approvals"], cwd=SVC, env=ENV, check=True)
    by_id = {r["id"]: r for r in q("odoo_test", "SELECT * FROM g2p_land_information ORDER BY id")}
    assert by_id[1]["integration_status"] == "valid"
    assert by_id[2]["integration_status"] == "valid" and by_id[3]["integration_status"] == "valid"
    assert by_id[4]["integration_status"] == "invalid"
    assert by_id[6]["integration_status"] is None
    assert by_id[9]["integration_status"] == "valid"
    print("OK  registry writes from the worker path")

    failures = q("land_api_service_db",
                 "SELECT * FROM land_lookup_open_failures ORDER BY land_record_id")
    codes = {int(f["land_record_id"]): f["reason_code"] for f in failures}
    assert codes[4] == "not_found" and codes[6] == "http_error", codes
    assert all(f["land_id"] for f in failures)
    assert {f["farmer_id"] for f in failures} >= {"FR-0004"}, failures
    print("OK  failure ledger populated by the worker:", codes)

    print("--- rate pacer used Redis ---")
    keys = subprocess.run(["docker", "exec", REDIS_CONTAINER, "redis-cli", "KEYS",
                           "land-svc:nrlais:weight:*"], capture_output=True, text=True)
    assert keys.stdout.strip(), "expected a Redis weight-window key"
    print("OK  redis pacer key:", keys.stdout.strip().splitlines()[0])

    print("--- beat schedules land.enqueue ---")
    before = q("land_api_service_db", "SELECT count(*) n FROM land_lookup_run_log")[0]["n"]
    beat = subprocess.Popen(
        [CELERY, "-A", "celery_app.app", "beat", "--loglevel=INFO"],
        cwd=SVC, env={**WORKER_ENV, "LAND_SVC_BEAT_ENABLED": "true",
                      "LAND_SVC_ENQUEUE_SCHEDULE_SECONDS": "5",
                      "LAND_SVC_RECLAIM_SCHEDULE_SECONDS": "5"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        wait_for(lambda: q("land_api_service_db",
                           "SELECT count(*) n FROM land_lookup_run_log")[0]["n"] > before,
                 timeout=60, what="beat to trigger land.enqueue")
        print("OK  beat fired land.enqueue on schedule")
    finally:
        beat.terminate()
        beat.wait(timeout=20)
finally:
    worker.terminate()
    try:
        out, _ = worker.communicate(timeout=25)
    except subprocess.TimeoutExpired:
        worker.kill()
        out = ""
    tail = [line for line in (out or "").splitlines()
            if "Traceback" in line or "ERROR" in line or "CRITICAL" in line]
    if tail:
        print("\nworker errors:\n" + "\n".join(tail[:20]))
    assert not tail, "worker logged errors"

print("\ncelery e2e passed")
