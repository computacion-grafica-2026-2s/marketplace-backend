"""Routes: POST /auth/register, /auth/login, /auth/refresh, /auth/logout."""

import hashlib
from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import get_session
from app.modules.authentication import service
from app.modules.authentication.dependencies import (
    client_ip,
    enforce,
    get_app_settings,
    get_rate_limiter,
)
from app.modules.authentication.rate_limit import RateLimiter, Rule
from app.modules.authentication.schemas import LoginRequest, RegisterRequest, TokenResponse
from app.modules.authentication.tokens import REFRESH_TOKEN_TTL
from app.modules.users.schemas import UserResponse

router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_COOKIE = "refresh_token"
REFRESH_COOKIE_PATH = "/api/v1/auth"
LOGIN_LIMIT, LOGIN_WINDOW = 5, 60
REGISTER_LIMIT, REGISTER_WINDOW = 5, 3600

SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]
LimiterDep = Annotated[RateLimiter, Depends(get_rate_limiter)]


def cookie_is_secure(settings: Settings) -> bool:
    """Secure cookies everywhere except local development and tests (plain HTTP)."""
    return settings.APP_ENV not in ("development", "test")


def _set_refresh_cookie(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        max_age=int(REFRESH_TOKEN_TTL.total_seconds()),
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=cookie_is_secure(settings),
        samesite="lax",
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        REFRESH_COOKIE,
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=cookie_is_secure(settings),
        samesite="lax",
    )


def _account_key(email: str) -> str:
    # Hashed so that the limiter's memory never holds addresses in clear text.
    return "login:account:" + hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register(
    body: RegisterRequest, request: Request, session: SessionDep, limiter: LimiterDep
) -> UserResponse:
    enforce(limiter, Rule(f"register:ip:{client_ip(request)}", REGISTER_LIMIT, REGISTER_WINDOW))
    user = service.register(session, name=body.name, email=body.email, password=body.password)
    return UserResponse.model_validate(user)


@router.post("/login", response_model=TokenResponse)
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    limiter: LimiterDep,
) -> TokenResponse:
    enforce(
        limiter,
        Rule(f"login:ip:{client_ip(request)}", LOGIN_LIMIT, LOGIN_WINDOW),
        Rule(_account_key(body.email), LOGIN_LIMIT, LOGIN_WINDOW),
    )
    issued = service.login(
        session, settings.APP_SECRET_KEY.get_secret_value(), email=body.email, password=body.password
    )
    _set_refresh_cookie(response, settings, issued.refresh_token)
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(access_token=issued.access_token, expires_in=issued.expires_in)


@router.post("/refresh", response_model=TokenResponse)
def refresh(
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    refresh_token: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
) -> TokenResponse:
    issued = service.refresh(session, settings.APP_SECRET_KEY.get_secret_value(), refresh_token)
    _set_refresh_cookie(response, settings, issued.refresh_token)
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(access_token=issued.access_token, expires_in=issued.expires_in)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    refresh_token: Annotated[str | None, Cookie(alias=REFRESH_COOKIE)] = None,
) -> None:
    service.logout(session, refresh_token)
    _clear_refresh_cookie(response, settings)
