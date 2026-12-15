# The test suite, as CI runs it: the service's requirements as the service image installs them, plus
# the throwaway PostgreSQL, Redis and stub NRLAIS that tests/README.md describes, all in this one
# container (ci/run_tests.sh starts them). initdb refuses root.
FROM python:3.12-slim-bullseye

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql redis-server curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt
COPY . .

RUN useradd --create-home tester && chown -R tester /app
USER tester

CMD ["sh", "ci/run_tests.sh"]
