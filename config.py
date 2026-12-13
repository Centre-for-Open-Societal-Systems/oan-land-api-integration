"""Configuration for the NRLAIS land API service.

Everything is resolved from the environment. Two databases are involved and
they are kept strictly apart:

  - the CONTROL database, owned by this service (queue, failures, run log),
  - the ODOO database, which is only ever read for pending land records and
    written for enrichment results.
"""

from __future__ import annotations

import logging
import os

try:  # convenience for local CLI runs; containers get real env vars
    from dotenv import load_dotenv

    load_dotenv(override=False)
except ImportError:  # pragma: no cover
    pass


_logger = logging.getLogger(__name__)


def env_str(name, default=None, required=False):
    value = os.getenv(name)
    if value is None or not value.strip():
        if required:
            raise RuntimeError(f"Required environment variable {name} is not set")
        return default
    return value.strip()


def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_int(name, default):
    value = os.getenv(name)
    if not value or not value.strip():
        return default
    return int(value.strip())


def env_list(name, default=None):
    value = os.getenv(name)
    if value is None or not value.strip():
        return list(default or [])
    return [item.strip() for item in value.split(",") if item.strip()]


def env_int_list(name, default=None):
    value = os.getenv(name)
    if value is None or not value.strip():
        return list(default or [])
    return [int(item.strip()) for item in value.split(",") if item.strip()]


class Config:
    def __init__(self):
        # --- NRLAIS public API (/pub-api/v1) ---------------------------------
        self.nrlais_base_url = (env_str("LAND_SVC_NRLAIS_BASE_URL", "") or "").rstrip("/")
        self.nrlais_parcel_path = env_str("LAND_SVC_NRLAIS_PARCEL_PATH", "/parcel-data")
        self.nrlais_api_key = env_str("LAND_SVC_NRLAIS_API_KEY", "")
        # depth 3 = parcel + owners + geometry + titleDeedNo + rights + restrictions
        self.data_depth = env_int("LAND_SVC_DATA_DEPTH", 3)
        # Which identifiers a land_id is tried as, in order. The API key decides
        # which lookups it may make (spec 3), so a key licensed for UPID only
        # should list just "upid" rather than paying for a rejected second call.
        self.identifiers = env_list("LAND_SVC_IDENTIFIERS", ["upid", "adjudication-id"])
        self.http_timeout = env_int("LAND_SVC_HTTP_TIMEOUT", 30)
        # in-task retries for a single HTTP call; task-level retries are separate
        self.http_retries = env_int("LAND_SVC_HTTP_RETRIES", 3)
        # Some NRLAIS deployments answer 401 intermittently for requests they
        # also serve correctly. A single 401 therefore proves nothing: an
        # identifier is only treated as unavailable after this many consecutive
        # ones, and until then a 401 is retried like any other transient error.
        self.auth_failure_threshold = env_int("LAND_SVC_AUTH_FAILURE_THRESHOLD", 10)
        # A flaky 401 is a coin flip, not congestion: retry quickly at a fixed
        # delay rather than backing off exponentially the way a 5xx or 429 does.
        self.auth_retry_delay = env_int("LAND_SVC_AUTH_RETRY_DELAY", 1)

        # Rate limits are enforced per API key by request *weight*: a
        # parcel-data call weighs its data-depth, so a depth-3 lookup costs 3
        # and a upid-miss + adjudication-id retry costs 6. This is the weight
        # budget per minute, shared across every worker via Redis.
        self.rate_limit_weight_per_minute = env_int(
            "LAND_SVC_RATE_LIMIT_WEIGHT_PER_MINUTE", 180
        )
        self.rate_limit_key = env_str("LAND_SVC_RATE_LIMIT_KEY", "land-svc:nrlais:weight")
        # Minimum seconds between requests, fleet-wide. NRLAIS rejects requests
        # that arrive too close together and reports it as 401, so a per-minute
        # cap alone is not enough - it would let the whole budget go out as one
        # burst. Measured on NRLAIS: 2s clean, 1s loses half.
        self.min_request_interval = float(env_str("LAND_SVC_MIN_REQUEST_INTERVAL", "0") or 0)
        # How long a task waits for rate-limit headroom before giving the slot
        # back to the queue (retried later rather than blocking a worker).
        self.rate_limit_max_wait = env_int("LAND_SVC_RATE_LIMIT_MAX_WAIT", 90)

        # --- field mapping ----------------------------------------------------
        # Which data points land in which registry columns, plus the registry
        # schema itself, live in this YAML file - not in code. Mount it as a
        # ConfigMap to change the mapping without rebuilding the image.
        self.mapping_file = env_str("LAND_SVC_MAPPING_FILE")

        # --- control database (this service's own tables) --------------------
        self.control_database_url = env_str("LAND_SVC_CONTROL_DATABASE_URL")
        self.control_pg_host = env_str("LAND_SVC_CONTROL_PGHOST", "localhost")
        self.control_pg_port = env_int("LAND_SVC_CONTROL_PGPORT", 5432)
        self.control_pg_database = env_str("LAND_SVC_CONTROL_PGDATABASE", "land_api_service_db")
        self.control_pg_user = env_str("LAND_SVC_CONTROL_PGUSER", "postgres")
        self.control_pg_password = env_str("LAND_SVC_CONTROL_PGPASSWORD", "")
        # Create the control database on first boot if it is missing.
        self.control_auto_create = env_bool("LAND_SVC_CONTROL_AUTO_CREATE", True)

        # --- registry database: read-only login on the land view -------------
        self.odoo_database_url = env_str("LAND_SVC_ODOO_DATABASE_URL")
        self.odoo_pg_host = env_str("LAND_SVC_ODOO_PGHOST", "localhost")
        self.odoo_pg_port = env_int("LAND_SVC_ODOO_PGPORT", 5432)
        self.odoo_pg_database = env_str("LAND_SVC_ODOO_PGDATABASE", "")
        self.odoo_pg_user = env_str("LAND_SVC_ODOO_PGUSER", "")
        self.odoo_pg_password = env_str("LAND_SVC_ODOO_PGPASSWORD", "")

        # --- registry write side: Partner API, signed RS256 -------------------
        self.partner_api_url = env_str("LAND_SVC_PARTNER_API_URL", "").rstrip("/")
        self.partner_data_model = env_str("LAND_SVC_PARTNER_DATA_MODEL", "NRLAIS_LAND_UPDATE")
        self.partner_sender_id = env_str("LAND_SVC_PARTNER_SENDER_ID", "nrlais-land-partner")
        self.partner_signing_kid = env_str("LAND_SVC_PARTNER_SIGNING_KID", "")
        # PEM; newlines may be written as \n so the key fits on one .env line
        self.partner_signing_private_key_pem = env_str(
            "LAND_SVC_PARTNER_SIGNING_PRIVATE_KEY_PEM", "").replace("\\n", "\n")

        # --- registry change request status: Staff API, read only -------------
        self.staff_api_url = env_str("LAND_SVC_STAFF_API_URL", "").rstrip("/")
        self.keycloak_token_url = env_str("LAND_SVC_KEYCLOAK_TOKEN_URL", "")
        self.keycloak_client_id = env_str("LAND_SVC_KEYCLOAK_CLIENT_ID", "")
        self.keycloak_client_secret = env_str("LAND_SVC_KEYCLOAK_CLIENT_SECRET", "")

        # --- nrlais-approver: approves this service's own change requests -----
        self.approver_enabled = env_bool("LAND_SVC_APPROVER_ENABLED", False)
        self.awe_url = env_str("LAND_SVC_AWE_URL", "").rstrip("/")
        self.approver_token_url = env_str("LAND_SVC_APPROVER_TOKEN_URL", "")
        self.approver_client_id = env_str("LAND_SVC_APPROVER_CLIENT_ID", "nrlais-approver")
        self.approver_client_secret = env_str("LAND_SVC_APPROVER_CLIENT_SECRET", "")
        self.approvals_schedule_seconds = env_int("LAND_SVC_APPROVALS_SCHEDULE_SECONDS", 60)

        # --- POST /v1/lookups: the key the registry sends as X-API-Key --------
        self.lookup_api_key = env_str("LAND_SVC_LOOKUP_API_KEY", "")

        # --- woreda scope -----------------------------------------------------
        # Comma-separated woreda codes or names. Empty (the default) means every
        # woreda. How a land record resolves to a woreda is declared in
        # mapping.yaml under `woreda:`.
        self.woreda = env_list("LAND_SVC_WOREDA")

        # --- analytics --------------------------------------------------------
        # The dashboard reads a stored snapshot instead of aggregating ~1M queue
        # rows per page load. Beat refreshes it on this interval.
        self.analytics_schedule_seconds = env_int("LAND_SVC_ANALYTICS_SCHEDULE_SECONDS", 120)
        # A snapshot older than this is recomputed on demand by the API.
        self.analytics_max_age_seconds = env_int("LAND_SVC_ANALYTICS_MAX_AGE_SECONDS", 900)
        self.analytics_keep = env_int("LAND_SVC_ANALYTICS_KEEP", 200)

        # --- queue behaviour --------------------------------------------------
        # Rows are enqueued NULL-first: land records never attempted before are
        # processed ahead of ones a previous run marked invalid.
        self.enqueue_include_invalid = env_bool("LAND_SVC_ENQUEUE_INCLUDE_INVALID", True)
        self.enqueue_limit = env_int("LAND_SVC_ENQUEUE_LIMIT", 0)  # 0 = no cap
        # Workers pull: each drain task claims a batch and re-dispatches itself
        # while work remains, so no land_id list ever sits in the broker and a
        # duplicate delivery finds nothing to claim.
        self.max_parallel_drains = env_int("LAND_SVC_MAX_PARALLEL_DRAINS", 8)
        self.batch_size = env_int("LAND_SVC_BATCH_SIZE", 50)
        self.max_attempts = env_int("LAND_SVC_MAX_ATTEMPTS", 4)
        self.backoff_seconds = env_int_list("LAND_SVC_BACKOFF_SECONDS", [60, 300, 1800])
        # a land whose farmer already has an open change request waits this long
        self.deferred_backoff_seconds = env_int("LAND_SVC_DEFERRED_BACKOFF_SECONDS", 3600)
        self.claim_timeout_minutes = env_int("LAND_SVC_CLAIM_TIMEOUT_MINUTES", 15)

        # --- celery -----------------------------------------------------------
        self.broker_url = env_str("LAND_SVC_BROKER_URL", "redis://localhost:6379/0")
        self.result_backend = env_str("LAND_SVC_RESULT_BACKEND", self.broker_url)
        self.beat_enabled = env_bool("LAND_SVC_BEAT_ENABLED", True)
        self.enqueue_schedule_seconds = env_int("LAND_SVC_ENQUEUE_SCHEDULE_SECONDS", 3600)
        self.reclaim_schedule_seconds = env_int("LAND_SVC_RECLAIM_SCHEDULE_SECONDS", 300)
        # 0 = disabled; invalid rows are otherwise retried only via the CLI or
        # the next enqueue cycle.
        self.requeue_schedule_seconds = env_int("LAND_SVC_REQUEUE_SCHEDULE_SECONDS", 0)
        # A drain task works through batch_size land_ids at the pace the rate
        # limiter allows, so the limits are minutes, not seconds.
        self.task_soft_time_limit = env_int("LAND_SVC_TASK_SOFT_TIME_LIMIT", 900)
        self.task_time_limit = env_int("LAND_SVC_TASK_TIME_LIMIT", 1200)
        self.worker_concurrency = env_int("LAND_SVC_WORKER_CONCURRENCY", 4)
        self.lookup_queue = env_str("LAND_SVC_LOOKUP_QUEUE", "land.lookup")
        self.control_queue = env_str("LAND_SVC_CONTROL_QUEUE", "land.control")

        # --- api / ui ---------------------------------------------------------
        self.api_host = env_str("LAND_SVC_API_HOST", "0.0.0.0")
        self.api_port = env_int("LAND_SVC_API_PORT", 8000)

        self.log_level = env_str("LAND_SVC_LOG_LEVEL", "INFO")
        self.dry_run = env_bool("LAND_SVC_DRY_RUN", False)

    def backoff_for(self, attempts):
        """Seconds to wait before retry number ``attempts`` (1-based)."""
        if not self.backoff_seconds:
            return 60
        index = min(max(attempts, 1) - 1, len(self.backoff_seconds) - 1)
        return self.backoff_seconds[index]

    def validate(self):
        missing = [
            name for name, value in {
                "LAND_SVC_NRLAIS_BASE_URL": self.nrlais_base_url,
                "LAND_SVC_NRLAIS_API_KEY": self.nrlais_api_key,
                "LAND_SVC_PARTNER_API_URL": self.partner_api_url,
                "LAND_SVC_PARTNER_SIGNING_KID": self.partner_signing_kid,
                "LAND_SVC_PARTNER_SIGNING_PRIVATE_KEY_PEM": self.partner_signing_private_key_pem,
            }.items() if not value
        ]
        if missing:
            raise RuntimeError("Missing required env vars: %s" % ", ".join(missing))
        if not (self.odoo_database_url or (self.odoo_pg_database and self.odoo_pg_user)):
            raise RuntimeError(
                "Odoo DB is not configured: set LAND_SVC_ODOO_DATABASE_URL or "
                "LAND_SVC_ODOO_PGDATABASE/PGUSER"
            )
        self._validate_base_url()
        # surfaces a bad mapping file at startup, not mid-run
        from mapping import get_mapping

        get_mapping(self.mapping_file)
        return True

    def _validate_base_url(self):
        """Reject the pre-V1.2 URL shape.

        Spec V1.2 puts the version in the path (base path /pub-api/v1) and has
        no `version` query parameter; the older API took ?version=v1 against a
        configured endpoint. The narlis_integration row in Odoo still holds
        that old endpoint, so it must not be copied over verbatim.
        """
        url = self.nrlais_base_url
        if "?" in url or "version=" in url:
            raise RuntimeError(
                f"LAND_SVC_NRLAIS_BASE_URL={url!r} carries a query string. Spec V1.2 "
                "versions by path (/pub-api/v1) and has no `version` parameter - that "
                "is the old API's shape. Use https://<host>/pub-api/v1"
            )
        if url.rstrip("/").endswith(self.nrlais_parcel_path.strip("/")):
            raise RuntimeError(
                f"LAND_SVC_NRLAIS_BASE_URL={url!r} already ends with the endpoint path; "
                f"it would be requested twice. Set the base to https://<host>/pub-api/v1 "
                f"and leave LAND_SVC_NRLAIS_PARCEL_PATH as {self.nrlais_parcel_path!r}"
            )
        if url and not url.rstrip("/").split("/")[-1].startswith("v"):
            _logger.warning(
                "LAND_SVC_NRLAIS_BASE_URL=%r does not end in a version segment. "
                "Spec V1.2 base path is /pub-api/v1 (or /v1 where the gateway maps "
                "/pub-api itself).", url,
            )

    def describe(self):
        return {
            "data_depth": self.data_depth,
            "identifiers": self.identifiers,
            "auth_failure_threshold": self.auth_failure_threshold,
            "min_request_interval": self.min_request_interval,
            "mapping_file": self.mapping_file or "mapping.yaml",
            "rate_limit_weight_per_minute": self.rate_limit_weight_per_minute,
            "max_attempts": self.max_attempts,
            "backoff_seconds": self.backoff_seconds,
            "batch_size": self.batch_size,
            "max_parallel_drains": self.max_parallel_drains,
            "enqueue_include_invalid": self.enqueue_include_invalid,
            "woreda": self.woreda or "all",
            "dry_run": self.dry_run,
        }


_CONFIG = None


def get_config():
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = Config()
    return _CONFIG


def reset_config():
    """Test hook: drop the cached config so env changes take effect."""
    global _CONFIG
    _CONFIG = None
