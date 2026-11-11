"""
Shared OAuth2 helper — Issue #1667 (Batch 1 epic #1666).

Consolidates the authorization-code + refresh-token-rotation pattern
independently reimplemented by ``connectors/xero/auth.py`` and
``connectors/qbo/auth.py``, plus the client-credentials pattern in
``connectors/business_central/auth.py``, into one reusable ``BaseERPAuth``
subclass so new OAuth2 connectors (Exact Online, Teamleader Focus,
FreshBooks, ...) configure it instead of reimplementing token exchange.

This module is additive: it does not touch ``connectors/xero``,
``connectors/qbo``, or ``connectors/business_central`` — those keep their
existing, already-hardened auth modules (Xero's distributed-lock-guarded
refresh, QBO's single-flight rotation). Migrating them onto this helper is
out of scope for #1667; the ticket's "Done when" only requires that new
OAuth2 connectors sit thinly on top of it and that the existing connectors'
tests stay green (true by construction — they are untouched).

Two grants, selected by :class:`OAuth2ProviderConfig.grant_type`:

* ``"authorization_code"`` — auth-code exchange + refresh-token rotation
  (Exact Online, Teamleader Focus, FreshBooks). A provider whose refresh
  token TTL is unusually short (Exact Online's access token is ~10 minutes)
  overrides proactive refresh via ``proactive_refresh_buffer_seconds``.
* ``"client_credentials"`` — service-to-service, no refresh_token (mirrors
  ``BCAuth``); ``refresh_token()`` raises, forcing callers through
  ``ensure_valid_session(session, credentials)``'s re-authenticate fallback.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import requests

from erp_connector_sdk.auth import AuthenticationError, AuthSession, BaseERPAuth
from erp_connector_sdk.toolkit.http import secure_session

logger = logging.getLogger(__name__)

#: HTTP timeout for token-endpoint requests (seconds).
TOKEN_REQUEST_TIMEOUT = 30


@dataclass(frozen=True)
class OAuth2ProviderConfig:
    """Per-provider OAuth2 wiring — the only thing a new connector supplies.

    Attributes
    ----------
    provider : str
        Short identifier used in error messages/logs (``"exact_online"``, …).
    token_url : str
        The provider's OAuth2 token endpoint.
    grant_type : str
        ``"authorization_code"`` (default) or ``"client_credentials"``.
    scope : str | None
        Space-separated scope string, sent on the client_credentials grant
        (authorization_code providers typically request scope at the
        *authorize* step, which is outside this helper's scope).
    client_auth_style : str
        ``"body"`` (default) — ``client_id``/``client_secret`` as form
        fields; or ``"basic"`` — HTTP Basic auth header (Intuit/Xero style).
    extra_token_params : dict
        Extra static fields merged into every token request (e.g. a
        tenant/company id some providers require on every grant).
    proactive_refresh_buffer_seconds : int | None
        Overrides ``BaseERPAuth.REFRESH_BUFFER_SECONDS`` on the instance —
        needed for providers with an unusually short access-token TTL.
    """

    provider: str
    token_url: str
    grant_type: str = "authorization_code"
    scope: str | None = None
    client_auth_style: str = "body"
    extra_token_params: dict = field(default_factory=dict)
    proactive_refresh_buffer_seconds: int | None = None


class OAuth2Error(AuthenticationError):
    """Raised for any OAuth2 token-endpoint failure under this helper."""


class GenericOAuth2Auth(BaseERPAuth):
    """Configurable ``BaseERPAuth`` for standard OAuth2 flows.

    Credentials dict shape (``authorization_code`` grant)::

        {
            "client_id": "...", "client_secret": "...",
            "code": "...", "redirect_uri": "...",
        }

    Credentials dict shape (``client_credentials`` grant)::

        {"client_id": "...", "client_secret": "..."}
        # + whatever config.extra_token_params supplies (e.g. tenant id)
    """

    def __init__(self, config: OAuth2ProviderConfig):
        self._config = config
        if config.proactive_refresh_buffer_seconds is not None:
            self.REFRESH_BUFFER_SECONDS = config.proactive_refresh_buffer_seconds

    # ── BaseERPAuth contract ──────────────────────────────

    def authenticate(self, credentials: dict) -> AuthSession:
        if self._config.grant_type == "client_credentials":
            return self._client_credentials(credentials)
        return self._authorization_code(credentials)

    def refresh_token(self, session: AuthSession) -> AuthSession:
        if self._config.grant_type == "client_credentials":
            raise OAuth2Error(
                f"{self._config.provider}: client_credentials grant has no refresh_token — "
                "call ensure_valid_session(session, credentials) to re-authenticate."
            )
        if not session.refresh_token:
            raise OAuth2Error(f"{self._config.provider}: session has no refresh_token to rotate.")

        client_id = session.extra.get("client_id")
        client_secret = session.extra.get("client_secret")
        if not client_id or not client_secret:
            raise OAuth2Error(
                f"{self._config.provider}: session is missing client_id/client_secret — "
                "was it created by GenericOAuth2Auth.authenticate()?"
            )

        payload = {
            "grant_type": "refresh_token",
            "refresh_token": session.refresh_token,
            **self._config.extra_token_params,
        }
        data = self._post_token(payload, client_id=client_id, client_secret=client_secret)
        # Some providers (Exact Online, QBO) rotate the refresh_token on
        # every use and invalidate the old one; others reissue the same
        # one. Either way, trust whatever the response says — falling back
        # to the existing token only when the provider omits the field.
        new_refresh = data.get("refresh_token", session.refresh_token)
        return self._session_from_token_response(
            data,
            refresh_token=new_refresh,
            client_id=client_id,
            client_secret=client_secret,
        )

    # ── grant implementations ─────────────────────────────

    def _authorization_code(self, credentials: dict) -> AuthSession:
        required = {"client_id", "client_secret", "code", "redirect_uri"}
        missing = required - set(credentials)
        if missing:
            raise OAuth2Error(f"{self._config.provider}: missing credentials {sorted(missing)}")

        payload = {
            "grant_type": "authorization_code",
            "code": credentials["code"],
            "redirect_uri": credentials["redirect_uri"],
            **self._config.extra_token_params,
        }
        data = self._post_token(
            payload,
            client_id=credentials["client_id"],
            client_secret=credentials["client_secret"],
        )
        return self._session_from_token_response(
            data,
            refresh_token=data.get("refresh_token"),
            client_id=credentials["client_id"],
            client_secret=credentials["client_secret"],
        )

    def _client_credentials(self, credentials: dict) -> AuthSession:
        required = {"client_id", "client_secret"}
        missing = required - set(credentials)
        if missing:
            raise OAuth2Error(f"{self._config.provider}: missing credentials {sorted(missing)}")

        payload = {
            "grant_type": "client_credentials",
            **({"scope": self._config.scope} if self._config.scope else {}),
            **self._config.extra_token_params,
        }
        data = self._post_token(
            payload,
            client_id=credentials["client_id"],
            client_secret=credentials["client_secret"],
        )
        return self._session_from_token_response(
            data,
            refresh_token=None,
            client_id=credentials["client_id"],
            client_secret=credentials["client_secret"],
        )

    # ── HTTP + response parsing ────────────────────────────

    def _post_token(self, payload: dict, *, client_id: str, client_secret: str) -> dict:
        data = dict(payload)
        auth = None
        if self._config.client_auth_style == "basic":
            auth = (client_id, client_secret)
        else:
            data["client_id"] = client_id
            data["client_secret"] = client_secret

        try:
            _http = secure_session()
            resp = _http.post(
                self._config.token_url,
                data=data,
                auth=auth,
                timeout=TOKEN_REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:
            logger.error("%s token request failed: %s", self._config.provider, exc)
            raise OAuth2Error(f"{self._config.provider}: token request failed: {exc}") from exc

        if resp.status_code != 200:
            error_body = resp.text[:400]
            logger.error(
                "%s token endpoint returned %s: %s",
                self._config.provider,
                resp.status_code,
                error_body,
            )
            raise OAuth2Error(f"{self._config.provider}: token endpoint returned HTTP {resp.status_code}: {error_body}")

        try:
            payload_out: dict = resp.json()
        except ValueError as exc:
            raise OAuth2Error(f"{self._config.provider}: token endpoint returned non-JSON response") from exc

        if not payload_out.get("access_token"):
            raise OAuth2Error(f"{self._config.provider}: token response missing 'access_token'")
        return payload_out

    def _session_from_token_response(
        self,
        data: dict,
        *,
        refresh_token: str | None,
        client_id: str,
        client_secret: str,
    ) -> AuthSession:
        expires_in = int(data.get("expires_in", 3600))
        expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
        logger.info(
            "%s OAuth2 token acquired — expires in %ds",
            self._config.provider,
            expires_in,
        )
        return AuthSession(
            access_token=data["access_token"],
            refresh_token=refresh_token,
            expires_at=expires_at,
            token_type=data.get("token_type", "Bearer"),
            extra={
                "provider": self._config.provider,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
