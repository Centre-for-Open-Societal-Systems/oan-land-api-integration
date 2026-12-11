"""Client for the NRLAIS public API (spec V1.2, /pub-api/v1).

V1.2 versions by path and has no `version` query parameter - the request is
GET {base}/parcel-data?<identifier>=<value>&data-depth=N with an api-key header,
and nothing else. The pre-V1.2 API this replaces sent ?version=v1 against a
separately configured endpoint path.

Only GET /v1/parcel-data is used. It accepts exactly one identifier
(upid | title-deed-no | adjudication-id | national-id), so a land_id that may be
either a UPID or an adjudication ID costs up to two requests: UPID first, then
adjudication ID when the UPID lookup 404s.
"""

from __future__ import annotations

import logging
import threading
import time

import requests

from pacer import RateLimitTimeout, get_pacer

_logger = logging.getLogger(__name__)

# lookup outcomes
FOUND = "found"            # parcel payload returned
NOT_FOUND = "not_found"    # definitive: no parcel for either identifier
AMBIGUOUS = "ambiguous"    # definitive: adjudication id matched >1 parcel (400)
ERROR = "error"            # transient: timeout, 5xx, 429 after retries

DEFAULT_IDENTIFIERS = ("upid", "adjudication-id")


class AuthError(Exception):
    """401/403 - key invalid, expired, or not allowed at this data depth."""


class Result:
    __slots__ = ("outcome", "parcel", "matched_by", "identifier", "http_status", "reason")

    def __init__(self, outcome, parcel=None, matched_by=None, identifier=None,
                 http_status=None, reason=None):
        self.outcome = outcome
        self.parcel = parcel
        self.matched_by = matched_by
        self.identifier = identifier
        self.http_status = http_status
        self.reason = reason

    def __repr__(self):
        return (f"Result({self.outcome}, matched_by={self.matched_by}, "
                f"http={self.http_status}, reason={self.reason!r})")


class NrlaisClient:
    def __init__(self, config, pacer=None):
        if not config.nrlais_base_url:
            raise ValueError("LAND_SVC_NRLAIS_BASE_URL is not set")
        if not config.nrlais_api_key:
            raise ValueError("LAND_SVC_NRLAIS_API_KEY is not set")
        self.url = f"{config.nrlais_base_url}{config.nrlais_parcel_path}"
        self.identifiers = tuple(getattr(config, "identifiers", None) or DEFAULT_IDENTIFIERS)
        # An identifier the key turns out not to be licensed for (spec 3: the
        # key controls which lookups it may make). Dropped for the rest of the
        # process rather than retried on every land_id.
        self._forbidden = set()
        # consecutive 401/403 per identifier; reset by any other response
        self._auth_failures = {}
        self.auth_failure_threshold = getattr(config, "auth_failure_threshold", 10)
        self.auth_retry_delay = getattr(config, "auth_retry_delay", 1)
        self.depth = config.data_depth
        self.timeout = config.http_timeout
        self.retries = config.http_retries
        self.max_wait = config.rate_limit_max_wait
        self.pacer = pacer if pacer is not None else get_pacer(config)
        self._local = threading.local()
        self._headers = {"api-key": config.nrlais_api_key, "Accept": "application/json"}

    @property
    def _session(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(self._headers)
            self._local.session = session
        return session

    def fetch_parcel(self, land_id):
        """Look up one land_id as a UPID, then as an adjudication ID."""
        usable = [i for i in self.identifiers if i not in self._forbidden]
        if not usable:
            raise AuthError(
                f"this API key may not use any configured identifier ({', '.join(self.identifiers)})"
            )
        definitive = Result(
            NOT_FOUND, identifier=usable[-1], http_status=404,
            reason="no parcel for this id as " + " or ".join(usable)
            + (f"; {', '.join(sorted(self._forbidden))} not permitted by this API key"
               if self._forbidden else ""),
        )
        for identifier in usable:
            result = self._request(identifier, land_id)
            if result.outcome == FOUND:
                result.matched_by = identifier
                return result
            if result.outcome == ERROR:
                # transient: don't spend the second identifier on a flaky call,
                # the whole land_id is retried later
                return result
            if result.outcome == AMBIGUOUS:
                definitive = result
            elif result.http_status in (401, 403):
                # "not licensed for this lookup" is more useful in the failure
                # ledger than a generic not-found
                definitive = result
        return definitive

    def _request(self, identifier, value):
        params = {identifier: value, "data-depth": str(self.depth)}
        backoff = 2.0

        for attempt in range(1, self.retries + 1):
            if not self.pacer.acquire(self.depth, self.max_wait):
                raise RateLimitTimeout(
                    f"no rate-limit headroom within {self.max_wait}s for {identifier}={value}"
                )
            try:
                response = self._session.get(self.url, params=params, timeout=self.timeout)
            except requests.exceptions.RequestException as exc:
                _logger.warning("%s=%s: %s (%s/%s)", identifier, value,
                                type(exc).__name__, attempt, self.retries)
                if attempt == self.retries:
                    return Result(ERROR, identifier=identifier,
                                  reason=f"{type(exc).__name__}: {exc}")
                time.sleep(backoff)
                backoff *= 2
                continue

            status = response.status_code

            if status not in (401, 403):
                self._auth_failures[identifier] = 0

            if status == 200:
                try:
                    parcel = (response.json() or {}).get("parcel")
                except ValueError:
                    return Result(NOT_FOUND, identifier=identifier, http_status=200,
                                  reason="200 response was not JSON")
                if parcel:
                    return Result(FOUND, parcel=parcel, identifier=identifier, http_status=200)
                return Result(NOT_FOUND, identifier=identifier, http_status=200,
                              reason="200 response carried no parcel")

            if status == 404:
                return Result(NOT_FOUND, identifier=identifier, http_status=404,
                              reason=_error_text(response) or "not found")

            if status == 400:
                reason = _error_text(response) or "bad request"
                if identifier == "adjudication-id":
                    # spec 5.1: a non-unique adjudication id is rejected, and
                    # batch export is the documented way to get all matches
                    return Result(AMBIGUOUS, identifier=identifier, http_status=400, reason=reason)
                return Result(NOT_FOUND, identifier=identifier, http_status=400, reason=reason)

            if status in (401, 403):
                # Retried like any other transient failure: this deployment
                # returns 401 intermittently for requests it otherwise serves.
                if attempt < self.retries:
                    _logger.warning("%s=%s: HTTP %s (%s/%s), retrying",
                                    identifier, value, status, attempt, self.retries)
                    time.sleep(self.auth_retry_delay)
                    continue

                streak = self._auth_failures.get(identifier, 0) + 1
                self._auth_failures[identifier] = streak
                text = _error_text(response)

                if streak < self.auth_failure_threshold:
                    # not yet enough evidence to call it a permission boundary;
                    # leave the land_id pending so the queue retries it later
                    return Result(ERROR, identifier=identifier, http_status=status,
                                  reason=f"HTTP {status} ({text}); "
                                         f"{streak} consecutive auth failures on {identifier}")

                # A sustained streak is a real boundary. On the first identifier
                # that means the key itself is rejected - stop the run. On a
                # later one it means the key is not licensed for that lookup:
                # drop it and continue with the ones that work.
                if identifier == self.identifiers[0]:
                    raise AuthError(
                        f"HTTP {status} for {identifier}={value} on {streak} consecutive "
                        f"attempts: {text}"
                    )
                if identifier not in self._forbidden:
                    self._forbidden.add(identifier)
                    _logger.warning(
                        "HTTP %s on %s lookups %s times running - treating this API key as "
                        "not licensed for them (%s). Continuing with %s; set "
                        "LAND_SVC_IDENTIFIERS to make this explicit.",
                        status, identifier, streak, text,
                        ", ".join(i for i in self.identifiers if i not in self._forbidden),
                    )
                return Result(NOT_FOUND, identifier=identifier, http_status=status,
                              reason=f"{identifier} lookup not permitted by this API key "
                                     f"(HTTP {status})")

            if status in (429, 503) or status >= 500:
                _logger.warning("%s=%s: HTTP %s (%s/%s)", identifier, value,
                                status, attempt, self.retries)
                if attempt == self.retries:
                    return Result(ERROR, identifier=identifier, http_status=status,
                                  reason=_error_text(response) or f"HTTP {status}")
                time.sleep(_retry_after(response, backoff))
                backoff *= 2
                continue

            return Result(ERROR, identifier=identifier, http_status=status,
                          reason=f"unexpected HTTP {status}")

        return Result(ERROR, identifier=identifier, reason="retries exhausted")


def _error_text(response):
    try:
        return (response.json() or {}).get("error", "")
    except ValueError:
        return response.text[:200]


def _retry_after(response, fallback):
    header = response.headers.get("Retry-After")
    if header:
        try:
            return min(float(header), 120.0)
        except ValueError:
            pass
    return fallback
