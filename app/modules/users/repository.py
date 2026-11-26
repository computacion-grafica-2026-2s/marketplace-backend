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


def add(session: Session, user: User) -> User:
    session.add(user)
    session.flush()
    return user
