"""What the quotation workflow (worker handlers) needs: sessions, settings, a clock and the PDF store."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.infrastructure.catalog.ondemand import OnDemandClient
from app.infrastructure.catalog.service import CatalogService
from app.infrastructure.pdf_store.base import TempPdfStore
from app.infrastructure.pdf_store.directory import DirectoryPdfStore


def resolve_pdf_store(settings: Settings, injected: TempPdfStore | None) -> TempPdfStore:
    """The injected store, or the directory store of ``CAD_TEMP_DIRECTORY`` if the settings say ``directory``.

    The S3 store is built at the entry points (``build_pdf_store``): a module never imports boto3.
    """
    if injected is not None:
        return injected
    if settings.TEMP_PDF_STORE != "directory":
        raise RuntimeError("TEMP_PDF_STORE is not 'directory': the entry point must pass the store in")
    return DirectoryPdfStore(settings.CAD_TEMP_DIRECTORY)


@dataclass(frozen=True)
class WorkflowContext:
    factory: sessionmaker[Session]
    settings: Settings
    clock: Clock
    catalog: CatalogService | None = None  # set when CATALOG_ENABLED=true
    pdf_store: TempPdfStore | None = None  # None: the directory store of the settings
    ondemand: OnDemandClient | None = None  # set when CAD_ONDEMAND_ENABLED=true (needs the catalog on)

    @property
    def pdfs(self) -> TempPdfStore:
        return resolve_pdf_store(self.settings, self.pdf_store)
