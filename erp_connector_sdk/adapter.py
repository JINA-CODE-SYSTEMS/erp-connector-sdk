"""
Base ERP adapter — the abstract class every connector extends.

The contract covers authentication, health checks, invoice extraction,
metadata discovery, write-back and normalisation.

A connector's adapter (one for Odoo, one for Business Central, ...) subclasses
this and implements every abstract method.  Optional capabilities (write-back)
have default no-op implementations that return ``False`` — connectors
only override them if they declare the capability.

Composition with ``BaseERPAuth``:
    Adapters *use* an auth handler; they don't inherit from one.
    The adapter's ``authenticate()`` delegates to a ``BaseERPAuth``
    instance whose lifecycle it owns.

This module imports the SDK and the standard library and nothing else. What a
connector must hand to whatever hosts it goes through
:mod:`erp_connector_sdk.host`.
"""

from __future__ import annotations

import abc
import inspect
import logging
from collections.abc import Iterable, Iterator
from datetime import datetime

from erp_connector_sdk._compat import (
    _OLD_DECLARATION_WARNED,
    _UNSET,
    CONNECTION_ID,
    OLD_CONNECTION_ID,
    REMOVED_IN,
    Any,
    accepting_both_spellings,
    declared_connection_keyword,
    old_declaration_message,
    refuse_removed_keyword,
    warn_deprecated,
)
from erp_connector_sdk.auth import AuthSession

# ── Capability constants ──────────────────────────────────
# Defined in :mod:`erp_connector_sdk.capabilities`, each with the reason it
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
    ControlFacts,
    NotTypeable,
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
    """An adapter declined this tick without asking the ERP anything.

    Raise it from ``fetch_invoices_since`` when the tick is skipped on purpose:
    an adaptive-backoff floor, a lock another poller holds. It is neither of
    the two outcomes a host otherwise knows:

    * not a **failure**: the ERP was not asked, so it is not disconnected;
    * not a **fetch**: nothing was read, so the host must not move its cursor.

    Returning ``[]`` instead looks exactly like a successful empty fetch, and
    a host then advances its cursor past every document finalised while the
    adapter was skipping. That is how a connector loses invoices after an
    outage.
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
      :class:`~erp_connector_sdk.versions.SourceVersion`. The single
      declaration of which source-system versions this connector is claimed to
      work against. It is read by a host's catalogue, by the versioned fixture
      library and by the conformance gate.

      An evergreen SaaS with no pinnable release still declares **one** entry
      with ``kind="api_version"``, so the fixture layout stays uniform across
      connectors that version very differently.

    Optional hooks (default implementations provided — override when the
    connector can do better):

    * ``detect_version()`` — the version the source system itself reports.
      Returns ``None`` when the connector has no server-side version surface,
      which is honest and distinguishable from "detected nothing". A host's
      mapping chosen by source system and version cannot be chosen without it.
    * ``is_supported_version(detected)`` — whether a detected string falls
      within ``supported_versions``. Warn, never block.

    Whole books (see :mod:`erp_connector_sdk.records`), each set with its flag:

    * ``books_read_kinds`` — the record kinds :meth:`read_records` reads and
      :meth:`typed_record` types, declared with ``BOOKS_READ``;
    * ``books_write_kinds`` — the kinds :meth:`write_record` writes, declared with
      ``BOOKS_WRITE``;
    * ``books_control_facts`` — a :class:`~erp_connector_sdk.records.ControlFacts`,
      set exactly when either flag is declared.

    The conformance gate holds each flag, its methods and its set to each other.

    The connection id. ``authenticate`` may declare a ``connection_id`` keyword;
    a host that knows which stored connection it is authenticating passes the
    connection's id under it, and a connector that keeps state per connection
    (a sync cursor, a refreshed token) needs it. Use
    :func:`authenticate_connection` to pass it only to a connector that takes it.
    Before 0.4.0 the keyword was spelled ``tenant_connector_id``. A caller can no
    longer pass that spelling (0.8.0: ``TypeError``). Until 0.9.0 a connector may
    still declare it: it is handed the id under either spelling, with a
    ``DeprecationWarning`` pointing at the caller.
    """

    connector_type: str = ""
    capabilities: tuple[str, ...] = ()
    supported_versions: tuple[SourceVersion, ...] = ()
    #: Which declared onboarding cases this ERP can be asked for directly, and
    #: which it cannot fetch at all. Declared in the connector's own
    #: ``sample_hunt.py`` and read by a host's sample pull through the registry,
    #: so no planner code names a connector. ``None`` (the default) hunts every
    #: case by over-fetching the window and sorting it — slower, never wrong. A
    #: connector that sets this must also implement :meth:`fetch_sample_hunt` for
    #: every case its ``filters`` names.
    sample_hunt: HuntCapabilities | None = None
    #: Whether the connector needs stored credentials to do its job. ``True``
    #: for every ERP. A passive channel with no remote system (a file upload:
    #: the file IS the data) sets ``False``, so a poller does not read its
    #: intentionally empty credentials as "nothing usable to authenticate with"
    #: and mark it disconnected on the first sweep.
    requires_credentials: bool = True
    #: The record kinds (``erp_connector_sdk.records.RECORD_KINDS``) this
    #: connector reads as whole books, and the kinds it writes. Empty on the base
    #: class and on every connector that only handles sales invoices. Each set is
    #: declared together with its flag (``BOOKS_READ`` / ``BOOKS_WRITE``) and its
    #: methods (:meth:`read_records` and :meth:`typed_record` / :meth:`write_record`);
    #: the conformance gate holds them to each other.
    books_read_kinds: frozenset[str] = frozenset()
    books_write_kinds: frozenset[str] = frozenset()
    #: The connector's :class:`~erp_connector_sdk.records.ControlFacts`, declared with
    #: ``BOOKS_READ`` / ``BOOKS_WRITE``. ``None``: it states none. A class attribute,
    #: so a host reads it without an instance and ``describe_connector`` carries it.
    books_control_facts: ControlFacts | None = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Let a subclass's ``authenticate`` that declares the old keyword be passed ``connection_id``.

        A connector and its host are released separately: until 0.9.0 a connector
        that declares the old keyword is still reached by a host that passes
        ``connection_id``, with a ``DeprecationWarning``. A connector that declares
        ``connection_id`` and is passed the old keyword raises a ``TypeError`` that
        names ``connection_id``. A signature that declares neither (or both) is
        left exactly as written.
        """
        super().__init_subclass__(**kwargs)
        own = cls.__dict__.get("authenticate")
        if not inspect.isfunction(own) or getattr(own, "_accepts_both_connection_keywords", False):
            return
        declared = declared_connection_keyword(own)
        if declared is not None:
            cls.authenticate = accepting_both_spellings(own, declared)  # type: ignore[method-assign]

    # ── capability introspection ──────────────────────────

    def supports(self, capability: str) -> bool:
        """Check whether this connector declares *capability*."""
        return capability in self.capabilities

    # ── detected source version ──────────────────────────

    def detect_version(self) -> str | None:
        """The source system's OWN reported version, or ``None``.

        A host's mapping chosen by source system and version cannot be chosen
        without this: if a connector never detects, the version part of that
        choice collapses to a single blank bucket.

        **Non-abstract deliberately.** Making it abstract would break every
        existing adapter at import time. ``None`` means "this connector does
        not detect yet", which is an honest state and is distinguishable from
        "detected nothing".

        **Return only what the SERVER reports.** Several connectors pin an API
        version client-side (QuickBooks Online's ``minorversion=70``, Oracle's ``latest``).
        Returning a pinned constant from here would be a detection that detects
        nothing — it would report the connector's own configuration back and
        read, wherever the host keeps it, exactly like a real probe result.
        A connector with no server-side version surface returns ``None``.

        Called best-effort from ``authenticate()``; never let it raise into the
        auth path.
        """
        return None

    @classmethod
    def is_supported_version(cls, detected: str) -> bool:
        """Is *detected* within what this connector declares?

        The default compares leading numeric tokens by prefix — see
        :func:`erp_connector_sdk.versions.matches_declared` for why membership is
        wrong. Connectors whose versioning is genuinely different override this:
        Odoo has a major *set*, ERPNext a *floor*.

        Feeds a warning, never a block: an ERP release outside the declared
        range is information for an operator, not grounds for refusing their
        invoices.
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

    def record_detected_version(
        self,
        connection_id: str | None = None,
        detected: str = "",
        *,
        tenant_connector_id: Any = _UNSET,
    ) -> str:
        """Hand *detected* to the host to keep, warning if it is out of range.

        Shared so a connector adopting detection writes the probe and nothing
        else: hand-rolled copies of this drift (set membership against a floor,
        a single token against a composite string).

        WHERE the version is kept is the host's business, not the connector's:
        this calls the host's recorder (:func:`erp_connector_sdk.host.version_recorder`).
        With none installed (an edge agent, a test) the call records nothing and
        says nothing.

        Pure best-effort: every failure is swallowed and logged. A version probe
        must never be able to fail an authenticate.

        ``tenant_connector_id=``, the keyword's spelling before 0.4.0, stopped being
        accepted in 0.8.0: passing it raises ``TypeError``.
        """
        refuse_removed_keyword(CONNECTION_ID, OLD_CONNECTION_ID, tenant_connector_id)
        detected = (detected or "").strip()
        if not detected:
            return ""

        if not self.is_supported_version(detected):
            logger.warning(
                # The phrase "outside the supported set" is what connectors' own
                # tests assert, so the shared warning stays the same warning.
                "%s reports version %s, outside the supported set %s — proceeding, "
                "but mapping and field assumptions may not hold (warn, never block).%s",
                self.connector_type,
                detected,
                [v.label for v in self.supported_versions],
                self.version_warning_detail(detected),
            )

        if connection_id:
            try:
                # Read at call time: a host may install its recorder after this module loads.
                version_recorder()(str(connection_id), detected)
            except Exception:
                logger.warning(
                    "Could not record detected %s version for tc=%s",
                    self.connector_type,
                    connection_id,
                    exc_info=True,
                )
        return detected

    # ── multi-company context ─────────────────────────────

    def resolve_company_context(self, raw_invoice: dict) -> str | None:
        """Return the owning-company key for *raw_invoice* within this instance.

        A single ERP instance can host a parent plus subsidiaries (Odoo, BC,
        SAP B1, D365 F&O). Each invoice must carry *its own* company's seller
        identity — tax number, address, legal registration, number sequence —
        not a fixed per-connector default; otherwise a document issued by
        company B goes out with company A's tax number.

        The returned key is the ERP-native company identifier the invoice belongs
        to (e.g. Odoo ``account.move.company_id``; BC ``companies({id})`` GUID;
        SAP B1 ``Company``/branch; D365 ``DataAreaId``). The host matches it
        against the company each connection is for, so the right seller context
        is applied.

        Default ``None`` = single-company instance (no per-invoice company
        distinction). A connector MUST override this AND declare :data:`MC` in
        its ``capabilities`` to be treated as multi-company; the two travel
        together (the conformance gate enforces it). Returning ``None`` from an
        ``MC`` connector means "could not determine the company", and the host
        flags it — un-derivable data is flagged, never guessed — rather than
        defaulting to the parent's tax number.
        """
        return None

    # ── seller branch ─────────────────────────────────────

    def resolve_branch_key(self, raw_invoice: dict) -> str | None:
        """Return the ERP's own key for the branch that issued *raw_invoice*.

        For a business with several locations under ONE legal entity and ONE
        tax number — not a separate company (that is
        :meth:`resolve_company_context`). The key is whatever the ERP uses to
        say where an invoice was issued from: a location or responsibility-centre
        code, a business unit, a branch id. The host matches it EXACTLY against
        the branch aliases its user registered; the resolver never knows which
        ERP sent it.

        Default ``None`` — the ERP exposes no branch key, or this connector has
        not been taught it. A connector MUST override this AND declare
        :data:`BRANCH_KEY` together. ``None`` for an invoice of a business with
        branches is never a head-office default: the invoice is matched by
        address where the connector declares :data:`SELLER_ADDR_PER_INVOICE`,
        and held otherwise (un-derivable data is flagged, never guessed).
        """
        return None

    # ── authentication ────────────────────────────────────

    @abc.abstractmethod
    def authenticate(self, credentials: dict) -> AuthSession:
        """
        Establish an authenticated session with the ERP.

        Delegates to a ``BaseERPAuth`` instance internally.
        Returns the ``AuthSession`` so callers can cache / inspect it.

        A connector that keeps state per connection declares a keyword
        ``connection_id: str | None = None`` as well; see the class docstring.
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

        A connector that keeps its own ERP cursor (a rowversion, a change token)
        must not write it during ``fetch_invoices_since``. It stages the new
        position in memory there, and writes it only here. A host calls this
        once per poll, after every fetched invoice has been processed without an
        error. A poll that dies or fails before then re-fetches the same
        documents on the next run instead of skipping them; a re-fetch of
        unchanged content is a duplicate the host skips.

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
        """List custom / extension fields on *entity*.

        The custom fields a host may map, the discovery half of reading values a
        business keeps in its ERP's custom fields:

        - Filter by **prefix / metadata**, the same universe the normaliser
          sweeps and the client fetch widens to (Odoo ``x_``/``l10n_`` via
          ``fields_get``; SAP B1 ``U_`` UDFs via ``$metadata``; BC extension
          properties via ``$metadata``) — never a hard-coded field name.
        - Each returned ``FieldMetadata.field_name`` MUST equal the raw key the
          normaliser will see, so a discovered field is actually mappable.
        - Returning ``[]`` is allowed-but-degraded (a connector with no
          introspection yet); an auto-mapper simply won't surface custom fields.

        Connectors whose live fetch uses a closed field/column set must also
        widen that fetch with what this discovers, or custom values are seen
        but never fetched.
        """

    @abc.abstractmethod
    def sample_invoices(self, count: int = 20) -> list[NormalisedInvoice]:
        """Fetch a sample of recent invoices, for a host to look at before going live."""

    def fetch_sample_hunt(self, scenario: str, *, limit: int) -> list[dict]:
        """Up to *limit* RAW documents of one declared case, asked for directly.

        Only called for a case :attr:`sample_hunt` lists under ``filters``. The
        default raises: a connector that declares a filter it cannot run would
        otherwise report "the ERP has none" when the truth is "we never asked",
        which is the one miss a sample pull must not fake. The caller catches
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

    # ── finality ──────────────────────────────────────────

    def is_dispatchable(self, normalised: NormalisedInvoice) -> bool:
        """True only when the ERP considers this document final AND it is outbound.

        The finality gate that keeps drafts from being sent anywhere. Drafts may
        be *fetched* for validation or preview, but only a *final, outbound*
        document is handed on. A host consults this right after normalisation; a
        falsey result holds the document back with **no error** — it isn't a
        failure, the document just isn't ready and will pass on a later
        re-fetch once final.

        Open by default (returns ``True``) so existing connectors keep their
        current behaviour; **every connector must override** with its ERP's
        finality signal (e.g. Odoo ``state == 'posted'`` AND an outbound
        ``move_type``). The conformance gate reports connectors that have not
        yet overridden it.
        """
        return True

    def is_cancelled(self, normalised: NormalisedInvoice) -> bool:
        """True when the ERP has cancelled/voided this document.

        The connector's ONLY lifecycle duty is to surface this raw signal; what
        follows (supersede the document, or issue a credit note) is the host's
        decision, never the connector's. A host consults it where it checks
        finality, so a cancel after sending is reconciled, not silently dropped.

        Default ``False`` — most ERPs without a cancel/void concept opt out; an
        ERP that exposes a cancel state overrides (e.g. Odoo ``state ==
        'cancel'``).
        """
        return False

    # ── whole books ───────────────────────────────────────
    # Reads stay raw; typing is its own pure step; writes take typed records.
    # See ``erp_connector_sdk.records``.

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

    def typed_record(self, record: RawRecord) -> BookRecord:
        """The typed form of *record*, a raw record this connector read.

        Pure: no I/O, and an in-process adapter needs no ``authenticate`` first, so a
        caller may type a record it stored long after the read. Raises
        :class:`~erp_connector_sdk.records.NotTypeable` when the record has none (a
        cancelled transaction, another connector's record, data not in this
        connector's shape: never a ``KeyError``), and
        :class:`~erp_connector_sdk.records.UnsupportedRecordKind` for a kind it does
        not type. The answer's kind is the record's kind.

        The base class types no kind. A connector that declares ``BOOKS_READ``
        types every kind it reads.
        """
        raise UnsupportedRecordKind(self.connector_type or type(self).__name__, record.kind, "type")

    def typed_records(self, records: Iterable[RawRecord]) -> Iterator[BookRecord | NotTypeable]:
        """Each of *records* typed, in order.

        A record with no typed form is answered by its ``NotTypeable``, yielded, not
        raised, so one cancelled transaction does not stop the rest.
        ``UnsupportedRecordKind`` is raised. A remote adapter sends them in batches.
        """
        for record in records:
            try:
                yield self.typed_record(record)
            except NotTypeable as exc:
                yield exc

    def control_facts(self) -> ControlFacts | None:
        """The connector's control facts (:attr:`books_control_facts`); ``None`` when it states none.

        In process this does no I/O. A remote adapter asks the far side once.
        """
        return self.books_control_facts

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


# ── The one way a host authenticates an adapter for a stored connection ──────


def accepts_connection_id(adapter: Any) -> bool:
    """True when *adapter*'s ``authenticate`` takes the connection id, under either spelling.

    Works on an instance or a class. The signature is the whole test, so a new
    adapter that adds the keyword is picked up without a list to edit.
    """
    parameters = inspect.signature(adapter.authenticate).parameters
    return CONNECTION_ID in parameters or OLD_CONNECTION_ID in parameters


def authenticate_connection(adapter: Any, credentials: dict, connection: Any) -> Any:
    """Authenticate *adapter* for *connection*, passing its id when the adapter takes one.

    *connection* is anything with a ``pk`` (see
    :class:`erp_connector_sdk.connection.StoredConnection`). Adapters that keep
    state per connection (a sync cursor, a refreshed token and its persistence,
    seller settings) need the id; without it each falls back to a stateless mode,
    and a cursor-based connector reloads from the beginning on every poll. An
    adapter whose ``authenticate(self, credentials)`` takes no id would raise
    ``TypeError`` on the keyword, so it is passed only when accepted, and under
    the spelling the adapter declares.

    An adapter that declares the old keyword is still handed the id under it
    until 0.9.0, with a ``DeprecationWarning`` pointing at this function's caller.
    """
    return _authenticate_connection(adapter, credentials, connection, stacklevel=3)


def _authenticate_connection(adapter: Any, credentials: dict, connection: Any, *, stacklevel: int) -> Any:
    """:func:`authenticate_connection`; *stacklevel* points a warning at the host's line from here."""
    try:
        parameters = inspect.signature(adapter.authenticate).parameters
    except (TypeError, ValueError):
        parameters = {}  # type: ignore[assignment]
    # The id is read only when the adapter takes it, as before 0.4.0: a host may pass a connection
    # that has no id at all to an adapter that does not need one.
    if CONNECTION_ID in parameters:
        return adapter.authenticate(credentials, connection_id=str(connection.pk))
    if OLD_CONNECTION_ID in parameters:
        warn_deprecated(old_declaration_message(type(adapter).__name__), stacklevel=stacklevel)
        # Warned once, at the host's line: the connector's own wrapper says nothing more.
        token = _OLD_DECLARATION_WARNED.set(adapter)
        try:
            return adapter.authenticate(credentials, **{OLD_CONNECTION_ID: str(connection.pk)})
        finally:
            _OLD_DECLARATION_WARNED.reset(token)
    return adapter.authenticate(credentials)


# ── The names these two functions had before 0.4.0 ──────────────────────────
# Kept until 0.9.0 so a host written against the earlier names runs, with a warning.


def accepts_tenant_connector_id(adapter: Any) -> bool:
    """:func:`accepts_connection_id` under its name before 0.4.0. Deprecated: it goes in 0.9.0."""
    warn_deprecated(
        f"accepts_tenant_connector_id is deprecated and goes in {REMOVED_IN}; use accepts_connection_id instead",
        stacklevel=2,
    )
    return accepts_connection_id(adapter)


def authenticate_with_tc(adapter: Any, credentials: dict, connection: Any) -> Any:
    """:func:`authenticate_connection` under its name before 0.4.0. Deprecated: it goes in 0.9.0."""
    warn_deprecated(
        f"authenticate_with_tc is deprecated and goes in {REMOVED_IN}; use authenticate_connection instead",
        stacklevel=2,
    )
    return _authenticate_connection(adapter, credentials, connection, stacklevel=3)
