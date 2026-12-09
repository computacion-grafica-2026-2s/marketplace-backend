"""FastAPI dependencies: ``require_user``, ``require_admin`` and the rate-limit helpers."""

import math
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.client_ip import resolve_client_ip
from app.core.config import Settings
from app.core.database import get_session
from app.core.exceptions import AppError, ForbiddenError
from app.modules.authentication import tokens
from app.modules.authentication.rate_limit import RateLimiter, Rule
from app.modules.users import service as users_service
from app.modules.users.models import User

_bearer = HTTPBearer(auto_error=False, description="Access token from POST /auth/login")


class NotAuthenticatedError(AppError):
    status_code = 401
    code = "UNAUTHENTICATED"

    def __init__(self) -> None:
        super().__init__("Authentication is required.", headers={"WWW-Authenticate": "Bearer"})


def get_app_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_rate_limiter(request: Request) -> RateLimiter:
    limiter: RateLimiter = request.app.state.rate_limiter
    return limiter


def client_ip(request: Request) -> str:
    """The client IP for every IP-based limiter. See ``app.core.client_ip`` for the proxy contract."""
    settings: Settings = request.app.state.settings
    peer = request.client.host if request.client else None
    return resolve_client_ip(request.scope["headers"], peer, settings.TRUSTED_PROXY_SECRET)


def rate_limited(retry_after: int) -> AppError:
    return AppError(
        "Too many requests. Try again later.",
        code="RATE_LIMITED",
        status_code=429,
        headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
    )


def enforce(limiter: RateLimiter, *rules: Rule) -> None:
    retry_after = limiter.acquire(*rules)
    if retry_after is not None:
        raise rate_limited(retry_after)


def require_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    session: Annotated[Session, Depends(get_session)],
) -> User:
    """The authenticated, active user (401 otherwise). Role and state come from the database."""
    if credentials is None:
        raise NotAuthenticatedError()
    try:
        claims = tokens.decode_access_token(
            settings.APP_SECRET_KEY.get_secret_value(), credentials.credentials
        )
    except tokens.InvalidAccessTokenError:
        raise NotAuthenticatedError() from None
    user = users_service.find_by_id(session, claims.user_id)
    if user is None or not user.is_active:
        raise NotAuthenticatedError()
    return user


def require_admin(user: Annotated[User, Depends(require_user)]) -> User:
    if user.role != users_service.ROLE_ADMIN:
        raise ForbiddenError("You do not have permission to perform this action.")
    return user
