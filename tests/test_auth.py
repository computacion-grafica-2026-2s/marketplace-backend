"""Authentication: register, login, me, refresh rotation, logout, roles, rate limits, log hygiene."""

import hashlib
import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import jwt
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.database import get_session
from app.main import API_PREFIX, create_app
from app.modules.authentication import passwords, tokens
from app.modules.authentication.dependencies import require_admin, require_user
from app.modules.authentication.models import RefreshToken
from app.modules.authentication.rate_limit import RateLimiter, Rule
from app.modules.users.models import User

PASSWORD = "correct horse battery"
AUTH = f"{API_PREFIX}/auth"


@pytest.fixture
def client(settings: Settings, migrated_engine: Engine) -> Iterator[TestClient]:
    app = create_app(settings)
    factory = sessionmaker(bind=migrated_engine, autoflush=False, expire_on_commit=False)

    def override() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override

    @app.get("/probe/user")
    def probe_user(user: Annotated[User, Depends(require_user)]) -> dict[str, str]:
        return {"role": user.role}

    @app.get("/probe/admin")
    def probe_admin(user: Annotated[User, Depends(require_admin)]) -> dict[str, str]:
        return {"role": user.role}

    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture
def db(migrated_engine: Engine) -> Iterator[Session]:
    with Session(migrated_engine) as session:
        yield session


def new_email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def register(client: TestClient, email: str | None = None, password: str = PASSWORD) -> dict[str, Any]:
    response = client.post(
        f"{AUTH}/register", json={"name": "Ada Lovelace", "email": email or new_email(), "password": password}
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def login(client: TestClient, email: str, password: str = PASSWORD) -> Any:
    return client.post(f"{AUTH}/login", json={"email": email, "password": password})


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def error_code(response: Any) -> str:
    code: str = response.json()["error"]["code"]
    return code


def make_admin(db: Session, user_id: str) -> None:
    db.execute(text("UPDATE users SET role = 'ADMIN' WHERE id = :id"), {"id": user_id})
    db.commit()


# ---------------------------------------------------------------- happy path


def test_register_login_me_refresh_logout(client: TestClient) -> None:
    email = new_email()
    user = register(client, email)
    assert user["email"] == email
    assert user["role"] == "CUSTOMER"
    assert set(user) == {"id", "name", "email", "role"}

    response = login(client, email)
    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900
    access = body["access_token"]

    me = client.get(f"{AUTH}/me", headers=bearer(access))
    assert me.status_code == 200
    assert me.json() == user

    refreshed = client.post(f"{AUTH}/refresh")
    assert refreshed.status_code == 200
    new_access = refreshed.json()["access_token"]
    assert client.get(f"{AUTH}/me", headers=bearer(new_access)).status_code == 200

    assert client.post(f"{AUTH}/logout").status_code == 204
    # The cookie is gone and the family is revoked.
    assert client.post(f"{AUTH}/refresh").status_code == 401


def test_register_stores_an_argon2id_hash_and_response_has_no_hash(client: TestClient, db: Session) -> None:
    email = new_email()
    response = client.post(f"{AUTH}/register", json={"name": "Ada", "email": email, "password": PASSWORD})
    assert "password" not in response.text
    assert "argon2" not in response.text
    stored = db.scalar(select(User).where(User.email == email))
    assert stored is not None
    assert stored.password_hash.startswith("$argon2id$")
    assert PASSWORD not in stored.password_hash


def test_register_cannot_choose_role_or_state(client: TestClient, db: Session) -> None:
    email = new_email()
    response = client.post(
        f"{AUTH}/register",
        json={"name": "Eve", "email": email, "password": PASSWORD, "role": "ADMIN", "is_active": False},
    )
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_FAILED"
    assert db.scalar(select(User).where(User.email == email)) is None


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "A", "email": "a@example.com", "password": "short-pw-11c"[:11]},
        {"name": "A", "email": "not-an-email", "password": PASSWORD},
        {"name": "", "email": "a@example.com", "password": PASSWORD},
        {"name": "A", "email": "a@example.com", "password": "x" * 129},
    ],
)
def test_register_validation(client: TestClient, payload: dict[str, str]) -> None:
    response = client.post(f"{AUTH}/register", json=payload)
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_FAILED"
    assert PASSWORD not in response.text


def test_password_of_exactly_12_characters_is_accepted_without_composition_rules(client: TestClient) -> None:
    register(client, password="a" * 12)


def test_duplicate_email_is_case_insensitive(client: TestClient) -> None:
    email = new_email()
    register(client, email)
    response = client.post(
        f"{AUTH}/register", json={"name": "Other", "email": email.upper(), "password": PASSWORD}
    )
    assert response.status_code == 409
    assert error_code(response) == "EMAIL_ALREADY_REGISTERED"


def test_login_is_case_insensitive_on_email(client: TestClient) -> None:
    email = new_email()
    register(client, email)
    assert login(client, email.upper()).status_code == 200


# ---------------------------------------------------------------- login errors


def test_unknown_email_and_wrong_password_give_the_same_response(client: TestClient) -> None:
    email = new_email()
    register(client, email)
    wrong_password = login(client, email, "not the password!")
    unknown_email = login(client, new_email(), "not the password!")
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert error_code(wrong_password) == error_code(unknown_email) == "INVALID_CREDENTIALS"

    def comparable(response: Any) -> dict[str, Any]:
        error = dict(response.json()["error"])
        error.pop("correlation_id")
        return error

    assert comparable(wrong_password) == comparable(unknown_email)
    assert "set-cookie" not in wrong_password.headers
    assert "set-cookie" not in unknown_email.headers


def test_unknown_email_still_verifies_a_dummy_hash(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    original = passwords.verify_dummy

    def spy(password: str) -> None:
        calls.append(password)
        original(password)

    monkeypatch.setattr(passwords, "verify_dummy", spy)
    assert login(client, new_email(), "whatever-password").status_code == 401
    assert calls == ["whatever-password"]


def test_inactive_user_cannot_login_refresh_or_use_access_token(client: TestClient, db: Session) -> None:
    email = new_email()
    user = register(client, email)
    access = login(client, email).json()["access_token"]
    db.execute(text("UPDATE users SET is_active = false WHERE id = :id"), {"id": user["id"]})
    db.commit()

    again = login(client, email)
    assert again.status_code == 401
    assert error_code(again) == "INVALID_CREDENTIALS"
    assert client.post(f"{AUTH}/refresh").status_code == 401
    assert client.get(f"{AUTH}/me", headers=bearer(access)).status_code == 401


# ---------------------------------------------------------------- refresh tokens


def test_refresh_token_reuse_revokes_the_whole_family(client: TestClient, db: Session) -> None:
    email = new_email()
    register(client, email)
    login(client, email)
    first = client.cookies.get("refresh_token")
    assert first

    assert client.post(f"{AUTH}/refresh").status_code == 200
    second = client.cookies.get("refresh_token")
    assert second and second != first

    # Replay the already-used token.
    client.cookies.clear()
    client.cookies.set("refresh_token", first, path=f"{API_PREFIX}/auth")
    replay = client.post(f"{AUTH}/refresh")
    assert replay.status_code == 401
    assert error_code(replay) == "INVALID_REFRESH_TOKEN"

    # The legitimate newest token of the family no longer works either.
    client.cookies.clear()
    client.cookies.set("refresh_token", second, path=f"{API_PREFIX}/auth")
    assert client.post(f"{AUTH}/refresh").status_code == 401

    rows = db.scalars(
        select(RefreshToken).where(RefreshToken.token_hash == tokens.hash_refresh_token(first))
    ).all()
    family = rows[0].family_id
    members = db.scalars(select(RefreshToken).where(RefreshToken.family_id == family)).all()
    assert len(members) == 2
    assert all(member.revoked_at is not None for member in members)


def test_other_families_of_the_same_user_survive_a_reuse(client: TestClient, settings: Settings) -> None:
    email = new_email()
    register(client, email)
    login(client, email)
    device_a = client.cookies.get("refresh_token")
    client.cookies.clear()
    login(client, email)
    device_b = client.cookies.get("refresh_token")
    assert device_a and device_b

    client.post(f"{AUTH}/refresh")  # device B rotates
    client.cookies.clear()
    client.cookies.set("refresh_token", device_b, path=f"{API_PREFIX}/auth")
    assert client.post(f"{AUTH}/refresh").status_code == 401  # replay of B's old token

    client.cookies.clear()
    client.cookies.set("refresh_token", device_a, path=f"{API_PREFIX}/auth")
    assert client.post(f"{AUTH}/refresh").status_code == 200


def test_refresh_without_or_with_garbage_cookie(client: TestClient) -> None:
    assert client.post(f"{AUTH}/refresh").status_code == 401
    client.cookies.set("refresh_token", "garbage", path=f"{API_PREFIX}/auth")
    response = client.post(f"{AUTH}/refresh")
    assert response.status_code == 401
    assert error_code(response) == "INVALID_REFRESH_TOKEN"


def test_expired_refresh_token_is_rejected(client: TestClient, db: Session) -> None:
    email = new_email()
    register(client, email)
    login(client, email)
    raw = client.cookies.get("refresh_token")
    assert raw
    db.execute(
        text(
            "UPDATE refresh_tokens SET expires_at = now() - interval '1 second', "
            "created_at = now() - interval '1 day' WHERE token_hash = :h"
        ),
        {"h": tokens.hash_refresh_token(raw)},
    )
    db.commit()
    assert client.post(f"{AUTH}/refresh").status_code == 401


def test_only_the_sha256_of_the_refresh_token_is_stored(client: TestClient, db: Session) -> None:
    email = new_email()
    user = register(client, email)
    login(client, email)
    raw = client.cookies.get("refresh_token")
    assert raw
    assert len(raw) >= 43  # 256 bits, base64url
    row = db.scalar(select(RefreshToken).where(RefreshToken.user_id == uuid.UUID(user["id"])))
    assert row is not None
    assert row.token_hash == hashlib.sha256(raw.encode()).digest()
    assert raw.encode() not in row.token_hash


def test_logout_revokes_the_family_even_for_a_stolen_copy(client: TestClient) -> None:
    email = new_email()
    register(client, email)
    login(client, email)
    raw = client.cookies.get("refresh_token")
    assert raw
    assert client.post(f"{AUTH}/logout").status_code == 204
    client.cookies.set("refresh_token", raw, path=f"{API_PREFIX}/auth")
    assert client.post(f"{AUTH}/refresh").status_code == 401


def test_logout_without_cookie_is_ok(client: TestClient) -> None:
    assert client.post(f"{AUTH}/logout").status_code == 204


def login_set_cookie(settings: Settings, migrated_engine: Engine, env: str) -> str:
    app = create_app(settings.model_copy(update={"APP_ENV": env}))
    factory = sessionmaker(bind=migrated_engine, autoflush=False, expire_on_commit=False)

    def override() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    with TestClient(app) as local:
        email = new_email()
        register(local, email)
        return str(login(local, email).headers["set-cookie"])


@pytest.mark.parametrize("env", ["staging", "production"])
def test_cookie_is_httponly_secure_samesite_outside_development(
    settings: Settings, migrated_engine: Engine, env: str
) -> None:
    header = login_set_cookie(settings, migrated_engine, env).lower()
    assert "httponly" in header
    assert "secure" in header
    assert "samesite=lax" in header
    assert "path=/api/v1/auth" in header


def test_cookie_in_test_env_is_httponly_but_not_secure(settings: Settings, migrated_engine: Engine) -> None:
    header = login_set_cookie(settings, migrated_engine, "test").lower()
    assert "httponly" in header
    assert "secure" not in header
    assert "samesite=lax" in header


# ---------------------------------------------------------------- access tokens


def test_access_token_claims_and_signature(client: TestClient, settings: Settings) -> None:
    email = new_email()
    user = register(client, email)
    access = login(client, email).json()["access_token"]
    secret = settings.APP_SECRET_KEY.get_secret_value()
    header = jwt.get_unverified_header(access)
    assert header["alg"] == "HS256"
    claims = jwt.decode(access, secret, algorithms=["HS256"])
    assert set(claims) == {"sub", "role", "exp", "iat", "jti"}
    assert claims["sub"] == user["id"]
    assert claims["role"] == "CUSTOMER"
    assert claims["exp"] - claims["iat"] == 15 * 60


def forged(settings: Settings, **overrides: Any) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(uuid.uuid4()),
        "role": "ADMIN",
        "iat": now,
        "exp": now + timedelta(minutes=15),
        "jti": "x",
    }
    payload.update(overrides)
    return jwt.encode(payload, settings.APP_SECRET_KEY.get_secret_value(), algorithm="HS256")


def test_tokens_with_wrong_algorithm_none_wrong_key_or_expired_are_rejected(
    client: TestClient, settings: Settings, db: Session
) -> None:
    email = new_email()
    user = register(client, email)
    secret = settings.APP_SECRET_KEY.get_secret_value()
    now = datetime.now(UTC)
    payload = {
        "sub": user["id"],
        "role": "CUSTOMER",
        "iat": now,
        "exp": now + timedelta(minutes=15),
        "jti": "abc",
    }
    good = jwt.encode(payload, secret, algorithm="HS256")
    assert client.get(f"{AUTH}/me", headers=bearer(good)).status_code == 200

    # PyJWT refuses to sign "none" with a key, so build the unsigned token by hand.
    unsigned = jwt.encode(payload, None, algorithm="none")
    bad = {
        "none": unsigned,
        "hs512": jwt.encode(payload, secret * 2, algorithm="HS512"),
        "wrong key": jwt.encode(payload, "another-secret-another-secret-123", algorithm="HS256"),
        "expired": jwt.encode(
            {**payload, "iat": now - timedelta(hours=1), "exp": now - timedelta(minutes=45)},
            secret,
            algorithm="HS256",
        ),
        "no jti": jwt.encode({k: v for k, v in payload.items() if k != "jti"}, secret, algorithm="HS256"),
        "no exp": jwt.encode({k: v for k, v in payload.items() if k != "exp"}, secret, algorithm="HS256"),
        "bad sub": jwt.encode({**payload, "sub": "not-a-uuid"}, secret, algorithm="HS256"),
        "garbage": "not.a.jwt",
    }
    for name, token in bad.items():
        response = client.get(f"{AUTH}/me", headers=bearer(token))
        assert response.status_code == 401, name
        assert error_code(response) == "UNAUTHENTICATED", name


def test_decode_rejects_none_algorithm_directly(settings: Settings) -> None:
    secret = settings.APP_SECRET_KEY.get_secret_value()
    unsigned = jwt.encode({"sub": str(uuid.uuid4())}, None, algorithm="none")
    with pytest.raises(tokens.InvalidAccessTokenError):
        tokens.decode_access_token(secret, unsigned)


def test_role_claim_in_the_token_is_not_trusted(client: TestClient, settings: Settings) -> None:
    email = new_email()
    user = register(client, email)
    token = forged(settings, sub=user["id"], role="ADMIN")
    assert client.get("/probe/admin", headers=bearer(token)).status_code == 403


def test_missing_or_malformed_authorization_header_is_401(client: TestClient) -> None:
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer"}):
        response = client.get(f"{AUTH}/me", headers=headers)
        assert response.status_code == 401
        assert error_code(response) == "UNAUTHENTICATED"
        assert response.headers["www-authenticate"] == "Bearer"


# ---------------------------------------------------------------- roles


def test_require_admin_and_require_user(client: TestClient, db: Session) -> None:
    customer_email, admin_email = new_email(), new_email()
    register(client, customer_email)
    admin = register(client, admin_email)
    make_admin(db, admin["id"])
    customer_token = login(client, customer_email).json()["access_token"]
    admin_token = login(client, admin_email).json()["access_token"]

    assert client.get("/probe/admin").status_code == 401
    assert client.get("/probe/user").status_code == 401

    forbidden = client.get("/probe/admin", headers=bearer(customer_token))
    assert forbidden.status_code == 403
    assert error_code(forbidden) == "FORBIDDEN"

    assert client.get("/probe/user", headers=bearer(customer_token)).json() == {"role": "CUSTOMER"}
    assert client.get("/probe/admin", headers=bearer(admin_token)).json() == {"role": "ADMIN"}


# ---------------------------------------------------------------- rate limits


def test_login_is_limited_to_5_per_minute_with_retry_after(client: TestClient) -> None:
    email = new_email()
    register(client, email)
    for _ in range(5):
        assert login(client, email, "wrong password!!").status_code == 401
    limited = login(client, email, "wrong password!!")
    assert limited.status_code == 429
    assert error_code(limited) == "RATE_LIMITED"
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    assert limited.json()["error"]["correlation_id"]
    # The limit also protects the correct password.
    assert login(client, email).status_code == 429


def test_register_is_limited_to_5_per_hour_per_ip(client: TestClient) -> None:
    for _ in range(5):
        register(client)
    limited = client.post(f"{AUTH}/register", json={"name": "A", "email": new_email(), "password": PASSWORD})
    assert limited.status_code == 429
    assert error_code(limited) == "RATE_LIMITED"
    assert 1 <= int(limited.headers["retry-after"]) <= 3600


def test_limiter_counts_per_account_across_ips_and_expires() -> None:
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])

    def attempt(ip: str) -> int | None:
        return limiter.acquire(Rule(f"ip:{ip}", 5, 60), Rule("account:a", 5, 60))

    for index in range(5):
        assert attempt(f"10.0.0.{index}") is None  # five different IPs, one account
    assert attempt("10.0.0.99") == 60
    now[0] += 30
    assert attempt("10.0.0.99") == 30
    now[0] += 31
    assert attempt("10.0.0.99") is None


def test_a_rejected_attempt_is_not_counted_against_other_rules() -> None:
    now = [0.0]
    limiter = RateLimiter(clock=lambda: now[0])
    for _ in range(2):
        assert limiter.acquire(Rule("a", 2, 60), Rule("b", 10, 60)) is None
    assert limiter.acquire(Rule("a", 2, 60), Rule("b", 10, 60)) is not None
    for _ in range(8):
        assert limiter.acquire(Rule("b", 10, 60)) is None


# ---------------------------------------------------------------- log hygiene


def test_passwords_hashes_and_tokens_are_never_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture, db: Session
) -> None:
    caplog.set_level(logging.DEBUG)
    secret_password = "very-secret-password-123"
    email = new_email()
    register(client, email, secret_password)
    login(client, email, "wrong-secret-password-1")
    access = login(client, email, secret_password).json()["access_token"]
    refresh_cookie = client.cookies.get("refresh_token")
    assert refresh_cookie
    client.get(f"{AUTH}/me", headers=bearer(access))
    client.post(f"{AUTH}/refresh")
    client.post(f"{AUTH}/logout")
    stored_hash = db.scalar(select(User.password_hash).where(User.email == email))
    assert stored_hash

    from app.core.logging import JsonFormatter

    formatter = JsonFormatter()
    output = "\n".join(formatter.format(record) for record in caplog.records)
    assert caplog.records
    for forbidden in (secret_password, "wrong-secret-password-1", stored_hash, access, refresh_cookie):
        assert forbidden not in output
