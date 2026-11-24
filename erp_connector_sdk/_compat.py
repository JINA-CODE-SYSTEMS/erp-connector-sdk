"""The connection id's old spelling: what is gone, and what still works with a warning.

Before 0.4.0 the host's id for a connection was spelled ``tenant_connector_id``;
it is ``connection_id`` now. In 0.8.0 the old spelling went from every place a
caller passes it (``authenticate`` of a connector that declares
``connection_id``, ``record_detected_version``, ``RateLimiter``,
``GraphQLClient``): passing it there is a ``TypeError`` that names the new
spelling, from :func:`refuse_removed_keyword`.

Four uses were silent until 0.7.x. They work in 0.8.0 and each warns with a
:class:`DeprecationWarning` that names the new spelling and :data:`REMOVED_IN`,
pointing at the caller's line; they go in that version:

* ``authenticate_with_tc`` (use ``authenticate_connection``);
* ``accepts_tenant_connector_id`` (use ``accepts_connection_id``);
* ``RateLimiter.tenant_connector_id`` (read ``connection_id``);
* a connector whose ``authenticate`` declares the old keyword, when it is
  handed the connection id under either spelling (directly, or through
  ``authenticate_connection``). :func:`accepting_both_spellings` is what still
  lets a caller passing ``connection_id`` reach it;
  ``BaseERPAdapter.__init_subclass__`` applies it.

Each warning's text is fixed for its call site, so Python's default filter shows
it once per line that triggers it.
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import warnings
from typing import Any

__all__ = [
    "CONNECTION_ID",
    "KEYWORD_REMOVED_IN",
    "OLD_CONNECTION_ID",
    "REMOVED_IN",
    "Any",
    "accepting_both_spellings",
    "declared_connection_keyword",
    "old_declaration_message",
    "refuse_removed_keyword",
    "warn_deprecated",
]

#: The version in which passing the old keyword stopped being accepted.
KEYWORD_REMOVED_IN = "0.8.0"

#: The version in which the four uses that warn since 0.8.0 go.
REMOVED_IN = "0.9.0"

#: The keyword ``authenticate`` takes the host's id for the connection under.
CONNECTION_ID = "connection_id"

#: The same keyword's spelling before 0.4.0.
OLD_CONNECTION_ID = "tenant_connector_id"

_UNSET: Any = object()

#: The adapter :func:`~erp_connector_sdk.adapter.authenticate_connection` is calling, when it
#: declares the old keyword: that function has warned at its own caller's line already.
_OLD_DECLARATION_WARNED: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "erp_connector_sdk_old_declaration_warned", default=None
)


def warn_deprecated(message: str, *, stacklevel: int) -> None:
    """Warn that *message*'s use goes in :data:`REMOVED_IN`.

    *stacklevel* counts as :func:`warnings.warn` does, from the function that calls this one:
    2 points at that function's caller.
    """
    warnings.warn(message, DeprecationWarning, stacklevel=stacklevel + 1)


def refuse_removed_keyword(new_name: str, old_name: str, old_value: Any) -> None:
    """Raise ``TypeError`` when the caller passed *old_name*, which went in :data:`KEYWORD_REMOVED_IN`.

    *old_value* is ``_UNSET`` when the caller did not pass it.
    """
    if old_value is not _UNSET:
        raise TypeError(
            f"the keyword {old_name}= stopped being accepted in {KEYWORD_REMOVED_IN}; pass {new_name}= instead"
        )


def old_declaration_message(owner: str) -> str:
    """The warning for a connector, *owner*, whose ``authenticate`` declares the old keyword."""
    return (
        f"{owner}.authenticate declares the keyword {OLD_CONNECTION_ID}=, which is deprecated and "
        f"stops being accepted in {REMOVED_IN}; declare {CONNECTION_ID}= instead"
    )


def declared_connection_keyword(authenticate: Any) -> str | None:
    """Which spelling of the connection id *authenticate* declares, or ``None``.

    ``None`` too for a signature that declares both spellings: it handles both itself.
    """
    try:
        parameters = inspect.signature(authenticate).parameters
    except (TypeError, ValueError):
        return None
    has_new, has_old = CONNECTION_ID in parameters, OLD_CONNECTION_ID in parameters
    if has_new and has_old:
        return None
    if has_new:
        return CONNECTION_ID
    if has_old:
        return OLD_CONNECTION_ID
    return None


def accepting_both_spellings(authenticate: Any, declared: str) -> Any:
    """Wrap *authenticate* so the connection id reaches it under the spelling it declares.

    A connector that declares ``connection_id`` and is passed the old keyword raises
    ``TypeError`` naming ``connection_id`` (the old keyword went in
    :data:`KEYWORD_REMOVED_IN`). A connector that declares the old keyword is handed the
    id under either spelling, with a :class:`DeprecationWarning` pointing at the caller.

    ``functools.wraps`` sets ``__wrapped__``, so ``inspect.signature`` still reads
    the connector's own signature: a host that asks the signature which keyword
    to pass gets the connector's answer.
    """

    if declared == CONNECTION_ID:

        @functools.wraps(authenticate)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            refuse_removed_keyword(CONNECTION_ID, OLD_CONNECTION_ID, kwargs.get(OLD_CONNECTION_ID, _UNSET))
            return authenticate(self, *args, **kwargs)

    else:

        @functools.wraps(authenticate)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            if CONNECTION_ID in kwargs:
                if OLD_CONNECTION_ID in kwargs:
                    raise TypeError(f"pass {CONNECTION_ID}= or {OLD_CONNECTION_ID}=, not both")
                kwargs[OLD_CONNECTION_ID] = kwargs.pop(CONNECTION_ID)
            if OLD_CONNECTION_ID in kwargs and _OLD_DECLARATION_WARNED.get() is not self:
                warn_deprecated(old_declaration_message(type(self).__name__), stacklevel=2)
            # Whatever this call makes in turn is judged on its own.
            token = _OLD_DECLARATION_WARNED.set(None)
            try:
                return authenticate(self, *args, **kwargs)
            finally:
                _OLD_DECLARATION_WARNED.reset(token)

    wrapper._accepts_both_connection_keywords = True  # type: ignore[attr-defined]
    return wrapper
