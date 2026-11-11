"""
Issue #109 — NFR-08: Secure HTTP transport layer.

Provides a ``requests.Session`` and ``httpx`` transport pre-configured
to enforce **TLS 1.2+** on all outbound connections.  Every ERP client
and callback poster MUST use these instead of bare ``requests``/``httpx``.

Usage::

    from erp_connector_sdk.toolkit.http import secure_session, secure_httpx_post

    # requests-based (BC client, etc.)
    session = secure_session()
    resp = session.get("https://api.example.com/data")

    # httpx one-shot (webhook callbacks)
    resp = secure_httpx_post(url, json=payload, headers=headers, timeout=10)
"""

from __future__ import annotations

import ssl
from typing import Any

import certifi
import httpx
import requests
from urllib3.util.ssl_ import create_urllib3_context


def _tls12_ssl_context() -> ssl.SSLContext:
    """Return an SSLContext enforcing TLS 1.2 as minimum version."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.load_verify_locations(certifi.where())
    return ctx


# ── requests adapter (TLS 1.2+) ─────────────────────────


class _TLS12Adapter(requests.adapters.HTTPAdapter):
    """Transport adapter that pins TLS >= 1.2."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        ctx = create_urllib3_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_verify_locations(certifi.where())
        kwargs["ssl_context"] = ctx
        super().init_poolmanager(*args, **kwargs)


def secure_session() -> requests.Session:
    """Return a ``requests.Session`` that enforces TLS 1.2+ on HTTPS."""
    session = requests.Session()
    adapter = _TLS12Adapter()
    session.mount("https://", adapter)
    return session


def secure_urllib_context() -> ssl.SSLContext:
    """TLS 1.2+ ``ssl.SSLContext`` for the same NFR-08 policy as
    :func:`secure_session`, for stdlib ``urllib`` callers that keep a bespoke
    retry/observability loop (e.g. the Zoho client). Pass to
    ``urllib.request.urlopen(req, context=...)`` so those paths get the shared
    TLS floor + cert verification instead of the interpreter default.
    """
    return _tls12_ssl_context()


# ── httpx helper (TLS 1.2+) ─────────────────────────────


def secure_httpx_post(
    url: str,
    *,
    json: dict | None = None,
    headers: dict | None = None,
    timeout: float = 10,
) -> httpx.Response:
    """``httpx.post`` wrapper enforcing TLS 1.2+."""
    ctx = _tls12_ssl_context()
    return httpx.post(url, json=json, headers=headers, timeout=timeout, verify=ctx)
