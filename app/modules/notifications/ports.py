"""What the notification handlers need from sibling modules, as small interfaces.

The layering contract keeps ``notifications``, ``orders`` and ``cad`` independent of each other (they sit in
one layer). The email worker entry point (``app/workers/email_worker.py``) is allowed to know all of them and
passes the real implementations in:

* ``PdfStore``: the temporary PDF store of ``TEMP_PDF_STORE`` (``pdf_store.build_pdf_store``:
  a directory or a prefix of the S3 bucket);
* ``TokenIssuer`` and ``TokenRevoker``: confirmation tokens
(``app.modules.orders.tokens.revoke_and_issue`` and
  ``revoke_live_tokens``);
* ``OrderLookup``: reading an order (``app.modules.orders.service.get_order_summary``).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.infrastructure.email.base import EmailSender


class PdfStore(Protocol):
    def is_valid_ref(self, ref: str) -> bool: ...

    def read(self, ref: str) -> bytes | None: ...

    def delete(self, ref: str) -> bool: ...


TokenIssuer = Callable[[Session, uuid.UUID, datetime, datetime], str]
"""``(session, quotation_id, expires_at, now) -> raw token``. Revokes the live token and issues a
new one in the
caller's transaction."""


TokenRevoker = Callable[[Session, uuid.UUID, datetime], int]
"""``(session, quotation_id, now) -> number revoked``. Sets ``revoked_at`` on the live token."""


class OrderInfo(Protocol):
    @property
    def id(self) -> uuid.UUID: ...

    @property
    def quotation_id(self) -> uuid.UUID: ...

    @property
    def user_id(self) -> uuid.UUID: ...

    @property
    def confirmed_at(self) -> datetime: ...


OrderLookup = Callable[[Session, uuid.UUID], OrderInfo | None]


class EmailDependencies:
    """Everything the handlers use, in one object (passed explicitly, no globals)."""

    def __init__(
        self,
        *,
        factory: sessionmaker[Session],
        settings: Settings,
        clock: Clock,
        sender: EmailSender,
        pdfs: PdfStore,
        issue_token: TokenIssuer,
        revoke_tokens: TokenRevoker,
        lookup_order: OrderLookup,
    ) -> None:
        self.factory = factory
        self.settings = settings
        self.clock = clock
        self.sender = sender
        self.pdfs = pdfs
        self.issue_token = issue_token
        self.revoke_tokens = revoke_tokens
        self.lookup_order = lookup_order
