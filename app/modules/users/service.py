"""Users service interface. Other modules use these functions, not the repository.

Functions flush but never commit: the caller (an application service) owns the transaction.
"""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import AppError
from app.modules.users import repository
from app.modules.users.models import User

ROLE_CUSTOMER = "CUSTOMER"
ROLE_ADMIN = "ADMIN"


class EmailAlreadyRegisteredError(AppError):
    status_code = 409
    code = "EMAIL_ALREADY_REGISTERED"

    def __init__(self) -> None:
        super().__init__("An account with this email already exists.")


def find_by_id(session: Session, user_id: uuid.UUID) -> User | None:
    return repository.get_by_id(session, user_id)


def find_by_email(session: Session, email: str) -> User | None:
    return repository.get_by_email(session, email)


def emails_by_ids(session: Session, user_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Email addresses by user id (the only personal field the admin quotation views show)."""
    return repository.emails_by_ids(session, user_ids)


def create_customer(session: Session, *, name: str, email: str, password_hash: str) -> User:
    """Create a CUSTOMER. The role is fixed here: no caller can pick another one."""
    if repository.get_by_email(session, email) is not None:
        raise EmailAlreadyRegisteredError()
    user = User(name=name, email=email, password_hash=password_hash, role=ROLE_CUSTOMER, is_active=True)
    try:
        # A savepoint keeps the outer transaction usable when two registrations race.
        with session.begin_nested():
            repository.add(session, user)
    except IntegrityError:
        raise EmailAlreadyRegisteredError() from None
    return user
