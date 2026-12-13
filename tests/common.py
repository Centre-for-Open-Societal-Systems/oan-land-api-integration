"""Shared test config: service paths, env, DB helper.

Everything points at the throwaway Postgres/Redis described in tests/README.md.
Override with TEST_PG_HOST/TEST_PG_PORT/TEST_REDIS_PORT/STUB_PORT if your
containers use different ports.
"""

import json
import os
import subprocess
import sys

import psycopg2
import psycopg2.extras
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

SVC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.environ.get("TEST_PYTHON", sys.executable)
CELERY = os.path.join(os.path.dirname(PY), "celery")

STUB_PORT = int(os.environ.get("STUB_PORT", "58080"))
PG_HOST = os.environ.get("TEST_PG_HOST", "127.0.0.1")
PG_PORT = int(os.environ.get("TEST_PG_PORT", "55432"))
REDIS_PORT = int(os.environ.get("TEST_REDIS_PORT", "56379"))
REDIS_CONTAINER = os.environ.get("TEST_REDIS_CONTAINER", "land-api-redis")

STUB_URL = f"http://127.0.0.1:{STUB_PORT}"

ENV = {
    **os.environ,
    "LAND_SVC_NRLAIS_BASE_URL": f"{STUB_URL}/pub-api/v1",
    "LAND_SVC_NRLAIS_API_KEY": "test-key",
    "LAND_SVC_RATE_LIMIT_WEIGHT_PER_MINUTE": "100000",
    "LAND_SVC_HTTP_RETRIES": "1",
    "LAND_SVC_MAX_ATTEMPTS": "2",
    "LAND_SVC_BACKOFF_SECONDS": "0",
    "LAND_SVC_BATCH_SIZE": "3",
    "LAND_SVC_BROKER_URL": f"redis://127.0.0.1:{REDIS_PORT}/0",
    "LAND_SVC_CONTROL_PGHOST": PG_HOST, "LAND_SVC_CONTROL_PGPORT": str(PG_PORT),
    "LAND_SVC_CONTROL_PGUSER": "postgres", "LAND_SVC_CONTROL_PGPASSWORD": "postgres",
    "LAND_SVC_CONTROL_PGDATABASE": "land_api_service_db",
    "LAND_SVC_ODOO_PGHOST": PG_HOST, "LAND_SVC_ODOO_PGPORT": str(PG_PORT),
    "LAND_SVC_ODOO_PGUSER": "postgres", "LAND_SVC_ODOO_PGPASSWORD": "postgres",
    "LAND_SVC_ODOO_PGDATABASE": "odoo_test",
    # the stub plays the Gen2 registry's Partner API, Staff API, Keycloak and AWE
    "LAND_SVC_PARTNER_API_URL": STUB_URL, "LAND_SVC_STAFF_API_URL": STUB_URL,
    "LAND_SVC_AWE_URL": STUB_URL, "LAND_SVC_APPROVER_ENABLED": "true",
    "LAND_SVC_KEYCLOAK_TOKEN_URL": f"{STUB_URL}/token",
    "LAND_SVC_APPROVER_TOKEN_URL": f"{STUB_URL}/token",
    "LAND_SVC_PARTNER_SIGNING_KID": "test-kid",
    "LAND_SVC_PARTNER_SIGNING_PRIVATE_KEY_PEM": SIGNING_KEY.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode(),
    "LAND_SVC_LOOKUP_API_KEY": "test-lookup-key",
}


def cli(*args, expect_ok=True, settle=True):
    out = subprocess.run([PY, "main.py", *args], cwd=SVC, env=ENV,
                         capture_output=True, text=True)
    if expect_ok and out.returncode != 0:
        raise AssertionError(f"{args} failed:\n{out.stdout}\n{out.stderr}")
    if args[0] == "run" and settle:
        cli("approvals")  # settle the change requests the run created
    return out


def q(dbname, sql, params=None, commit=False):
    conn = psycopg2.connect(host=PG_HOST, port=PG_PORT, user="postgres",
                            password="postgres", dbname=dbname)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
            if commit:
                conn.commit()
            return rows
    finally:
        conn.close()


def first_json(text):
    """The first JSON object printed by a CLI command."""
    start = text.index("{")
    return json.JSONDecoder().raw_decode(text[start:])[0]
