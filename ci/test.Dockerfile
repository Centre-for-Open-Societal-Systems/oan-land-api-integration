# The test suite, as CI runs it: the service's requirements as the service image installs them, plus
# the throwaway PostgreSQL, Redis and stub NRLAIS that tests/README.md describes, all in this one
# container (ci/run_tests.sh starts them). initdb refuses root. Debian 12 (bookworm): bullseye's
# security packages are gone from deb.debian.org, so apt-get fails there with 404s.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql redis-server curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
# httpx: FastAPI's TestClient (tests/test_api.py, test_registry.py, test_woreda_analytics.py); test-only.
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt "httpx==0.28.1"
COPY . .

RUN useradd --create-home tester && chown -R tester /app
USER tester

CMD ["sh", "ci/run_tests.sh"]
