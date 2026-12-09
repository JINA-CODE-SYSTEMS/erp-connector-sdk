"""A file attached to a record of the books: its description, and its bytes (0.13.0).

A host that checks a purchase wants the document behind it: the PDF or the image a
client attached to a bill. A connector that declares ``RECORD_ATTACHMENTS`` answers two
questions about a record of a kind it names in ``attachment_kinds``:

* :meth:`~erp_connector_sdk.adapter.BaseERPAdapter.list_attachments` — what is attached,
  as :class:`Attachment` descriptions, without the bytes;
* :meth:`~erp_connector_sdk.adapter.BaseERPAdapter.read_attachment` — one file's bytes,
  as :class:`AttachmentContent`.

The bytes travel inline
-----------------------
A read answers the file itself, never a link to it. An ERP's download link is signed
with the connection's own access (QuickBooks' temporary URI, say): handing it over would
hand a credential to whoever holds the link, and a hosted service would have to keep the
file to serve a link of its own. Inline, a file passes through and nothing keeps it. On
the wire it is base64 (protocol 1.4).

So a file has a ceiling, :data:`MAX_ATTACHMENT_BYTES`, which a command body of 8 MiB
holds after base64. A caller may ask for less (``max_bytes``), never more. A file over
the limit is refused with :class:`AttachmentTooLarge`, naming its size and the limit: it
is never cut short, because a truncated PDF read as the whole one is a wrong answer.
A connector reads the bytes through :func:`read_bounded`, which stops reading at the
limit rather than after the whole file is in memory.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from erp_connector_sdk.records import KNOWN_KINDS

#: The largest file a read answers, in bytes: 5 MiB, so its base64 (4/3 larger) and the
#: command around it fit a body of 8 MiB, the most the edge agent and the hosted service take.
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024


class AttachmentTooLarge(ValueError):
    """A file is over the limit of the read that asked for it. Refused, never cut short."""

    def __init__(self, attachment_id: str, size: int | None, limit: int) -> None:
        self.attachment_id, self.size, self.limit = attachment_id, size, limit
        held = f"{size} bytes" if size is not None else "more bytes"
        super().__init__(f"attachment {attachment_id!r} holds {held}, over the limit of {limit} bytes")

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (self.attachment_id, self.size, self.limit))


class Attachment(BaseModel):
    """One file attached to a record, as the ERP describes it. No bytes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attachment_id: str = Field(..., min_length=1, description="The file's id in the ERP: opaque, for read_attachment")
    kind: str = Field(..., description="The kind of the record it is attached to")
    source_ref: str = Field(..., min_length=1, description="The record it is attached to")
    file_name: str = ""
    content_type: str = Field(default="", description="The media type the ERP states, as it states it")
    size: int | None = Field(default=None, ge=0, description="In bytes, when the ERP states it")

    @model_validator(mode="after")
    def _known_kind(self) -> Attachment:
        if self.kind not in KNOWN_KINDS:
            raise ValueError(f"unknown record kind {self.kind!r}; known kinds: {', '.join(KNOWN_KINDS)}")
        return self


class AttachmentContent(BaseModel):
    """One file's bytes, whole, with its description. ``content`` is base64 in JSON."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attachment: Attachment
    content: bytes

    @field_validator("content", mode="before")
    @classmethod
    def _from_base64(cls, value: Any) -> Any:
        # Bytes are the file itself. Text is what JSON carried: base64, read strictly.
        if isinstance(value, str):
            try:
                return base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("content is not base64") from exc
        return value

    @field_serializer("content", when_used="json")
    def _to_base64(self, value: bytes) -> str:
        return base64.b64encode(value).decode("ascii")

    def __repr__(self) -> str:
        return f"AttachmentContent(attachment={self.attachment!r}, content=<{len(self.content)} bytes>)"


def allowed_bytes(max_bytes: int | None) -> int:
    """The limit a read holds to: *max_bytes* when given and smaller, never above :data:`MAX_ATTACHMENT_BYTES`."""
    if max_bytes is None:
        return MAX_ATTACHMENT_BYTES
    if max_bytes < 1:
        raise ValueError("max_bytes is at least one byte")
    return min(int(max_bytes), MAX_ATTACHMENT_BYTES)


def check_size(attachment: Attachment, max_bytes: int | None = None) -> int:
    """Refuse *attachment* before any byte is read when the size it states is over the limit; answer the limit."""
    limit = allowed_bytes(max_bytes)
    if attachment.size is not None and attachment.size > limit:
        raise AttachmentTooLarge(attachment.attachment_id, attachment.size, limit)
    return limit


def read_bounded(chunks: Iterable[bytes], attachment_id: str, max_bytes: int | None = None) -> bytes:
    """The bytes of *chunks*, whole, or :class:`AttachmentTooLarge` as soon as they pass the limit.

    Stops reading at the limit: a file far over it is not first read into memory. A connector
    passes its download as chunks (``response.iter_content(65536)``) and closes it after.
    """
    limit = allowed_bytes(max_bytes)
    held = bytearray()
    for chunk in chunks:
        held.extend(chunk)
        if len(held) > limit:
            raise AttachmentTooLarge(attachment_id, None, limit)
    return bytes(held)


__all__ = [
    "MAX_ATTACHMENT_BYTES",
    "Attachment",
    "AttachmentContent",
    "AttachmentTooLarge",
    "allowed_bytes",
    "check_size",
    "read_bounded",
]
