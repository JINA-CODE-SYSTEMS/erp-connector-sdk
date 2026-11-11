"""
Base ERP authentication handler.

Issue #27 — PRD §8, F-CF-05
Provides ``AuthSession`` (the token envelope every connector returns)
and ``BaseERPAuth`` (the abstract contract concrete connectors implement).

Concrete examples::

    class BCAuth(BaseERPAuth):
        def authenticate(self, credentials):
            token = azure_ad_client_credentials(credentials)
            return AuthSession(access_token=token["access_token"], ...)

        def refresh_token(self, session):
            ...

    class OdooAuth(BaseERPAuth):
        # Odoo XML-RPC uses uid + api_key — no expiry.
        def authenticate(self, credentials):
            uid = xmlrpc_authenticate(credentials)
            return AuthSession(access_token=str(uid), token_type="api_key")

        def refresh_token(self, session):
            return session          # nothing to refresh
"""

from __future__ import annotations

import abc
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)


# ── Exceptions ────────────────────────────────────────────


class AuthenticationError(Exception):
    """Raised when authentication or token refresh fails."""


# ── AuthSession dataclass ─────────────────────────────────


@dataclass
class AuthSession:
    """
    Token envelope returned by every ``BaseERPAuth.authenticate()`` call.

    Attributes
    ----------
    access_token : str
        The credential used to call the ERP API (OAuth token, UID, API key …).
    refresh_token : str | None
        Token used to obtain a new ``access_token`` without re-authenticating.
        ``None`` for auth strategies that don't support refresh (e.g. API-key).
    expires_at : datetime | None
        UTC timestamp when ``access_token`` becomes invalid.
        ``None`` means the token never expires.
    token_type : str
        Scheme qualifier — ``"Bearer"``, ``"api_key"``, etc.
    extra : dict
        Connector-specific data (Azure tenant, Odoo UID, …).
    """

    access_token: str
    refresh_token: str | None = None
    expires_at: datetime | None = None
    token_type: str = "Bearer"
    extra: dict = field(default_factory=dict)

    # ── helpers ────────────────────────────────────────────

    @property
    def is_expired(self) -> bool:
        """``True`` when the token has already passed its expiry time."""
        if self.expires_at is None:
            return False
        return datetime.now(UTC) >= self.expires_at


# ── BaseERPAuth ABC ───────────────────────────────────────


class BaseERPAuth(abc.ABC):
    """
    Abstract authentication handler that every ERP connector extends.

    Responsibilities
    ----------------
    * Obtain an ``AuthSession`` from raw ``credentials`` dict.
    * Refresh a near-expiry session.
    * Provide a ready-to-use ``ensure_valid_session()`` that auto-refreshes
      or re-authenticates transparently.

    Sub-classes **must** implement ``authenticate`` and ``refresh_token``.
    ``is_token_expired`` has a sensible default but can be overridden.
    """

    #: Seconds before ``expires_at`` to proactively refresh the token.
    REFRESH_BUFFER_SECONDS: int = 300  # 5 minutes

    # ── abstract methods ──────────────────────────────────

    @abc.abstractmethod
    def authenticate(self, credentials: dict) -> AuthSession:
        """
        Exchange raw credentials for an ``AuthSession``.

        Parameters
        ----------
        credentials : dict
            Connector-specific credential dict (the host decrypts it from
            wherever it stores the connection's credentials).

        Returns
        -------
        AuthSession
        """

    @abc.abstractmethod
    def refresh_token(self, session: AuthSession) -> AuthSession:
        """
        Obtain a fresh ``AuthSession`` using the existing session's
        ``refresh_token``.

        Connectors whose tokens never expire (e.g. API-key based) should
        return the *same* session unchanged.
        """

    # ── default implementation ────────────────────────────

    def is_token_expired(self, session: AuthSession) -> bool:
        """
        Check whether the token has expired **or** is about to expire
        within :pyattr:`REFRESH_BUFFER_SECONDS`.

        Returns ``False`` for tokens that never expire (``expires_at is None``).
        """
        if session.expires_at is None:
            return False
        threshold = session.expires_at - timedelta(
            seconds=self.REFRESH_BUFFER_SECONDS,
        )
        return datetime.now(UTC) >= threshold

    def ensure_valid_session(
        self,
        session: AuthSession,
        credentials: dict | None = None,
    ) -> AuthSession:
        """
        Transparently return a valid session — refreshing or
        re-authenticating as needed.

        Call this before every ERP API request to guarantee a usable token.

        Parameters
        ----------
        session : AuthSession
            The current (possibly expired) session.
        credentials : dict | None
            Original credentials; used as a fallback when no
            ``refresh_token`` is available.

        Returns
        -------
        AuthSession
            A session whose token is guaranteed to be valid *now*.

        Raises
        ------
        AuthenticationError
            If the token is expired and neither refresh nor
            re-authentication is possible.
        """
        if not self.is_token_expired(session):
            return session

        # Try refresh first
        if session.refresh_token:
            logger.info("Token near expiry — refreshing.")
            return self.refresh_token(session)

        # Fall back to full re-authentication
        if credentials:
            logger.info("Token expired, no refresh_token — re-authenticating.")
            return self.authenticate(credentials)

        raise AuthenticationError("Token expired and no refresh_token or credentials available.")
