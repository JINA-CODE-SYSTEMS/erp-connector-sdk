"""Reusable GraphQL transport.

:mod:`erp_connector_sdk.toolkit.http` is REST/TLS-only. This module gives every
GraphQL connector a shared, thin ``POST {query, variables}`` transport instead
of each one hand-rolling ``requests.post`` + JSON parsing + backoff.
Deliberately ERP-agnostic: no ERP's field names, endpoints or schema knowledge
lives here; that stays in the connector's own client. Isolated from the REST
helpers (single endpoint, always-POST, GraphQL error envelope) rather than
bolted onto them.

Error handling follows the GraphQL-over-HTTP convention: an HTTP 200 can
still carry a top-level ``errors[]`` array alongside (or instead of)
``data``. Each error's ``extensions.code`` (when present) is surfaced on the
raised :class:`GraphQLError` so callers can branch on a stable machine code
rather than parsing prose ``message`` text.

Transport-level (HTTP 429/5xx) failures retry with exponential backoff. Page
size is capped client-side (``max_page_size``, default 150) and rate limiting
is defensive-by-design via the shared
:class:`erp_connector_sdk.toolkit.rate_limiter.RateLimiter`: the first ERP built
on this client publishes no limits, so every connector built on it
throttles itself conservatively rather than discovering the ceiling via a
flurry of 429s.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import requests

from erp_connector_sdk._compat import _UNSET, refuse_removed_keyword
from erp_connector_sdk.toolkit.http import secure_session
from erp_connector_sdk.toolkit.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

#: Conservative default page-size cap for any GraphQL connector built on this
#: client (the first ERP's own ceiling is unpublished; a connector may pass a
#: tighter cap via ``max_page_size``, never a looser one without evidence).
DEFAULT_MAX_PAGE_SIZE = 150

_HTTP_TIMEOUT_SECONDS = 30
_MAX_RETRIES = 5
_INITIAL_BACKOFF_SECONDS = 1.0
_MAX_BACKOFF_SECONDS = 60.0

#: HTTP statuses worth retrying with backoff (rate limit + transient server
#: errors). A plain 4xx (malformed query, auth failure) is not retried — it
#: will not succeed on a second attempt.
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


class GraphQLError(RuntimeError):
    """One or more top-level ``errors[]`` entries from a 200 GraphQL response.

    ``codes`` collects every non-empty ``errors[].extensions.code`` seen, so
    a caller can branch on a stable machine code (e.g. an ``UNAUTHENTICATED``
    / ``FORBIDDEN`` / ``THROTTLED`` extension code) instead of pattern
    matching the human-readable ``message`` text.
    """

    def __init__(
        self,
        message: str,
        *,
        errors: list[dict[str, Any]] | None = None,
        status_code: int = 0,
    ) -> None:
        super().__init__(message)
        self.errors = errors or []
        self.status_code = status_code
        self.codes: list[str] = [
            str(e["extensions"]["code"])
            for e in self.errors
            if isinstance(e, dict) and isinstance(e.get("extensions"), dict) and e["extensions"].get("code")
        ]

    def has_code(self, code: str) -> bool:
        """True if *code* appears in any error's ``extensions.code``."""
        return code in self.codes


class GraphQLTransportError(GraphQLError):
    """The HTTP layer itself failed: network error, non-200 with no
    parseable GraphQL error body, non-JSON response, or exhausted 429/5xx
    retries. Distinct from :class:`GraphQLError` (a well-formed 200 response
    that carries ``errors[]``) so callers can tell "the server told us no"
    apart from "we couldn't even reach the server"."""


class GraphQLClient:
    """Thin ``POST {query, variables}`` client over :func:`secure_session`.

    Construct one per ERP endpoint + credential scope. Every GraphQL-only
    connector builds a thin ERP-specific
    wrapper on top of this rather than reimplementing POST + error parsing +
    backoff + rate limiting per connector.
    """

    def __init__(
        self,
        endpoint: str,
        *,
        headers_provider: Callable[[], dict[str, str]],
        max_page_size: int = DEFAULT_MAX_PAGE_SIZE,
        rate_limiter: RateLimiter | None = None,
        timeout: float = _HTTP_TIMEOUT_SECONDS,
        max_retries: int = _MAX_RETRIES,
        connector_type: str = "graphql",
        connection_id: str | None = None,
        tenant_connector_id: Any = _UNSET,
    ) -> None:
        """``tenant_connector_id=``, ``connection_id``'s spelling before 0.4.0,
        stopped being accepted in 0.8.0: passing it raises ``TypeError``."""
        refuse_removed_keyword("connection_id", "tenant_connector_id", tenant_connector_id)
        connection_id = connection_id or "default"
        if not endpoint:
            raise ValueError("GraphQLClient requires a non-empty endpoint.")
        self._endpoint = endpoint
        self._headers_provider = headers_provider
        self._max_page_size = max(1, max_page_size)
        self._timeout = timeout
        self._max_retries = max(1, max_retries)
        self._session = secure_session()
        # Defensive client-side throttle (the first ERP here publishes no RPM/quota).
        # A caller with a documented limit can pass its own `rate_limiter`;
        # otherwise this falls back to RateLimiter's FALLBACK_RATE_LIMIT.
        self._rate_limiter = rate_limiter or RateLimiter(connector_type, connection_id, rpm=None)

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def max_page_size(self) -> int:
        return self._max_page_size

    def clamp_page_size(self, requested: int) -> int:
        """Clamp *requested* to this client's page-size cap (floor of 1)."""
        return max(1, min(requested, self._max_page_size))

    def execute(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        operation_name: str | None = None,
    ) -> dict[str, Any]:
        """POST ``{query, variables}`` and return the response's ``data`` object.

        Raises :class:`GraphQLError` for any non-empty top-level ``errors[]``
        — including the GraphQL "partial success" case (200 + both ``data``
        and ``errors``), treated here as a hard failure so a caller never
        silently proceeds on partial data; a caller that specifically wants
        partial-data tolerance can catch ``GraphQLError`` and read
        ``.errors``/``.codes`` itself.

        Raises :class:`GraphQLTransportError` on a network failure, a non-200
        with no parseable body, a non-JSON response, or exhausted 429/5xx
        retries.
        """
        body: dict[str, Any] = {"query": query, "variables": variables or {}}
        if operation_name:
            body["operationName"] = operation_name

        backoff = _INITIAL_BACKOFF_SECONDS
        last_exc: Exception | None = None

        for attempt in range(self._max_retries):
            self._rate_limiter.acquire()
            try:
                resp = self._session.post(
                    self._endpoint,
                    json=body,
                    headers={
                        **self._headers_provider(),
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                last_exc = exc
                logger.warning(
                    "GraphQL POST %s failed (attempt %d/%d): %s",
                    self._endpoint,
                    attempt + 1,
                    self._max_retries,
                    exc,
                )
                time.sleep(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF_SECONDS)
                continue

            if resp.status_code in _RETRYABLE_STATUSES:
                self._rate_limiter.notify_rate_limited()
                if attempt == self._max_retries - 1:
                    raise GraphQLTransportError(
                        f"GraphQL {self._endpoint} -> HTTP {resp.status_code} (retries exhausted): {resp.text[:400]}",
                        status_code=resp.status_code,
                    )
                retry_after_hdr = resp.headers.get("Retry-After")
                sleep_for = float(retry_after_hdr) if retry_after_hdr else backoff
                logger.warning(
                    "GraphQL %s -> HTTP %d — backoff %.1fs (attempt %d/%d)",
                    self._endpoint,
                    resp.status_code,
                    sleep_for,
                    attempt + 1,
                    self._max_retries,
                )
                time.sleep(sleep_for)
                backoff = min(backoff * 2, _MAX_BACKOFF_SECONDS)
                continue

            if resp.status_code != 200:
                raise GraphQLTransportError(
                    f"GraphQL {self._endpoint} -> HTTP {resp.status_code}: {resp.text[:400]}",
                    status_code=resp.status_code,
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise GraphQLTransportError(f"GraphQL {self._endpoint} returned non-JSON response") from exc

            errors = payload.get("errors")
            if errors:
                messages = "; ".join(e.get("message", "") for e in errors if isinstance(e, dict))
                raise GraphQLError(
                    f"GraphQL {self._endpoint} error: {messages}",
                    errors=errors,
                    status_code=200,
                )

            return payload.get("data") or {}

        raise GraphQLTransportError(f"GraphQL {self._endpoint} -> exhausted retries: {last_exc}") from last_exc
