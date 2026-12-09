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
import functools
import inspect
import logging
import warnings
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime

from erp_connector_sdk._compat import (
    _UNSET,
    CONNECTION_ID,
    OLD_CONNECTION_ID,
    Any,
    declared_connection_keyword,
    refuse_old_declaration,
    refuse_removed_keyword,
    refusing_the_old_keyword,
)
from erp_connector_sdk.attachments import Attachment, AttachmentContent
from erp_connector_sdk.auth import AuthSession

# ── Capability constants ──────────────────────────────────
# Defined in :mod:`erp_connector_sdk.capabilities`, each with the reason it
# exists. Imported here whole, as they always were beside the class that reads them.
from erp_connector_sdk.capabilities import (  # noqa: F401 — the adapter's vocabulary
    BOOKS_CURSOR,
    BOOKS_NO_LOOKUP,
    BOOKS_READ,
    BOOKS_TOMBSTONES,
    BOOKS_TOTALS,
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
    RECORD_ATTACHMENTS,
    RECORD_STATUS_WB,
    SELLER_ADDR_PER_INVOICE,
    STATUS_WB,
)
from erp_connector_sdk.host import record_extras, version_recorder
from erp_connector_sdk.hunt import HuntCapabilities
from erp_connector_sdk.invoice import NormalisedInvoice
from erp_connector_sdk.records import (
    DOCUMENT_SHAPES,
    GROUP_BYS,
    HOST_EXTENSIONS_KEY,
    RECORD_SHAPES,
    REFUSED_UNSUPPORTED_KIND,
    BookRecord,
    ControlFacts,
    NotTypeable,
    Period,
    RawRecord,
    RecordChange,
    RecordStatus,
    RecordStream,
    RecordTombstone,
    RecordTotal,
    TypedRecord,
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

#: The release that stops taking ``read_records(kind, since=...)``.
SINCE_REMOVED_IN = "1.0.0"
_CURSOR = "cursor"


def _takes_cursor(function: Any) -> bool:
    """Whether *function* (a ``read_records``, unwrapped) takes the keyword ``cursor``."""
    try:
        return _CURSOR in inspect.signature(inspect.unwrap(function)).parameters
    except (TypeError, ValueError):
        return False


def _without_tombstones(items: Iterable[Any]) -> Iterator[RawRecord]:
    """A read that is not a cursor read yields records only, as it did before 0.10.0."""
    for item in items:
        if not isinstance(item, RecordTombstone):
            yield item


def _reading(own: Callable[..., Any]) -> Callable[..., Any]:
    """*own*, a subclass's ``read_records``, held to the contract. See ``BaseERPAdapter.read_records``."""
    takes_cursor = _takes_cursor(own)

    @functools.wraps(own)
    def read_records(  # type: ignore[no-untyped-def]
        self: BaseERPAdapter, kind: str, since: datetime | None = None, *, cursor: str | None = None, **extra: Any
    ):
        # ``since`` may still come second by position, as it could in 0.9.0.
        if since is not None and cursor is not None:
            raise TypeError("read_records takes since or cursor, not both: a cursor read starts from its cursor")
        # Reached through ``super()`` from a subclass's own read, this is not the call the caller
        # made: that one warned already (or was a far side's relay, which warns nobody).
        outermost = getattr(type(self).read_records, "__wrapped__", None) is own
        if since is not None and outermost:
            warnings.warn(
                f"read_records(since=...) is deprecated and is removed in {SINCE_REMOVED_IN}: "
                "read from a cursor (read_records(kind, cursor=...)) where the connector declares BOOKS_CURSOR",
                DeprecationWarning,
                stacklevel=2,
            )
        return _read(self, own, takes_cursor, kind, since, cursor, **extra)

    read_records._books_read_contract = True  # type: ignore[attr-defined]
    return read_records


def _read(
    adapter: BaseERPAdapter,
    own: Callable[..., Any],
    takes_cursor: bool,
    kind: str,
    since: datetime | None,
    cursor: str | None,
    **extra: Any,
) -> Any:
    # *extra*: a connector's own keywords beside the contract's (a position to resume a paused read
    # from, say), passed through untouched.
    if cursor is None:
        result = own(adapter, kind, since=since, **extra) if since is not None else own(adapter, kind, **extra)
        return result if isinstance(result, list) else _without_tombstones(result)
    if not takes_cursor:
        raise UnsupportedRecordKind(adapter.connector_type or type(adapter).__name__, kind, "read from a cursor")
    result = own(adapter, kind, cursor=cursor, **extra)
    if isinstance(result, RecordStream):
        return result
    overridden = type(adapter).tombstone_for is not BaseERPAdapter.tombstone_for
    return RecordStream(kind, cursor, result, tombstone_for=adapter.tombstone_for if overridden else None)


def read_without_warning(adapter: BaseERPAdapter, kind: str, since: datetime | None) -> Iterator[RawRecord]:
    """A ``read_records(kind, since=...)`` asked by a far side for an older caller: it warns nobody.

    The caller that passed ``since`` was warned where it called; the far side that relays
    the read must not warn again. Not for a connector's or a host's own use.
    """
    method = type(adapter).read_records
    own = getattr(method, "__wrapped__", None)
    if own is None or since is None:
        return adapter.read_records(kind) if since is None else method(adapter, kind, since=since)  # type: ignore[return-value]
    return _read(adapter, own, _takes_cursor(own), kind, since, None)  # type: ignore[no-any-return]


_TYPED_SHAPES = tuple(RECORD_SHAPES.values()) + tuple(DOCUMENT_SHAPES.values())

#: Where :func:`authenticate_connection` notes the connection an adapter was opened for, so
#: typing can ask the host for that connection's extra fields (0.13.0).
_CONNECTION_NOTE = "_sdk_connection_id"


def connection_of(adapter: Any) -> str:
    """The connection *adapter* was opened for, as the host named it; empty when not known."""
    return str(getattr(adapter, "__dict__", {}).get(_CONNECTION_NOTE) or "")


def with_host_extras(record: Any, connection_id: str) -> Any:
    """*record* with the host's fields for it under ``extensions["host"]``; unchanged when there are none.

    The one merge step every reader goes through (0.13.0). The ERP's own keys are never
    touched, and a record that already carries the key keeps what it has. A tombstone, a
    ``NotTypeable`` or anything that is not a typed record passes as it is.
    """
    if not connection_id or not isinstance(record, _TYPED_SHAPES):
        return record
    if HOST_EXTENSIONS_KEY in record.extensions:
        return record
    extras = record_extras(connection_id, str(getattr(record, "kind", "")), record.source_ref, record.revision)
    if not extras:
        return record
    return record.model_copy(update={"extensions": {**record.extensions, HOST_EXTENSIONS_KEY: extras}})


def _typing(own: Callable[..., Any]) -> Callable[..., Any]:
    """*own*, a subclass's ``typed_record``, followed by the host's extra fields (0.13.0)."""

    @functools.wraps(own)
    def typed_record(self: BaseERPAdapter, record: RawRecord) -> Any:
        return with_host_extras(own(self, record), connection_of(self))

    typed_record._host_extras_merged = True  # type: ignore[attr-defined]
    return typed_record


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
    longer pass that spelling (0.8.0), nor a connector declare it (0.9.0): each is
    a ``TypeError`` that names ``connection_id``.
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
    #: The record kinds :meth:`write_record_status` writes a status onto, declared with
    #: ``RECORD_STATUS_WB`` (0.10.0). Usually ``supplier`` and ``voucher`` (a purchase voucher).
    record_status_kinds: frozenset[str] = frozenset()
    #: The voucher types (``records.TOTALS_KINDS``) :meth:`read_totals` answers, declared with
    #: ``BOOKS_TOTALS`` (0.10.0).
    books_totals_kinds: frozenset[str] = frozenset()
    #: The record kinds whose attached files :meth:`list_attachments` and :meth:`read_attachment`
    #: answer, declared with ``RECORD_ATTACHMENTS`` (0.13.0). Usually ``voucher`` (a bill).
    attachment_kinds: frozenset[str] = frozenset()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Hold a subclass's ``authenticate`` to the connection id's one spelling.

        One that declares ``connection_id`` raises a ``TypeError`` naming it when it is
        passed the old keyword. One that declares the old keyword is refused here, when
        the class is defined (0.9.0; it warned through 0.8.x). A signature that declares
        neither (or both) is left exactly as written.
        """
        super().__init_subclass__(**kwargs)
        cls._hold_read_records()
        own_typing = cls.__dict__.get("typed_record")
        if inspect.isfunction(own_typing) and not getattr(own_typing, "_host_extras_merged", False):
            cls.typed_record = _typing(own_typing)  # type: ignore[method-assign]
        own = cls.__dict__.get("authenticate")
        if not inspect.isfunction(own) or getattr(own, "_refuses_the_old_keyword", False):
            return
        declared = declared_connection_keyword(own)
        if declared == OLD_CONNECTION_ID:
            refuse_old_declaration(cls.__name__)
        if declared == CONNECTION_ID:
            cls.authenticate = refusing_the_old_keyword(own)  # type: ignore[method-assign]

    @classmethod
    def _hold_read_records(cls) -> None:
        own = cls.__dict__.get("read_records")
        if inspect.isfunction(own) and not getattr(own, "_books_read_contract", False):
            cls.read_records = _reading(own)  # type: ignore[method-assign]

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

    def reads_changes(self, kind: str) -> bool:
        """Whether this connector reads *kind* from a cursor: ``BOOKS_CURSOR`` and a kind it reads."""
        return BOOKS_CURSOR in self.capabilities and self.reads_records(kind)

    def read_records(
        self, kind: str, *, since: datetime | None = None, cursor: str | None = None
    ) -> Iterator[RawRecord] | RecordStream:
        """Yield every *kind* record the ERP holds, each as the ERP's own record.

        Nothing is mapped, guessed or dropped here.

        **From a cursor** (0.10.0, ``BOOKS_CURSOR``). ``read_records(kind, cursor=c)``
        answers a :class:`~erp_connector_sdk.records.RecordStream`: the records changed
        since *c* (``records.FROM_THE_START``, the empty string, reads the whole kind),
        and, for a connector that declares ``BOOKS_TOMBSTONES``, a
        :class:`~erp_connector_sdk.records.RecordTombstone` for each record the ERP
        deleted, cancelled or voided. Once read to its end, ``next_cursor`` says where
        the next read starts; the host keeps it with
        :func:`erp_connector_sdk.books_cursor.commit` after it has dealt with every
        record. A connector writes its read as a generator that ``return``-s the next
        cursor; the base class wraps it. Asking a connector that reads no cursor raises
        :class:`UnsupportedRecordKind`.

        **Without one**, the read yields raw records only, never a tombstone, as before 0.10.0.

        *since* is deprecated (0.10.0) and removed in 1.0.0: it narrowed the read to
        records changed at or after that moment, for an ERP that could say, and many
        could not. Passing it warns. A cursor read takes no *since*.

        The base class reads no kind: it raises :class:`UnsupportedRecordKind`.
        Ask :meth:`reads_records` first. (It raises rather than yielding nothing,
        because "this ERP has no customers" and "this connector cannot read
        customers" must not look the same to a caller moving a set of books.)
        """
        raise UnsupportedRecordKind(self.connector_type or type(self).__name__, kind, "read")

    def tombstone_for(self, record: RawRecord) -> RecordTombstone | None:
        """*record*'s tombstone when the ERP holds it deleted, cancelled, voided or unposted; else ``None``.

        Pure, like :meth:`typed_record`: no I/O and no ``authenticate`` first. A host asks it of
        each raw record it reads; a record that has one left the books, and its
        :meth:`typed_record` raises ``NotTypeable`` as before. A connector declares
        ``BOOKS_TOMBSTONES`` exactly when it overrides this (0.9.0). In a cursor read the base
        class asks it of each raw record the connector yields and yields the tombstone in its
        place (0.10.0); a deletion the ERP reports without the record is yielded by the
        connector's read as a tombstone of its own. A remote adapter answers ``None``: its
        tombstones arrive in a cursor read, over protocol 1.3.
        """
        return None

    def typed_record(self, record: RawRecord) -> TypedRecord:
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

        The fields a host keeps for the record (0.13.0, ``host.install_record_extras``) are
        added under ``extensions["host"]`` once the connector has typed it, for the connection
        the adapter was opened for (:func:`authenticate_connection`). A caller typing a stored
        record with an adapter opened for no connection calls :func:`with_host_extras` itself.
        A connector does nothing for it.
        """
        raise UnsupportedRecordKind(self.connector_type or type(self).__name__, record.kind, "type")

    def typed_records(
        self, records: Iterable[RawRecord] | Iterable[RecordChange]
    ) -> Iterator[TypedRecord | NotTypeable | RecordTombstone]:
        """Each of *records* typed, in order.

        A record with no typed form is answered by its ``NotTypeable``, yielded, not
        raised, so one cancelled transaction does not stop the rest. A tombstone from a
        cursor read (0.10.0) is yielded as it is, in its place.
        ``UnsupportedRecordKind`` is raised. A remote adapter sends them in batches.
        """
        for record in records:
            if isinstance(record, RecordTombstone):
                yield record
                continue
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

    # ── the purchase side: statuses and totals (0.10.0) ───

    def writes_record_status(self, kind: str) -> bool:
        """Whether this connector writes a status onto *kind* records: ``RECORD_STATUS_WB`` and the kind."""
        return RECORD_STATUS_WB in self.capabilities and kind in self.record_status_kinds

    def write_record_status(
        self, kind: str, source_ref: str, status: RecordStatus, *, expected_revision: str | None = None
    ) -> WriteResult:
        """Write *status* onto the *kind* record whose id in this ERP is *source_ref*.

        For a supplier, or a purchase voucher, that a host has checked. Every word written is
        the host's (``status.label``, ``detail``, ``link``); the connector adds no marker of
        its own and finds the record by its id, never by searching. Two writes to one
        connection are never interleaved: a connector takes the host's lock
        (:func:`erp_connector_sdk.host.lock`) where its ERP could lose one.
        :meth:`write_status`, for a sales invoice, is unchanged.

        Answers a :class:`~erp_connector_sdk.records.WriteResult`: ``ok`` with ``erp_id`` the
        record's id (``created`` False) and its ``revision`` after the write where the ERP says;
        else refused, ``REFUSED_BY_ERP`` (no such record, or the ERP said no) with the ERP's
        reason in ``detail``. With *expected_revision* the connector first reads the record's
        revision and refuses with ``REFUSED_CHANGED`` when it moved on: a host never writes its
        verdict over a record it has not seen.

        The base class writes nothing and answers ``REFUSED_UNSUPPORTED_KIND``.
        """
        logger.info(
            "%s does not support RECORD_STATUS_WB — skipping write_record_status for %s %s.",
            self.connector_type,
            kind,
            source_ref,
        )
        return WriteResult.refused(REFUSED_UNSUPPORTED_KIND, f"{self.connector_type} writes no status onto {kind}")

    def totals_kinds(self) -> frozenset[str]:
        """The voucher types :meth:`read_totals` answers; empty without ``BOOKS_TOTALS``."""
        return self.books_totals_kinds if BOOKS_TOTALS in self.capabilities else frozenset()

    def read_totals(self, kind: str, period: Period, group_by: str = "party") -> list[RecordTotal]:
        """Per-party totals of the *kind* vouchers (a voucher type) dated in *period*, from the ERP's own report.

        What a host compares with what it read, to know a read is complete: the ERP's
        count and amounts, not a sum of the records this connector yielded. A party with
        nothing in the period is left out. ``group_by`` is ``"party"``
        (``records.GROUP_BY_PARTY``), the one grouping there is.

        The base class answers no kind: it raises :class:`UnsupportedRecordKind`.
        """
        raise UnsupportedRecordKind(self.connector_type or type(self).__name__, kind, "total")

    # ── files attached to a record (0.13.0) ───────────────

    def lists_attachments(self, kind: str) -> bool:
        """Whether this connector reads the files attached to *kind* records: ``RECORD_ATTACHMENTS`` and the kind."""
        return RECORD_ATTACHMENTS in self.capabilities and kind in self.attachment_kinds

    def list_attachments(self, kind: str, source_ref: str) -> list[Attachment]:
        """The files attached to the *kind* record whose id in this ERP is *source_ref*, described, no bytes.

        An empty list when it has none. A record the ERP does not hold is the ERP's refusal,
        raised as the connector's own error. The base class lists no kind: it raises
        :class:`UnsupportedRecordKind`. Ask :meth:`lists_attachments` first.
        """
        raise UnsupportedRecordKind(self.connector_type or type(self).__name__, kind, "list attachments of")

    def read_attachment(
        self, kind: str, source_ref: str, attachment_id: str, *, max_bytes: int | None = None
    ) -> AttachmentContent:
        """The bytes of one file :meth:`list_attachments` named, whole.

        Held to *max_bytes*, and never above :data:`~erp_connector_sdk.attachments.MAX_ATTACHMENT_BYTES`
        (:func:`~erp_connector_sdk.attachments.allowed_bytes`). A file over it raises
        :class:`~erp_connector_sdk.attachments.AttachmentTooLarge`, never a part of it: read the
        download through :func:`~erp_connector_sdk.attachments.read_bounded`. Nothing is kept on
        disk. The base class reads no kind: it raises :class:`UnsupportedRecordKind`.
        """
        raise UnsupportedRecordKind(self.connector_type or type(self).__name__, kind, "read attachments of")


def check_totals_request(adapter: BaseERPAdapter, kind: str, group_by: str) -> None:
    """Refuse a totals request the connector cannot answer: a kind it does not total, a grouping nobody knows."""
    if group_by not in GROUP_BYS:
        raise ValueError(f"totals are grouped by one of {', '.join(GROUP_BYS)}, not {group_by!r}")
    if kind not in adapter.totals_kinds():
        raise UnsupportedRecordKind(adapter.connector_type or type(adapter).__name__, kind, "total")


# ── The one way a host authenticates an adapter for a stored connection ──────


def accepts_connection_id(adapter: Any) -> bool:
    """True when *adapter*'s ``authenticate`` takes the connection id, under either spelling.

    Works on an instance or a class. The signature is the whole test, so a new
    adapter that adds the keyword is picked up without a list to edit.
    """
    parameters = inspect.signature(adapter.authenticate).parameters
    return CONNECTION_ID in parameters


def authenticate_connection(adapter: Any, credentials: dict, connection: Any) -> Any:
    """Authenticate *adapter* for *connection*, passing its id when the adapter takes one.

    *connection* is anything with a ``pk`` (see
    :class:`erp_connector_sdk.connection.StoredConnection`). Adapters that keep
    state per connection (a sync cursor, a refreshed token and its persistence,
    seller settings) need the id; without it each falls back to a stateless mode,
    and a cursor-based connector reloads from the beginning on every poll. An
    adapter whose ``authenticate(self, credentials)`` takes no id would raise
    ``TypeError`` on the keyword, so it is passed only when accepted.
    """
    try:
        parameters = inspect.signature(adapter.authenticate).parameters
    except (TypeError, ValueError):
        parameters = {}  # type: ignore[assignment]
    # The id is read only when the adapter takes it: a host may pass a connection that has no id
    # at all to an adapter that does not need one.
    # Noted for typing, which asks the host for the fields it keeps for this connection (0.13.0).
    pk = getattr(connection, "pk", None)
    if pk is not None and hasattr(adapter, "__dict__"):
        adapter.__dict__[_CONNECTION_NOTE] = str(pk)
    if CONNECTION_ID in parameters:
        return adapter.authenticate(credentials, connection_id=str(connection.pk))
    if OLD_CONNECTION_ID in parameters:
        # Not a subclass of the base class (that is refused when defined): refused here, never left without its id.
        refuse_old_declaration(type(adapter).__name__)
    return adapter.authenticate(credentials)
