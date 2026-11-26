"""Access tokens (JWT, HS256) and opaque refresh tokens."""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

ACCESS_TOKEN_TTL = timedelta(minutes=15)
REFRESH_TOKEN_TTL = timedelta(days=14)
JWT_ALGORITHM = "HS256"


class InvalidAccessTokenError(Exception):
    """The access token is missing a claim, expired, malformed or signed in another way."""


@dataclass(frozen=True)
class AccessTokenClaims:
    user_id: uuid.UUID
    role: str
    token_id: str
    expires_at: datetime


def create_access_token(
    secret: str, *, user_id: uuid.UUID, role: str, now: datetime | None = None
) -> tuple[str, int]:
    """Return ``(token, expires_in_seconds)``."""
    issued = now or datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "role": role,
        "iat": issued,
        "exp": issued + ACCESS_TOKEN_TTL,
        "jti": uuid.uuid4().hex,
    }
    token = jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)
    return token, int(ACCESS_TOKEN_TTL.total_seconds())


def decode_access_token(secret: str, token: str) -> AccessTokenClaims:
    try:
        # ``algorithms`` is an allowlist: tokens with alg "none" or any other algorithm are rejected.
        payload = jwt.decode(
            token,
            secret,
            algorithms=[JWT_ALGORITHM],
            options={"require": ["sub", "role", "exp", "iat", "jti"]},
        )
        return AccessTokenClaims(
            user_id=uuid.UUID(str(payload["sub"])),
            role=str(payload["role"]),
            token_id=str(payload["jti"]),
            expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
        )
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidAccessTokenError from exc


def new_refresh_token() -> str:
    """256 random bits, URL-safe. Only its hash is stored."""
    return secrets.token_urlsafe(32)


def hash_refresh_token(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()
