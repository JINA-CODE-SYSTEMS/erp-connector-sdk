"""The connection id's old spelling: refused everywhere, with the new spelling named.

Before 0.4.0 the host's id for a connection was spelled ``tenant_connector_id``;
it is ``connection_id`` now.

* In 0.8.0 the old spelling went from every place a caller passes it
  (``authenticate`` of a connector that declares ``connection_id``,
  ``record_detected_version``, ``RateLimiter``, ``GraphQLClient``): passing it
  there is a ``TypeError`` that names the new spelling, from
  :func:`refuse_removed_keyword`.
* In 0.9.0 the four uses that warned through 0.8.x went:
  ``authenticate_with_tc``, ``accepts_tenant_connector_id``,
  ``RateLimiter.tenant_connector_id``, and a connector whose ``authenticate``
  declares the old keyword, which is now refused when its class is defined
  (:func:`refuse_old_declaration`), naming ``connection_id``.
"""

from __future__ import annotations

import functools
import inspect
from typing import Any

__all__ = [
    "CONNECTION_ID",
    "DECLARATION_REMOVED_IN",
    "KEYWORD_REMOVED_IN",
    "OLD_CONNECTION_ID",
    "Any",
    "declared_connection_keyword",
    "refuse_old_declaration",
    "refuse_removed_keyword",
    "refusing_the_old_keyword",
]

#: The version in which passing the old keyword stopped being accepted.
KEYWORD_REMOVED_IN = "0.8.0"

#: The version in which declaring the old keyword stopped being accepted.
DECLARATION_REMOVED_IN = "0.9.0"

#: The keyword ``authenticate`` takes the host's id for the connection under.
CONNECTION_ID = "connection_id"

#: The same keyword's spelling before 0.4.0.
OLD_CONNECTION_ID = "tenant_connector_id"

_UNSET: Any = object()


def refuse_removed_keyword(new_name: str, old_name: str, old_value: Any) -> None:
    """Raise ``TypeError`` when the caller passed *old_name*, which went in :data:`KEYWORD_REMOVED_IN`.

    *old_value* is ``_UNSET`` when the caller did not pass it.
    """
    if old_value is not _UNSET:
        raise TypeError(
            f"the keyword {old_name}= stopped being accepted in {KEYWORD_REMOVED_IN}; pass {new_name}= instead"
        )


def refuse_old_declaration(owner: str) -> None:
    """Raise ``TypeError`` for a connector, *owner*, whose ``authenticate`` declares the old keyword."""
    raise TypeError(
        f"{owner}.authenticate declares the keyword {OLD_CONNECTION_ID}=, which stopped being accepted in "
        f"{DECLARATION_REMOVED_IN}; declare {CONNECTION_ID}= instead"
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


def refusing_the_old_keyword(authenticate: Any) -> Any:
    """Wrap *authenticate*, which declares ``connection_id``, so the old keyword raises ``TypeError`` naming it.

    ``functools.wraps`` sets ``__wrapped__``, so ``inspect.signature`` still reads
    the connector's own signature.
    """

    @functools.wraps(authenticate)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        refuse_removed_keyword(CONNECTION_ID, OLD_CONNECTION_ID, kwargs.get(OLD_CONNECTION_ID, _UNSET))
        return authenticate(self, *args, **kwargs)

    wrapper._refuses_the_old_keyword = True  # type: ignore[attr-defined]
    return wrapper
