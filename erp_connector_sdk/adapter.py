"""
Base ERP adapter — the master abstract class every connector extends.

Issue #26 — PRD §8
Supersedes the earlier ``BaseERPClient`` (connectors/base_client.py)
with a richer contract: authentication, health-checks, invoice
extraction, metadata discovery, write-back, and normalisation.

Concrete connectors (e.g. ``OdooAdapter``, ``BCAdapter``) subclass this
and implement every abstract method.  Optional capabilities (write-back)
have default no-op implementations that return ``False`` — connectors
only override them if they declare the capability.

Composition with ``BaseERPAuth`` (Issue #27):
    Adapters *use* an auth handler; they don't inherit from one.
    The adapter's ``authenticate()`` delegates to a ``BaseERPAuth``
    instance whose lifecycle it owns.

#3963 — this module was ``connectors/base/adapter.py``. It is the adapter half
of the connector contract, so it lives in the connector SDK: it imports the
SDK and the standard library and nothing else, and what a connector must hand
to whatever hosts it goes through :mod:`erp_connector_sdk.host`. The old path
re-exports the same objects for one release.
"""

from __future__ import annotations

import abc
import inspect
import logging
from collections.abc import Iterator
from datetime import datetime

from erp_connector_sdk.auth import AuthSession

# ── Capability constants ──────────────────────────────────
# #3961 — defined in :mod:`erp_connector_sdk.capabilities`, each with the reason it
# exists. Imported here whole, as they always were beside the class that reads them.
from erp_connector_sdk.capabilities import (  # noqa: F401 — the adapter's vocabulary
    BOOKS_NO_LOOKUP,
    BOOKS_READ,
    BOOKS_WRITE,
    BRANCH_KEY,
    DISCOVERY,
    ERROR_WB,
    EVENT,
    FETCH,
    FETCH_BY_REFERENCE,
    INBOUND_WRITE,
    MANUAL_PULL,
    MC,
    NORMALISE,
    POLL,
    SELLER_ADDR_PER_INVOICE,
    STATUS_WB,
)
from erp_connector_sdk.host import version_recorder
from erp_connector_sdk.hunt import HuntCapabilities
from erp_connector_sdk.invoice import NormalisedInvoice
from erp_connector_sdk.records import (
    REFUSED_UNSUPPORTED_KIND,
    BookRecord,
    RawRecord,
    UnsupportedRecordKind,
    WriteKey,
    WriteResult,
)
from erp_connector_sdk.types import (
    EntityMetadata,
    ErrorPayload,
    FieldMetadata,
    HealthStatus,
    StatusPayload,
)
from erp_connector_sdk.versions import SourceVersion

logger = logging.getLogger(__name__)


# ── BaseERPAdapter ABC ───────────────────────────────────


class PollSkipped(Exception):  # noqa: N818 — a signal, not an error; "Skipped" is what the caller acts on
    """An adapter declined this tick without asking the ERP anything (#3191).

    Raise it from ``fetch_invoices_since`` when the tick is skipped on purpose:
    an adaptive-backoff floor, a lock another poller holds. It is neither of
    the two outcomes a host otherwise knows:

    * not a **failure**: the ERP was not asked, so it is not disconnected;
    * not a **fetch**: nothing was read, so the host must not move its cursor.

    Returning ``[]`` instead looks exactly like a successful empty fetch, and
    a host then advances its cursor past every document finalised while the
    adapter was skipping. That is how one connector lost invoices after an
    outage (#3191).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BaseERPAdapter(abc.ABC):
    """
    Abstract base for all ERP connectors.

    Class attributes (must be set on every subclass):

    * ``connector_type``  — slug that identifies the ERP
      (e.g. ``"odoo"``, ``"business_central"``).
    * ``capabilities``    — tuple of capability constants the connector
      supports (e.g. ``(FETCH, NORMALISE, STATUS_WB)``).
    * ``supported_versions`` — tuple of
      :class:`~connectors.base.versions.SourceVersion` (#2516). The single
      declaration of which source-system versions this connector is claimed to
      work against. It is read by the customer-facing catalogue, by the
      versioned fixture library (#2517) and by the CI coverage gate (#2518).

      An evergreen SaaS with no pinnable release still declares **one** entry
      with ``kind="api_version"``, so the fixture layout stays uniform across
      connectors that version very differently.

    Optional hooks (default implementations provided — override when the
    connector can do better):

    * ``detect_version()`` — the version the source system itself reports
      (#2511). Returns ``None`` when the connector has no server-side version
      surface, which is honest and distinguishable from "detected nothing". A
      mapping template keyed on (system, version, jurisdiction) cannot be
      selected without it.
    * ``is_supported_version(detected)`` — whether a detected string falls
      within ``supported_versions``. Warn, never block (#416 VER).
    """

    connector_type: str = ""
    capabilities: tuple[str, ...] = ()
    supported_versions: tuple[SourceVersion, ...] = ()
    #: #2585 (epic #2583 ii) — which declared onboarding cases this ERP can be
    #: asked for directly, and which it cannot fetch at all. Declared in the
    #: connector's own ``sample_hunt.py``; read by the stratified sample pull
    #: through the registry, so no planner code names a connector. ``None`` (the
    #: default, most of the fleet) hunts every case by over-fetching the window
    #: and sorting it server-side — slower, never wrong. A connector that sets
    #: this must also implement :meth:`fetch_sample_hunt` for every case its
    #: ``filters`` names.
    sample_hunt: HuntCapabilities | None = None
    #: #2655 — whether the connector needs stored credentials to do its job.
    #: ``True`` for every ERP. A passive channel with no remote system (the CSV
    #: upload: the file IS the data) sets ``False``, so the poller does not read
    #: its intentionally empty credential blob as "nothing usable to authenticate
    #: with" and mark it disconnected on the first sweep.
    requires_credentials: bool = True
    #: #3970 — the record kinds (``erp_connector_sdk.records.RECORD_KINDS``) this
    #: connector reads as whole books, and the kinds it writes. Empty on the base
    #: class and on every connector that only handles sales invoices. Each set is
    #: declared together with its flag (``BOOKS_READ`` / ``BOOKS_WRITE``) and its
    #: method (:meth:`read_records` / :meth:`write_record`); the conformance gate
    #: holds the three to each other.
    books_read_kinds: frozenset[str] = frozenset()
    books_write_kinds: frozenset[str] = frozenset()

    # ── capability introspection ──────────────────────────

    def supports(self, capability: str) -> bool:
        """Check whether this connector declares *capability*."""
        return capability in self.capabilities

    # ── detected source version (#2511 — Item 53 / Q45+Q51) ──

    def detect_version(self) -> str | None:
        """The source system's OWN reported version, or ``None``.

            "'Auto' in auto-mapping denotes automatic template selection …
            against **the detected source configuration**."

        A mapping template keyed on ``(source system, version, jurisdiction)``
        cannot be selected without this. Before #2511 only Odoo and ERPNext
        detected anything, each hand-rolling probe + range-check + persist, so
        for the other 18 ERP connectors the connection's detected version
        stayed ``""`` forever and the version dimension of that key collapsed to
        a single blank bucket.

        **Non-abstract deliberately.** Making it abstract would break every
        existing adapter at import time — the opposite of a change that can ship
        on its own. ``None`` means "this connector does not detect yet", which is
        the honest state for most of the fleet and is distinguishable from
        "detected nothing".

        **Return only what the SERVER reports.** Several connectors pin an API
        version client-side (QBO's ``minorversion=70``, Oracle's ``latest``,
        MYOB, Teamleader). Returning a pinned constant from here would be a
        detection that detects nothing — it would report our own configuration
        back to us and read, in the database, exactly like a real probe result.
        A connector with no server-side version surface returns ``None``.

        Called best-effort from ``authenticate()``; never let it raise into the
        auth path.
        """
        return None

    @classmethod
    def is_supported_version(cls, detected: str) -> bool:
        """Is *detected* within what this connector declares (#2516)?

        The default compares leading numeric tokens by prefix — see
        :func:`connectors.base.versions.matches_declared` for why membership is
        wrong. Connectors whose versioning is genuinely different override this:
        Odoo has a major *set*, ERPNext a *floor*, and both were already doing
        it their own way before there was a contract to fit into.

        Feeds a warning, never a block. #416's warn-don't-block stance is
        unchanged: an ERP release outside the declared range is information for
        an operator, not grounds for refusing their invoices.
        """
        from erp_connector_sdk.versions import matches_declared

        return matches_declared(detected, cls.supported_versions)

    @classmethod
    def version_warning_detail(cls, detected: str) -> str:
        """Connector-specific context appended to the out-of-range warning.

        The generic message names the version and the declared set, which is
        enough to notice but not always enough to act on. ERPNext's own wording
        — "BELOW the supported floor v15 (v14 EOL 2026-01-31)" — tells an
        operator *what to do*, and centralising the warning must not cost that.
        Default empty: most connectors have nothing to add.
        """
        return ""

    def record_detected_version(self, tenant_connector_id: str | None, detected: str) -> str:
        """Hand *detected* to the host to keep, warning if it is out of range.

        Shared so a connector adopting detection writes the probe and nothing
        else. Both connectors that detected before #2511 hand-rolled this, and
        they had already diverged — set-membership vs floor, a single token vs a
        composite string — which is how a contract-less hook drifts.

        #3963 — WHERE the version is kept is the host's business, not the
        connector's. This used to import ``connectors.models`` and update the
        connection's row itself, which was the base adapter's last import
        of the platform. It now calls the host's recorder
        (:func:`erp_connector_sdk.host.version_recorder`). This platform installs
        one that writes the row; with none installed (the edge agent, another
        product, a test) the call records nothing and says nothing.

        Pure best-effort: every failure is swallowed and logged. A version probe
        must never be able to fail an authenticate.
        """
        detected = (detected or "").strip()
        if not detected:
            return ""

        if not self.is_supported_version(detected):
            logger.warning(
                # Wording matters: both connectors that detected before #2511 had
                # tests asserting "outside the supported set", and preserving that
                # phrase is what proves the centralised warning is the SAME
                # warning rather than a lookalike.
                "%s reports version %s, outside the supported set %s — proceeding, "
                "but mapping and field assumptions may not hold (#416 VER: warn, never block).%s",
                self.connector_type,
                detected,
                [v.label for v in self.supported_versions],
                self.version_warning_detail(detected),
            )

        if tenant_connector_id:
            try:
                # Read at call time: a host may install its recorder after this module loads.
                version_recorder()(str(tenant_connector_id), detected)
            except Exception:
                logger.warning(
                    "Could not record detected %s version for tc=%s",
                    self.connector_type,
                    tenant_connector_id,
                    exc_info=True,
                )
        return detected

    # ── multi-company context (F-MC-01 / #252) ────────────

    def resolve_company_context(self, raw_invoice: dict) -> str | None:
        """Return the owning-company key for *raw_invoice* within this instance.

        F-MC-01 (#252, supersedes F-BC-07). A single ERP instance can host a
        parent plus subsidiaries (Odoo every UAE deployment, BC, SAP B1, D365
        F&O). Each invoice must carry *its own* company's seller identity — TRN,
        address, legal registration, number sequence — not a fixed per-connector
        default; native Odoo PEPPOL otherwise silently emits Company B invoices
        with Company A's TRN.

        The returned key is the ERP-native company identifier the invoice belongs
        to (e.g. Odoo ``account.move.company_id``; BC ``companies({id})`` GUID;
        SAP B1 ``Company``/branch; D365 ``DataAreaId``). The platform matches it
        against its per-company connection (``erp_company_id``) so the
        right seller context is applied.

        Default ``None`` = single-company instance (no per-invoice company
        distinction). A connector MUST override this AND declare :data:`MC` in
        its ``capabilities`` to be treated as multi-company; the two travel
        together (the conformance gate enforces it). Returning ``None`` from an
        ``MC`` connector means "could not determine the company" — the pipeline
        flags it (Standard Rule #6: un-derivable data is flagged, never guessed),
        rather than defaulting to the parent's TRN.
        """
        return None

    # ── seller branch (#3063) ─────────────────────────────

    def resolve_branch_key(self, raw_invoice: dict) -> str | None:
        """Return the ERP's own key for the branch that issued *raw_invoice*.

        #3063 (epic #3060). For a business with several locations under ONE
        legal entity and ONE TRN — not a separate company (that is
        :meth:`resolve_company_context`, #252). The key is whatever the ERP
        uses to say where an invoice was issued from: a location or
        responsibility-centre code, a business unit, a branch id. The platform
        matches it EXACTLY against the tenant's registered branch aliases
        (``core.onboarding.seller_branch``, tier 1); the resolver never knows
        which ERP sent it.

        Default ``None`` — the ERP exposes no branch key, or this connector has
        not been taught it. A connector MUST override this AND declare
        :data:`BRANCH_KEY` together. ``None`` from a branch tenant's invoice is
        never a head-office default: the invoice is matched by address where
        the connector declares :data:`SELLER_ADDR_PER_INVOICE`, and held
        otherwise (Standard Rule #6).
        """
        return None

    # ── authentication ────────────────────────────────────

    @abc.abstractmethod
    def authenticate(self, credentials: dict) -> AuthSession:
        """
        Establish an authenticated session with the ERP.

        Delegates to a ``BaseERPAuth`` instance internally.
        Returns the ``AuthSession`` so callers can cache / inspect it.
        """

    @abc.abstractmethod
    def health_check(self) -> HealthStatus:
        """Ping the ERP and return a ``HealthStatus`` snapshot."""

    # ── invoice extraction ────────────────────────────────

    @abc.abstractmethod
    def fetch_invoice(self, document_id: str) -> NormalisedInvoice:
        """Fetch a single invoice by its ERP-native ID."""

    @abc.abstractmethod
    def fetch_invoices_since(
        self,
        since: datetime,
    ) -> list[NormalisedInvoice]:
        """Fetch all invoices posted / modified after *since* (UTC)."""

    @abc.abstractmethod
    def fetch_invoices_bulk(
        self,
        document_ids: list[str],
    ) -> list[NormalisedInvoice]:
        """Fetch multiple invoices in a single batch."""

    def commit_sync_position(self) -> None:
        """Persist the sync position the last fetch staged.  Default: no-op.

        Issue #3177 — a connector that keeps its own ERP cursor (a rowversion, a
        change token) must not write it during ``fetch_invoices_since``. It stages
        the new position in memory there, and writes it only here.
        ``connectors.tasks.poll_invoices`` calls this once per poll, after every
        fetched invoice has been through the pipeline without an error. A poll
        that dies or fails before then re-fetches the same documents on the next
        run instead of skipping them; a re-fetch of unchanged content is a
        duplicate skip (``handoff.lifecycle.handle_edit``).

        Implementations must be idempotent (a second call commits nothing new)
        and must never move a persisted cursor backwards: if a poll outlives its
        lock, a second poll can commit a higher position first.
        """
        return None

    # ── metadata & discovery ──────────────────────────────

    @abc.abstractmethod
    def discover_entities(self) -> list[EntityMetadata]:
        """Enumerate ERP entities (tables) with their fields."""

    @abc.abstractmethod
    def discover_extension_fields(
        self,
        entity: str,
    ) -> list[FieldMetadata]:
        """List custom / extension fields on *entity* (§4 custom-field contract).

        The discovery half of "declaring jurisdiction flags via ERP custom
        fields" (see CONNECTOR_DEVELOPMENT_STANDARD.md):

        - Filter by **prefix / metadata**, the same universe the normaliser
          sweeps and the client fetch widens to (Odoo ``x_``/``l10n_`` via
          ``fields_get``; SAP B1 ``U_`` UDFs via ``$metadata``; BC extension
          properties via ``$metadata``) — never a hard-coded jurisdiction field
          name (§9).
        - Each returned ``FieldMetadata.field_name`` MUST equal the raw key the
          normaliser will see, so a discovered field is actually mappable.
        - Returning ``[]`` is allowed-but-degraded (a connector with no
          introspection yet); the auto-mapper simply won't surface custom fields.

        Connectors whose live fetch uses a closed field/column set must also
        widen that fetch with what this discovers (else custom values are seen
        but never fetched) — see ``OdooClient._discover_custom_field_names`` for
        the reference implementation.
        """

    @abc.abstractmethod
    def sample_invoices(self, count: int = 20) -> list[NormalisedInvoice]:
        """Fetch a sample of recent invoices for onboarding profiling."""

    def fetch_sample_hunt(self, scenario: str, *, limit: int) -> list[dict]:
        """#2585 — up to *limit* RAW documents of one declared case, asked for directly.

        Only called for a case :attr:`sample_hunt` lists under ``filters``. The
        default raises: a connector that declares a filter it cannot run would
        otherwise report "the ERP has none" when the truth is "we never asked",
        which is the one miss the stratified pull must not fake. The pull catches
        the error and records the case as not searched.
        """
        raise NotImplementedError(f"{self.connector_type or type(self).__name__} declares no sample hunt")

    # ── status & error write-back (optional) ──────────────
    # Default no-ops: connectors that don't support write-back
    # inherit these and return False.  Override only when the
    # connector declares STATUS_WB / ERROR_WB in capabilities.

    def write_status(
        self,
        document_id: str,
        status: StatusPayload,
    ) -> bool:
        """Write submission status back to the ERP.  Default: no-op."""
        logger.info(
            "%s does not support STATUS_WB — skipping write_status for document %s.",
            self.connector_type,
            document_id,
        )
        return False

    def write_error(
        self,
        document_id: str,
        error: ErrorPayload,
    ) -> bool:
        """Write error details back to the ERP.  Default: no-op."""
        logger.info(
            "%s does not support ERROR_WB — skipping write_error for document %s.",
            self.connector_type,
            document_id,
        )
        return False

    # ── normalisation ─────────────────────────────────────

    @abc.abstractmethod
    def normalise(self, raw_data: dict) -> NormalisedInvoice:
        """Convert raw ERP JSON into a ``NormalisedInvoice``."""

    # ── finality (§3 / §0 rule 4) ─────────────────────────

    def is_dispatchable(self, normalised: NormalisedInvoice) -> bool:
        """True only when the ERP considers this document final AND it is outbound.

        The finality gate that prevents drafts from reaching the PEPPOL network
        (Connector Development Standard §0 rule 4 / §3). Drafts may be *fetched*
        for validation/preview, but only a *final, outbound* document is handed
        off. ``handoff.tasks`` consults this right after normalisation; a falsey
        result blocks the document with **no error** — it isn't a failure, the
        document just isn't ready and will pass on a later re-fetch once final.

        Open by default (returns ``True``) so existing connectors keep their
        current behaviour; **every connector must override** with its ERP's
        finality signal (e.g. Odoo ``state == 'posted'`` AND an outbound
        ``move_type``). The conformance gate reports connectors that have not
        yet overridden it (#403 §3).
        """
        return True

    def is_cancelled(self, normalised: NormalisedInvoice) -> bool:
        """True when the ERP has cancelled/voided this document (§8 / #423).

        The connector's ONLY lifecycle duty is to surface this raw signal; the
        supersede-vs-credit-note decision lives in the shared
        ``handoff.lifecycle`` state machine (never per-connector, never country
        logic — §9). ``handoff.tasks`` consults it at the finality-gate seam so a
        cancel after dispatch is reconciled, not silently dropped.

        Default ``False`` — most ERPs without a cancel/void concept opt out; an
        ERP that exposes a cancel state overrides (e.g. Odoo ``state ==
        'cancel'``).
        """
        return False

    # ── whole books (#3970) ───────────────────────────────
    # Reads stay raw, writes take typed records. See ``erp_connector_sdk.records``.

    def reads_records(self, kind: str) -> bool:
        """Whether this connector reads *kind* as whole books: the flag AND the declared kind."""
        return BOOKS_READ in self.capabilities and kind in self.books_read_kinds

    def writes_records(self, kind: str) -> bool:
        """Whether this connector writes typed *kind* records: the flag AND the declared kind."""
        return BOOKS_WRITE in self.capabilities and kind in self.books_write_kinds

    def read_records(self, kind: str, *, since: datetime | None = None) -> Iterator[RawRecord]:
        """Yield every *kind* record the ERP holds, each as the ERP's own record.

        *since* narrows the read to records changed at or after that moment, for
        an ERP that can say; a connector that cannot reads everything and says so
        in its capability declaration. Nothing is mapped, guessed or dropped here.

        The base class reads no kind: it raises :class:`UnsupportedRecordKind`.
        Ask :meth:`reads_records` first. (It raises rather than yielding nothing,
        because "this ERP has no customers" and "this connector cannot read
        customers" must not look the same to a caller moving a set of books.)
        """
        raise UnsupportedRecordKind(self.connector_type or type(self).__name__, kind, "read")

    def write_record(self, record: BookRecord, key: WriteKey) -> WriteResult:
        """Write one typed record into the ERP and answer the id the ERP gave it.

        *key* says which write this is (source connector, kind, the record's id
        where it came from). The same write can arrive twice, so a connector that
        can look a record up by an external reference stores ``key.as_reference()``
        with the record, finds it on the second call and answers the existing id
        with ``created=False``, never a second record. A connector that cannot
        declares ``BOOKS_NO_LOOKUP``.

        A record that names another one the ERP does not hold yet is refused with
        :meth:`WriteResult.missing_dependency`, naming it. The contract does not
        order writes; the caller does.

        The base class writes no kind: it answers a refusal, ``unsupported_kind``.
        A refusal is data here, not an exception, because a caller writing a whole
        set of books records each record's outcome and carries on.
        """
        return WriteResult.refused(
            REFUSED_UNSUPPORTED_KIND,
            f"{self.connector_type or type(self).__name__} does not write {record.kind!r} records",
        )


# ── The one way the live paths authenticate an adapter (#466, #3145) ──────


def accepts_tenant_connector_id(adapter) -> bool:
    """True when *adapter*'s ``authenticate`` takes a ``tenant_connector_id`` kwarg.

    Works on an instance or a class. The signature is the whole test, so a new
    adapter that adds the kwarg is picked up without a list to edit.
    """
    return "tenant_connector_id" in inspect.signature(adapter.authenticate).parameters


def authenticate_with_tc(adapter, credentials: dict, tenant_connector):
    """Authenticate *adapter*, passing ``tenant_connector_id`` when it accepts one.

    Twenty-one adapters depend on the id for per-tenant state: the sync cursor,
    token refresh and its persistence, and the tenant's seller config. Without it
    each one quietly falls back to a stateless mode (Exact Online reloaded from
    rowversion 1 on every poll and could not refresh its token). The legacy
    signature ``authenticate(self, credentials)`` (webhook, sftp, agent_proxy)
    would ``TypeError`` on the kwarg, so it is passed only when accepted.

    Issue #3145 — the scheduled poll (``BaseInvoicePoller``) and live dispatch
    (``handoff.tasks._process_invoice_inner``) call this; before, only the
    write-back paths did (#466). ``handoff.tasks._authenticate_with_tc`` is the
    same function under its original name.
    """
    if accepts_tenant_connector_id(adapter):
        return adapter.authenticate(credentials, tenant_connector_id=str(tenant_connector.pk))
    return adapter.authenticate(credentials)
