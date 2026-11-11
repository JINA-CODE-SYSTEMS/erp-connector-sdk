"""Abstract base class for ERP API clients (the older client interface; in the SDK's toolkit since #3967).

Five connectors' clients still extend it. The adapter contract
(:mod:`erp_connector_sdk.adapter`) superseded it for everything a host calls;
it moved here unchanged so those five import only the SDK, and is retired when
they are rewritten onto the adapter contract.
"""

from __future__ import annotations

import abc
from datetime import datetime
from typing import Any


class BaseERPClient(abc.ABC):
    """Interface every ERP-specific client must implement."""

    @abc.abstractmethod
    def authenticate(self) -> Any:
        """Authenticate with the ERP and return a session/uid token."""

    @abc.abstractmethod
    def fetch_invoices(
        self,
        limit: int = 50,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return a list of fully-hydrated invoice dicts."""

    @abc.abstractmethod
    def fetch_invoice(self, invoice_id: Any) -> dict[str, Any]:
        """Return a single fully-hydrated invoice dict by ERP id."""
