# Tests

Two end-to-end suites against a throwaway Postgres, a throwaway Redis and a stub
NRLAIS server. Nothing is mocked inside the service: real SQL, real Celery, real
broker. No production credentials are involved.

```bash
# 1. disposable infrastructure
docker run -d --name land-api-pg    -e POSTGRES_PASSWORD=postgres -p 55432:5432 postgres:15
docker run -d --name land-api-redis -p 56379:6379 redis:7-alpine

# 2. the stub NRLAIS API
python tests/stub_api.py 58080 &

# 3. run them (from the service root, with requirements.txt and httpx installed;
#    some suites import the service modules, hence PYTHONPATH). ci/run_tests.sh runs
#    every tests/test_*.py like this, without Docker.
export PYTHONPATH=.
python tests/test_cli.py       # init-db, preview, enqueue, run, status, failures, requeue
python tests/test_celery.py    # real worker + beat over Redis
python tests/test_mapping.py   # the YAML mapping actually drives the writes

# 4. clean up
docker rm -f land-api-pg land-api-redis
```

`test_mapping.py` runs the same pipeline twice over the same seeded data —
once with the shipped `mapping.yaml`, once with an alternate one that changes
the area unit, drops a data point and renames the status values — and asserts
the writes differ accordingly. That is what proves the mapping is configuration
rather than decoration.

`tests/seed.py` recreates `odoo_test` (a minimal `g2p_land_information` +
`res_partner`) before each run; the control database is created by the service
itself, which is one of the things the CLI suite asserts.

The seeded rows cover each outcome the service has to distinguish:

| land_id | what it exercises |
|---|---|
| `U-DIRECT` | matched by UPID on the first request |
| `A-FALLBACK` | 404 as UPID, matched as adjudication ID; two land records share it, so it must cost one lookup |
| `A-MISSING` | 404 on both identifiers → `invalid` |
| `A-AMBIG` | 400 "Multiple parcels match adjudication id" → `invalid` |
| `A-BOOM` | 500 → retried, record left pending, `dead` after max attempts, then recovers |
| `U-NOGEOM` | parcel with no `geometryWkt` → valid, `missing_geometry` logged |
| `U-BADGEOM` | unparseable WKT → valid, `geometry_error` logged |
| `  U-DIRECT  ` | whitespace variant, must collapse into the same lookup |
| `''` | blank land_id, never queued |
| `A-INVALID-ONLY` | all its records already `invalid` → queued at priority 1, behind never-attempted ones |
