"""Keyword renames that keep the old spelling working for one minor version.

A renamed keyword is accepted under both names until the version named in the
warning. Passing the old name emits a :class:`DeprecationWarning` that says
which name to use instead. Passing both is an error, because the two could
disagree and nothing here can say which one the caller meant.

The one rename that crosses the line between a connector and its host is the
connection id ``authenticate`` takes. A connector and its host are released
separately, so for one minor version both pairings work: a connector that
declares the old keyword called by a host that passes the new one, and the
reverse. :func:`accepting_both_spellings` is what makes that true;
``BaseERPAdapter.__init_subclass__`` applies it.
"""

from __future__ import annotations

import functools
import inspect
import warnings
from typing import Any

__all__ = [
    "CONNECTION_ID",
    "OLD_CONNECTION_ID",
    "REMOVED_IN",
    "Any",
    "accepting_both_spellings",
    "declared_connection_keyword",
    "renamed_keyword",
    "warn_renamed",
]

#: The version in which the old spellings stop being accepted.
REMOVED_IN = "0.6.0"

#: The keyword ``authenticate`` takes the host's id for the connection under.
CONNECTION_ID = "connection_id"

#: The same keyword's spelling before 0.4.0.
OLD_CONNECTION_ID = "tenant_connector_id"

_UNSET: Any = object()


def warn_renamed(old_name: str, new_name: str, *, stacklevel: int = 3) -> None:
    warnings.warn(
        f"the keyword {old_name}= is deprecated and stops being accepted in {REMOVED_IN}; use {new_name}= instead",
        DeprecationWarning,
        stacklevel=stacklevel,
    )


def renamed_keyword(new_name: str, new_value: Any, old_name: str, old_value: Any, *, stacklevel: int = 3) -> Any:
    """Answer the value the caller meant, warning when it came under *old_name*.

    *old_value* is ``_UNSET`` when the caller did not pass the old keyword.
    *stacklevel* counts from the function whose keyword was renamed: the
    default points the warning at that function's caller.
    """
    if old_value is _UNSET:
        return new_value
    if new_value is not _UNSET and new_value is not None:
        raise TypeError(f"pass {new_name}= or {old_name}=, not both")
    warn_renamed(old_name, new_name, stacklevel=stacklevel + 1)
    return old_value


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
    """Wrap *authenticate* so the spelling it does not declare is translated to the one it does.

    ``functools.wraps`` sets ``__wrapped__``, so ``inspect.signature`` still reads
    the connector's own signature: a host that asks the signature which keyword
    to pass gets the connector's answer, and then the wrapper changes nothing.
    """
    other = OLD_CONNECTION_ID if declared == CONNECTION_ID else CONNECTION_ID

    @functools.wraps(authenticate)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        if other in kwargs:
            if declared in kwargs:
                raise TypeError(f"pass {CONNECTION_ID}= or {OLD_CONNECTION_ID}=, not both")
            if other == OLD_CONNECTION_ID:
                # A caller written before 0.4.0, a connector written for it.
                warn_renamed(OLD_CONNECTION_ID, CONNECTION_ID)
            else:
                # A caller written for 0.4.0, a connector that still declares the old keyword.
                warn_renamed(f"{OLD_CONNECTION_ID} (declared by {type(self).__name__}.authenticate)", CONNECTION_ID)
            kwargs[declared] = kwargs.pop(other)
        return authenticate(self, *args, **kwargs)

    wrapper._accepts_both_connection_keywords = True  # type: ignore[attr-defined]
    return wrapper
