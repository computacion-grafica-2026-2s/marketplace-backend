"""Queries on ``refresh_tokens`` (owned by the authentication module)."""

import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.modules.authentication.models import RefreshToken


def add(session: Session, token: RefreshToken) -> None:
    session.add(token)
    session.flush()


def get_by_hash_for_update(session: Session, token_hash: bytes) -> RefreshToken | None:
    """Lock the row so two concurrent refreshes with the same token are serialized."""
    return session.scalar(select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update())


def revoke_family(session: Session, family_id: uuid.UUID, now: datetime) -> None:
    session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
