"""Trusted proxy: client IP resolution, startup validation, per-client rate limits, secret hygiene."""

import logging
import uuid
from collections.abc import Callable, Iterator

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.client_ip import resolve_client_ip
from app.core.config import Settings, format_validation_error
from app.core.database import get_session
from app.main import API_PREFIX, create_app
from app.modules.authentication.dependencies import client_ip

SECRET = "proxy-secret-0123456789-abcdef"
PEER = "testclient"
AUTH = f"{API_PREFIX}/auth"


def _h(*pairs: tuple[str, str]) -> list[tuple[bytes, bytes]]:
    return [(k.lower().encode(), v.encode("latin-1")) for k, v in pairs]


def _proxy(*xff: str, secret: str = SECRET) -> list[tuple[bytes, bytes]]:
    return _h(("X-Proxy-Secret", secret), *[("X-Forwarded-For", v) for v in xff])


# ---------------------------------------------------------------- pure resolution


def test_without_secret_forwarded_for_is_ignored_even_with_a_proxy_secret_header() -> None:
    headers = _proxy("203.0.113.7")
    assert resolve_client_ip(headers, "10.0.0.1", None) == "10.0.0.1"


def test_correct_secret_uses_forwarded_for() -> None:
    assert resolve_client_ip(_proxy("203.0.113.7"), "10.0.0.1", SecretStr(SECRET)) == "203.0.113.7"


@pytest.mark.parametrize(
    "headers",
    [_proxy("203.0.113.7", secret="wrong-secret-0123456789"), _h(("X-Forwarded-For", "203.0.113.7")), []],
)
def test_wrong_or_missing_secret_falls_back_to_peer(headers: list[tuple[bytes, bytes]]) -> None:
    assert resolve_client_ip(headers, "10.0.0.1", SecretStr(SECRET)) == "10.0.0.1"


def test_duplicated_secret_header_is_not_trusted() -> None:
    headers = _h(("X-Proxy-Secret", SECRET), ("X-Proxy-Secret", SECRET), ("X-Forwarded-For", "203.0.113.7"))
    assert resolve_client_ip(headers, "10.0.0.1", SecretStr(SECRET)) == "10.0.0.1"


@pytest.mark.parametrize(
    "value",
    [
        "not-an-ip",
        "",
        "999.1.1.1",
        "203.0.113.7:8080",
        "203.0.113.7, garbage",
        "fe80::1%eth0",
        "1" * 100,
        "203.0.113.7,",
    ],
)
def test_invalid_forwarded_for_falls_back_to_peer(value: str) -> None:
    assert resolve_client_ip(_proxy(value), "10.0.0.1", SecretStr(SECRET)) == "10.0.0.1"


def test_missing_forwarded_for_falls_back_to_peer() -> None:
    headers = _h(("X-Proxy-Secret", SECRET))
    assert resolve_client_ip(headers, "10.0.0.1", SecretStr(SECRET)) == "10.0.0.1"


def test_list_takes_the_last_element() -> None:
    assert (
        resolve_client_ip(_proxy("1.1.1.1, 2.2.2.2 , 203.0.113.7"), "10.0.0.1", SecretStr(SECRET))
        == "203.0.113.7"
    )


def test_duplicated_forwarded_for_lines_take_the_last_element_of_the_joined_list() -> None:
    headers = _proxy("1.1.1.1", "203.0.113.7")
    assert resolve_client_ip(headers, "10.0.0.1", SecretStr(SECRET)) == "203.0.113.7"


def test_ipv6_is_accepted_and_normalised() -> None:
    result = resolve_client_ip(_proxy("2001:DB8:0:0:0:0:0:1"), "10.0.0.1", SecretStr(SECRET))
    assert result == "2001:db8::1"


def test_no_peer_and_no_proxy_is_unknown() -> None:
    assert resolve_client_ip([], None, None) == "unknown"


# ---------------------------------------------------------------- settings


def test_secret_defaults_to_off(settings: Settings) -> None:
    assert settings.TRUSTED_PROXY_SECRET is None


def test_empty_secret_means_off(monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", "")
    assert Settings(_env_file=None).TRUSTED_PROXY_SECRET is None


def test_secret_is_masked_in_repr(monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)
    assert SECRET not in repr(Settings(_env_file=None))


def test_short_secret_is_rejected_naming_the_variable_not_the_value(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    value = "short-secret-15c"[:15]
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    message = format_validation_error(excinfo.value)
    assert "TRUSTED_PROXY_SECRET" in message
    assert value not in message


def test_sixteen_characters_are_accepted_outside_production(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", "x" * 16)
    assert Settings(_env_file=None).TRUSTED_PROXY_SECRET is not None


@pytest.mark.parametrize("value", ["replace_me", "REPLACE_ME", "k" * 31, "k" * 16])
def test_production_rejects_placeholder_or_short_proxy_secret(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], value: str
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_SECRET_KEY", "k" * 32)
    monkeypatch.setenv("CAD_WORKER_API_KEY", "k" * 32)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    message = format_validation_error(excinfo.value)
    assert "TRUSTED_PROXY_SECRET" in message
    if len(value) > 11:
        assert value not in message


def test_production_accepts_a_strong_proxy_secret(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str]
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("APP_SECRET_KEY", "k" * 32)
    monkeypatch.setenv("CAD_WORKER_API_KEY", "k" * 32)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", "p" * 32)
    assert Settings(_env_file=None).TRUSTED_PROXY_SECRET is not None


# ---------------------------------------------------------------- application level


@pytest.fixture
def make_client(
    monkeypatch: pytest.MonkeyPatch, test_env: dict[str, str], migrated_engine: Engine
) -> Iterator[Callable[[str | None], TestClient]]:
    clients: list[TestClient] = []

    def build(secret: str | None) -> TestClient:
        if secret is not None:
            monkeypatch.setenv("TRUSTED_PROXY_SECRET", secret)
        app = create_app(Settings(_env_file=None))
        factory = sessionmaker(bind=migrated_engine, autoflush=False, expire_on_commit=False)

        def override() -> Iterator[Session]:
            with factory() as session:
                yield session

        app.dependency_overrides[get_session] = override

        @app.get("/probe/ip")
        def probe(request: Request) -> dict[str, str]:
            return {"ip": client_ip(request)}

        test_client = TestClient(app, raise_server_exceptions=False)
        test_client.__enter__()
        clients.append(test_client)
        return test_client

    yield build
    for test_client in clients:
        test_client.__exit__(None, None, None)


def _bad_login(client: TestClient, headers: dict[str, str]) -> int:
    email = f"nobody-{uuid.uuid4().hex[:12]}@example.com"
    response = client.post(
        f"{AUTH}/login", json={"email": email, "password": "wrong password!!"}, headers=headers
    )
    return int(response.status_code)


def _via_proxy(ip: str) -> dict[str, str]:
    return {"X-Proxy-Secret": SECRET, "X-Forwarded-For": ip}


def test_probe_reports_peer_when_the_feature_is_off(make_client: Callable[[str | None], TestClient]) -> None:
    client = make_client(None)
    assert client.get("/probe/ip", headers=_via_proxy("203.0.113.7")).json() == {"ip": PEER}


def test_probe_reports_forwarded_ip_behind_the_proxy(make_client: Callable[[str | None], TestClient]) -> None:
    client = make_client(SECRET)
    assert client.get("/probe/ip", headers=_via_proxy("203.0.113.7")).json() == {"ip": "203.0.113.7"}
    assert client.get("/probe/ip", headers={"X-Forwarded-For": "203.0.113.7"}).json() == {"ip": PEER}
    assert client.get(
        "/probe/ip", headers={"X-Proxy-Secret": "x" * 20, "X-Forwarded-For": "203.0.113.7"}
    ).json() == {"ip": PEER}


def test_login_ip_limit_is_per_client_behind_the_proxy(
    make_client: Callable[[str | None], TestClient],
) -> None:
    client = make_client(SECRET)
    for _ in range(5):
        assert _bad_login(client, _via_proxy("203.0.113.1")) == 401
    assert _bad_login(client, _via_proxy("203.0.113.1")) == 429  # same client shares the counter
    assert _bad_login(client, _via_proxy("203.0.113.2")) == 401  # another client is unaffected
    assert _bad_login(client, _via_proxy("2001:db8::1")) == 401  # so is an IPv6 client


def test_spoofed_forwarded_for_does_not_evade_the_limit(
    make_client: Callable[[str | None], TestClient],
) -> None:
    client = make_client(SECRET)
    for index in range(5):
        assert _bad_login(client, {"X-Forwarded-For": f"203.0.113.{index}"}) == 401
    assert _bad_login(client, {"X-Forwarded-For": "198.51.100.9"}) == 429  # all counted as the peer


def test_feature_off_counts_every_client_together(make_client: Callable[[str | None], TestClient]) -> None:
    client = make_client(None)
    for index in range(5):
        assert _bad_login(client, _via_proxy(f"203.0.113.{index}")) == 401
    assert _bad_login(client, _via_proxy("198.51.100.9")) == 429


def test_account_limit_still_applies_across_clients_behind_the_proxy(
    make_client: Callable[[str | None], TestClient],
) -> None:
    client = make_client(SECRET)
    email = f"victim-{uuid.uuid4().hex[:12]}@example.com"
    for index in range(5):
        response = client.post(
            f"{AUTH}/login",
            json={"email": email, "password": "wrong password!!"},
            headers=_via_proxy(f"203.0.113.{index}"),
        )
        assert response.status_code == 401
    sixth = client.post(
        f"{AUTH}/login",
        json={"email": email, "password": "wrong password!!"},
        headers=_via_proxy("198.51.100.50"),
    )
    assert sixth.status_code == 429


def test_register_limit_is_per_forwarded_client(make_client: Callable[[str | None], TestClient]) -> None:
    client = make_client(SECRET)

    def register(ip: str) -> int:
        body = {
            "name": "Ada",
            "email": f"u-{uuid.uuid4().hex[:12]}@example.com",
            "password": "correct horse battery",
        }
        return int(client.post(f"{AUTH}/register", json=body, headers=_via_proxy(ip)).status_code)

    for _ in range(5):
        assert register("203.0.113.1") == 201
    assert register("203.0.113.1") == 429
    assert register("203.0.113.2") == 201


def test_secret_never_reaches_logs_or_responses(
    make_client: Callable[[str | None], TestClient], caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client(SECRET)
    with caplog.at_level(logging.DEBUG):
        responses = [
            client.get("/probe/ip", headers=_via_proxy("203.0.113.7")),
            client.get("/probe/ip", headers=_via_proxy("not-an-ip")),
            client.get("/nope", headers=_via_proxy("203.0.113.7")),
        ]
        for _ in range(6):
            responses.append(
                client.post(
                    f"{AUTH}/login",
                    json={"email": "bad@example.com", "password": "x"},
                    headers=_via_proxy("203.0.113.7"),
                )
            )
    assert SECRET not in caplog.text
    assert "x-proxy-secret" not in caplog.text.lower()
    for response in responses:
        assert SECRET not in response.text
        assert all(
            SECRET not in value and name.lower() != "x-proxy-secret"
            for name, value in response.headers.items()
        )
    assert SECRET not in client.get("/openapi.json").text
    assert "x-proxy-secret" not in client.get("/openapi.json").text.lower()
