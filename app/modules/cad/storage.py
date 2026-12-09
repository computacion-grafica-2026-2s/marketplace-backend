"""Directory functions of the temporary PDF store, kept at their old import path.

The code moved to ``app.infrastructure.pdf_store.directory`` when the store became a port
(``app.infrastructure.pdf_store.base.TempPdfStore``). Production code in ``cad`` uses the port; this module
only re-exports the directory functions for callers and tests that use them directly.
"""

from __future__ import annotations

from app.infrastructure.pdf_store.base import PDF_REF_PATTERN, is_valid_ref
from app.infrastructure.pdf_store.directory import (
    DIRECTORY_MODE,
    FILE_MODE,
    DirectoryPdfStore,
    cleanup_orphans,
    delete_pdf,
    ensure_directory,
    read_pdf,
    store_pdf,
)

PdfDirectory = DirectoryPdfStore

__all__ = [
    "DIRECTORY_MODE",
    "FILE_MODE",
    "PDF_REF_PATTERN",
    "DirectoryPdfStore",
    "PdfDirectory",
    "cleanup_orphans",
    "delete_pdf",
    "ensure_directory",
    "is_valid_ref",
    "read_pdf",
    "store_pdf",
]
