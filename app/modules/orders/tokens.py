"""Confirmation tokens (docs/phase2/03-confirmation-and-reservation.md, docs/phase3/04-reliability-and-security-policy.md).

* A token is 32 random bytes from ``secrets.token_urlsafe`` (256 bits, URL-safe). The raw value exists only
  in memory of the process that sends the email and in the email link.
* Only ``SHA-256(raw token)`` is stored, as bytes (``confirmation_tokens.token_hash``). Lookups hash the
  presented value, so no secret is compared in application code.
* A quotation has at most one live token: the partial unique index ``ux_confirmation_tokens_live`` allows one
  row with ``revoked_at IS NULL`` per quotation. ``revoke_and_issue`` revokes the live one and inserts a new
  one in the CALLER's transaction (the caller commits).
* The token expires with the quotation (``expires_at`` is passed by the caller).

Nothing here logs a token, a hash or a link.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.modules.orders.models import ConfirmationToken

TOKEN_BYTES = 32


def generate_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def hash_token(raw_token: str) -> bytes:
    return hashlib.sha256(raw_token.encode("utf-8")).digest()


def revoke_live_tokens(session: Session, quotation_id: uuid.UUID, now: datetime) -> int:
    """Set ``revoked_at`` on every live token of the quotation. Returns how many were revoked."""
    result = session.execute(
        update(ConfirmationToken)
        .where(ConfirmationToken.quotation_id == quotation_id, ConfirmationToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


def revoke_and_issue(session: Session, quotation_id: uuid.UUID, expires_at: datetime, now: datetime) -> str:
    """Revoke the live token (if any) and issue a new one. Returns the RAW token (keep it in memory only)."""
    revoke_live_tokens(session, quotation_id, now)
    raw = generate_token()
    session.add(
        ConfirmationToken(
            quotation_id=quotation_id,
            token_hash=hash_token(raw),
            expires_at=expires_at,
            created_at=now,
        )
    )
    session.flush()
    return raw


def live_token_hashes(session: Session, quotation_id: uuid.UUID) -> list[bytes]:
    """Hashes of the live tokens of a quotation (at most one; for tests and diagnostics)."""
    return list(
        session.scalars(
            select(ConfirmationToken.token_hash).where(
                ConfirmationToken.quotation_id == quotation_id, ConfirmationToken.revoked_at.is_(None)
            )
        )
    )
