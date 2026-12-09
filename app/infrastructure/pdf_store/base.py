"""The temporary PDF store port and the rules every implementation shares.

Implementations: ``DirectoryPdfStore`` (a local or shared directory, the default) and ``S3PdfStore`` (a
prefix of a private S3 bucket, for deployments whose services do not share a disk).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Protocol, runtime_checkable

PDF_REF_PATTERN = re.compile(r"^[a-f0-9]{32}\.pdf$")
PDF_MAGIC = b"%PDF-"


def is_valid_ref(ref: str) -> bool:
    return PDF_REF_PATTERN.fullmatch(ref) is not None


class TempPdfStore(Protocol):
    """Where the generated quotation PDFs wait for the email (and the signed download)."""

    def is_valid_ref(self, ref: str) -> bool: ...

    def put(self, content: bytes) -> str:
        """Store ``content`` under a new random reference generated here and return it. Atomic."""
        ...

    def read(self, ref: str) -> bytes | None:
        """The bytes, or ``None`` for an invalid or missing reference."""
        ...

    def delete(self, ref: str) -> bool:
        """``True`` when something was removed, ``False`` when there was nothing. Idempotent.

        Raises ``ValueError`` for a reference that does not match ``PDF_REF_PATTERN``.
        """
        ...

    def sweep(self, older_than: datetime) -> list[str]:
        """Remove stored PDFs last modified before ``older_than``; return the removed references."""
        ...


@runtime_checkable
class ServerSideCopy(Protocol):
    """Optional capability: copy a PDF of the catalog bucket without the bytes passing through a file."""

    def copy_catalog_object(self, source_path: str, *, expected_size: int, expected_sha256: str) -> str:
        """Copy the catalog object to a new temporary reference and return it.

        The copy is verified (size, SHA-256, ``%PDF-``) before the reference is returned; a copy that fails
        the check is deleted. Raises ``CatalogError`` subclasses for a missing source or a failed check and
        ``PdfStoreError`` subclasses for problems of the bucket.
        """
        ...
