"""Authentication use cases: register, login, refresh (rotation) and logout.

This service owns the transactions: it commits explicitly. It never logs passwords, hashes or
tokens.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.core.exceptions import AppError
from app.modules.authentication import passwords, repository, tokens
from app.modules.authentication.models import RefreshToken
from app.modules.users import service as users_service
from app.modules.users.models import User


class InvalidCredentialsError(AppError):
    """Same response for an unknown email, a wrong password and an inactive account."""

    status_code = 401
    code = "INVALID_CREDENTIALS"

    def __init__(self) -> None:
        super().__init__("Email or password is incorrect.", headers={"WWW-Authenticate": "Bearer"})


class InvalidRefreshTokenError(AppError):
    status_code = 401
    code = "INVALID_REFRESH_TOKEN"

    def __init__(self) -> None:
        super().__init__("The session is no longer valid. Log in again.")


@dataclass(frozen=True)
class IssuedTokens:
    access_token: str
    expires_in: int
    refresh_token: str


def register(session: Session, *, name: str, email: str, password: str) -> User:
    password_hash = passwords.hash_password(password)
    user = users_service.create_customer(session, name=name, email=email, password_hash=password_hash)
    session.commit()
    return user


def _issue_refresh_token(session: Session, user: User, family_id: uuid.UUID, now: datetime) -> str:
    raw = tokens.new_refresh_token()
    repository.add(
        session,
        RefreshToken(
            user_id=user.id,
            family_id=family_id,
            token_hash=tokens.hash_refresh_token(raw),
            expires_at=now + tokens.REFRESH_TOKEN_TTL,
            created_at=now,
        ),
    )
    return raw


def _issue(session: Session, secret: str, user: User, family_id: uuid.UUID, now: datetime) -> IssuedTokens:
    refresh_token = _issue_refresh_token(session, user, family_id, now)
    access_token, expires_in = tokens.create_access_token(secret, user_id=user.id, role=user.role, now=now)
    return IssuedTokens(access_token, expires_in, refresh_token)


def login(session: Session, secret: str, *, email: str, password: str) -> IssuedTokens:
    user = users_service.find_by_email(session, email)
    if user is None:
        passwords.verify_dummy(password)
        raise InvalidCredentialsError()
    if not passwords.verify_password(user.password_hash, password) or not user.is_active:
        raise InvalidCredentialsError()
    if passwords.needs_rehash(user.password_hash):
        user.password_hash = passwords.hash_password(password)
    now = datetime.now(UTC)
    issued = _issue(session, secret, user, uuid.uuid4(), now)
    session.commit()
    return issued


def refresh(session: Session, secret: str, raw_token: str | None) -> IssuedTokens:
    if not raw_token:
        raise InvalidRefreshTokenError()
    now = datetime.now(UTC)
    stored = repository.get_by_hash_for_update(session, tokens.hash_refresh_token(raw_token))
    if stored is None:
        raise InvalidRefreshTokenError()
    if stored.used_at is not None or stored.revoked_at is not None:
        # Reuse of a rotated or revoked token: assume theft and end the whole session family.
        repository.revoke_family(session, stored.family_id, now)
        session.commit()
        raise InvalidRefreshTokenError()
    user = users_service.find_by_id(session, stored.user_id)
    if stored.expires_at <= now or user is None or not user.is_active:
        repository.revoke_family(session, stored.family_id, now)
        session.commit()
        raise InvalidRefreshTokenError()
    stored.used_at = now
    issued = _issue(session, secret, user, stored.family_id, now)
    session.commit()
    return issued


def logout(session: Session, raw_token: str | None) -> None:
    """Revoke the family of the presented refresh token. Unknown or missing tokens are ignored."""
    if not raw_token:
        return
    stored = repository.get_by_hash_for_update(session, tokens.hash_refresh_token(raw_token))
    if stored is not None:
        repository.revoke_family(session, stored.family_id, datetime.now(UTC))
        session.commit()
    else:
        session.rollback()
