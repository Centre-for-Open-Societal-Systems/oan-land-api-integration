#!/bin/sh
# Runs every suite in tests/ against a throwaway PostgreSQL, Redis and stub NRLAIS, started here on
# the ports tests/common.py expects. Used by ci/test.Dockerfile; any failing suite fails the run.
set -eu
cd "$(dirname "$0")/.."
# Several suites import the service modules (api, nrlais, pacer, ...) directly: the repository root.
export PYTHONPATH="$(pwd)${PYTHONPATH:+:$PYTHONPATH}"

PG_PORT=${TEST_PG_PORT:-55432}
REDIS_PORT=${TEST_REDIS_PORT:-56379}
STUB_PORT=${STUB_PORT:-58080}
work=$(mktemp -d)

pg_bin=$(ls -d /usr/lib/postgresql/*/bin | sort -V | tail -n 1)
"$pg_bin/initdb" -D "$work/pg" -U postgres --auth=trust >/dev/null
"$pg_bin/pg_ctl" -D "$work/pg" -l "$work/pg.log" -w \
    -o "-p $PG_PORT -k $work -c listen_addresses=127.0.0.1" start >/dev/null
redis-server --port "$REDIS_PORT" --bind 127.0.0.1 --save '' --daemonize yes \
    --logfile "$work/redis.log" --dir "$work"
python tests/stub_api.py "$STUB_PORT" >"$work/stub.log" 2>&1 &
stub=$!

stop() {
    kill "$stub" 2>/dev/null || true
    redis-cli -p "$REDIS_PORT" shutdown nosave >/dev/null 2>&1 || true
    "$pg_bin/pg_ctl" -D "$work/pg" -m immediate stop >/dev/null 2>&1 || true
}
trap stop EXIT

for _ in $(seq 1 30); do
    curl -s -o /dev/null "http://127.0.0.1:$STUB_PORT/" && break
    sleep 1
done

failed=""
for suite in tests/test_*.py; do
    echo "=== $suite"
    if ! python "$suite"; then
        failed="$failed $suite"
    fi
done

if [ -n "$failed" ]; then
    echo "FAILED:$failed" >&2
    echo "--- stub log" >&2
    tail -n 50 "$work/stub.log" >&2 || true
    exit 1
fi
echo "all suites passed"
