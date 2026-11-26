"""Queries on ``users``. Only the users module reads and writes this table."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.users.models import User


def get_by_id(session: Session, user_id: uuid.UUID) -> User | None:
    return session.get(User, user_id)


def get_by_email(session: Session, email: str) -> User | None:
    """Case-insensitive lookup (matches the unique index on ``lower(email)``)."""
    return session.scalar(select(User).where(func.lower(User.email) == email.lower()))


def emails_by_ids(session: Session, user_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not user_ids:
        return {}
    return {
        row.id: row.email for row in session.execute(select(User.id, User.email).where(User.id.in_(user_ids)))
    }


def add(session: Session, user: User) -> User:
    session.add(user)
    session.flush()
    return user
