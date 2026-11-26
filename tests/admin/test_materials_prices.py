"""Materials, append-only prices, pricing parameters and transport rates (with their audit rows)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.materials.admin_service import KNOWN_PRICING_KEYS
from app.modules.materials.models import MaterialPrice, PricingParameter, TransportRate
from app.modules.quotations.calculation import FALLBACK_KEYS
from app.modules.quotations.pricing import PRICING_KEYS

from .conftest import ADMIN, FakeClock, audit_count, audit_rows, material_by_code, new_material


def test_known_pricing_keys_match_the_pricing_code() -> None:
    """The key list of the materials module is a copy (layering): it must equal what the calculation reads."""
    assert set(KNOWN_PRICING_KEYS) == set(PRICING_KEYS) | set(FALLBACK_KEYS.values())


# ------------------------------------------------------------------------------------ materials
def test_create_material_audit_and_list(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    created = new_material(
        client,
        admin_headers,
        code="NEW-1",
        name="Plywood",
        description="12 mm",
        unit="m2",
        procurement_lead_time_days="4.5",
    )
    assert created["code"] == "NEW-1"
    assert created["on_hand_quantity"] == "0"
    assert created["reserved_quantity"] == "0"
    assert created["available_quantity"] == "0"
    assert created["procurement_lead_time_days"] == "4.5"
    assert created["current_price"] is None
    assert created["is_active"] is True

    rows = audit_rows(session, "MATERIAL", created["id"])
    assert len(rows) == 1
    assert rows[0].action == "MATERIAL_CREATED"
    assert rows[0].before_value is None
    assert rows[0].after_value == {
        "code": "NEW-1",
        "name": "Plywood",
        "description": "12 mm",
        "unit": "m2",
        "procurement_lead_time_days": "4.5",
        "is_active": True,
    }
    assert rows[0].created_at == clock()

    listing = client.get(f"{ADMIN}/materials", params={"page_size": 100}, headers=admin_headers).json()
    by_code = {item["code"]: item for item in listing["items"]}
    assert "NEW-1" in by_code
    seeded = by_code["WOOD_TABLE"]
    assert seeded["on_hand_quantity"] == "100"
    assert seeded["available_quantity"] == "100"
    assert seeded["procurement_lead_time_days"] == "3"
    assert seeded["current_price"]["unit_price"] == "2.5"
    assert seeded["current_price"]["currency"] == "USD"


def test_duplicate_material_code_is_409(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.post(
        f"{ADMIN}/materials", json={"code": "WOOD_TABLE", "name": "x", "unit": "kg"}, headers=admin_headers
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ALREADY_EXISTS"


def test_patch_material_audit_before_after_and_unknown_lead_time(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    material = new_material(client, admin_headers, procurement_lead_time_days="2")
    clock.advance(seconds=1)  # audit rows are ordered by time
    before = audit_count(session)
    response = client.patch(
        f"{ADMIN}/materials/{material['id']}",
        json={"name": "Renamed", "procurement_lead_time_days": None, "is_active": False},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "Renamed"
    assert body["procurement_lead_time_days"] is None  # unknown, never zero
    assert body["is_active"] is False
    assert body["unit"] == "kg"  # not sent, not changed

    rows = audit_rows(session, "MATERIAL", material["id"])
    assert audit_count(session) == before + 1
    assert rows[-1].action == "MATERIAL_UPDATED"
    assert rows[-1].before_value is not None
    assert rows[-1].after_value is not None
    assert rows[-1].before_value["name"] == "Test material"
    assert rows[-1].before_value["procurement_lead_time_days"] == "2"
    assert rows[-1].before_value["is_active"] is True
    assert rows[-1].after_value["name"] == "Renamed"
    assert rows[-1].after_value["procurement_lead_time_days"] is None
    assert rows[-1].after_value["is_active"] is False


def test_patch_material_cannot_touch_stock_or_price(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    material = new_material(client, admin_headers)
    for field in ("on_hand_quantity", "reserved_quantity", "unit_price", "price", "code"):
        response = client.patch(
            f"{ADMIN}/materials/{material['id']}", json={field: "1"}, headers=admin_headers
        )
        assert response.status_code == 422, field
    assert material_by_code(session, material["code"]).on_hand_quantity == 0
    # null is refused for a required field
    response = client.patch(f"{ADMIN}/materials/{material['id']}", json={"name": None}, headers=admin_headers)
    assert response.status_code == 422


def test_patch_unknown_material_is_404(client: TestClient, admin_headers: dict[str, str]) -> None:
    response = client.patch(
        f"{ADMIN}/materials/00000000-0000-0000-0000-000000000001", json={"name": "x"}, headers=admin_headers
    )
    assert response.status_code == 404


def test_material_numbers_accept_strings_and_numbers_and_reject_bad_values(
    client: TestClient, admin_headers: dict[str, str]
) -> None:
    ok_text = new_material(client, admin_headers, procurement_lead_time_days="1.25")
    ok_number = new_material(client, admin_headers, procurement_lead_time_days=3)
    assert ok_text["procurement_lead_time_days"] == "1.25"
    assert ok_number["procurement_lead_time_days"] == "3"
    for bad in (-1, "abc", "1.234", "NaN", "Infinity"):
        response = client.post(
            f"{ADMIN}/materials",
            json={"code": "BAD-1", "name": "x", "unit": "kg", "procurement_lead_time_days": bad},
            headers=admin_headers,
        )
        assert response.status_code == 422, bad


# -------------------------------------------------------------------------------------- prices
def _add_price(
    client: TestClient,
    headers: dict[str, str],
    material_id: str,
    price: str,
    effective_from: str | None = None,
    **extra: Any,
) -> Any:
    body: dict[str, Any] = {"material_id": material_id, "unit_price": price, "currency": "USD", **extra}
    if effective_from is not None:
        body["effective_from"] = effective_from
    return client.post(f"{ADMIN}/prices", json=body, headers=headers)


def test_prices_are_append_only_with_history_and_current_lookup(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    material = new_material(client, admin_headers)
    mid = material["id"]
    now = clock()
    first = _add_price(
        client, admin_headers, mid, "2.50", (now - timedelta(days=10)).isoformat(), note="first"
    )
    second = _add_price(client, admin_headers, mid, "3", (now - timedelta(days=1)).isoformat())
    future = _add_price(client, admin_headers, mid, "9.9", (now + timedelta(days=5)).isoformat())
    for response in (first, second, future):
        assert response.status_code == 201, response.text
    assert first.json()["unit_price"] == "2.5"
    assert first.json()["note"] == "first"

    # Out of order insertion is fine: an older effective date than the latest row.
    older = _add_price(client, admin_headers, mid, "1", (now - timedelta(days=30)).isoformat())
    assert older.status_code == 201

    history = client.get(f"{ADMIN}/materials/{mid}/prices", headers=admin_headers).json()
    assert history["total"] == 4
    assert [item["unit_price"] for item in history["items"]] == ["9.9", "3", "2.5", "1"]  # newest first

    # Current price = latest effective_from not in the future.
    listing = client.get(f"{ADMIN}/materials", params={"page_size": 100}, headers=admin_headers).json()
    current = next(item for item in listing["items"] if item["id"] == mid)["current_price"]
    assert current["unit_price"] == "3"

    clock.advance(days=6)  # the future row becomes current
    listing = client.get(f"{ADMIN}/materials", params={"page_size": 100}, headers=admin_headers).json()
    assert (
        next(item for item in listing["items"] if item["id"] == mid)["current_price"]["unit_price"] == "9.9"
    )

    # Rows were only ever inserted: no row changed, none disappeared.
    session.rollback()
    rows = list(session.scalars(select(MaterialPrice).where(MaterialPrice.material_id == material["id"])))
    assert len(rows) == 4
    assert sorted(str(row.unit_price) for row in rows) == sorted(["1.0000", "2.5000", "3.0000", "9.9000"])


def test_duplicate_price_effective_from_is_409_and_changes_nothing(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    material = new_material(client, admin_headers)
    when = clock().isoformat()
    assert _add_price(client, admin_headers, material["id"], "1", when).status_code == 201
    count = audit_count(session)
    duplicate = _add_price(client, admin_headers, material["id"], "99", when)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "DUPLICATE_EFFECTIVE_FROM"
    assert audit_count(session) == count  # nothing written, no audit row
    history = client.get(f"{ADMIN}/materials/{material['id']}/prices", headers=admin_headers).json()
    assert [item["unit_price"] for item in history["items"]] == ["1"]


def test_price_audit_row_and_defaults(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock, admin_user: Any
) -> None:
    material = new_material(client, admin_headers)
    response = _add_price(client, admin_headers, material["id"], "4.25")  # effective_from omitted: now
    assert response.status_code == 201
    price = response.json()
    assert price["effective_from"].startswith(clock().strftime("%Y-%m-%dT%H:%M:%S"))
    assert price["created_by"] == str(admin_user.id)
    rows = audit_rows(session, "MATERIAL_PRICE", price["id"])
    assert len(rows) == 1
    assert rows[0].action == "MATERIAL_PRICE_ADDED"
    assert rows[0].actor_user_id == admin_user.id
    assert rows[0].before_value is None
    assert rows[0].after_value == {
        "material_id": material["id"],
        "unit_price": "4.25",
        "currency": "USD",
        "effective_from": clock().isoformat(),
        "note": None,
    }


def test_price_validation(client: TestClient, admin_headers: dict[str, str]) -> None:
    material = new_material(client, admin_headers)
    mid = material["id"]
    assert _add_price(client, admin_headers, mid, "-1").status_code == 422
    assert _add_price(client, admin_headers, mid, "abc").status_code == 422
    assert (
        _add_price(client, admin_headers, mid, "1", "2026-01-01T00:00:00").status_code == 422
    )  # no time zone
    wrong = client.post(
        f"{ADMIN}/prices",
        json={"material_id": mid, "unit_price": "1", "currency": "EUR"},
        headers=admin_headers,
    )
    assert wrong.status_code == 422
    assert wrong.json()["error"]["code"] == "CURRENCY_MISMATCH"
    unknown = _add_price(client, admin_headers, "00000000-0000-0000-0000-000000000001", "1")
    assert unknown.status_code == 404


# ----------------------------------------------------------------------- pricing parameters
def _put_param(client: TestClient, headers: dict[str, str], key: str, value: Any, **extra: Any) -> Any:
    return client.post(
        f"{ADMIN}/pricing-parameters", json={"key": key, "value": value, **extra}, headers=headers
    )


def test_pricing_parameters_append_only_current_and_history(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    now = clock()
    ok = _put_param(
        client,
        admin_headers,
        "margin_percent",
        "12.5",
        unit="percent",
        effective_from=(now - timedelta(days=1)).isoformat(),
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["value"] == "12.5"
    later = _put_param(
        client, admin_headers, "margin_percent", 15, effective_from=(now + timedelta(days=3)).isoformat()
    )
    assert later.status_code == 201

    listing = client.get(f"{ADMIN}/pricing-parameters", headers=admin_headers).json()
    by_key = {item["key"]: item for item in listing["items"]}
    assert set(by_key) >= set(KNOWN_PRICING_KEYS)
    margin = by_key["margin_percent"]
    assert margin["current"]["value"] == "12.5"
    assert [row["value"] for row in margin["history"]] == ["15", "12.5", "0"]  # newest first, seed row last
    assert by_key["labor_rate_per_day.FABRICATION"]["current"]["value"] == "20"
    assert by_key["fallback_duration_days.PROCUREMENT"]["current"] is None  # known key, no row yet

    session.rollback()
    assert (
        len(list(session.scalars(select(PricingParameter).where(PricingParameter.key == "margin_percent"))))
        == 3
    )

    rows = audit_rows(session, "PRICING_PARAMETER", ok.json()["id"])
    assert len(rows) == 1
    assert rows[0].action == "PRICING_PARAMETER_ADDED"
    assert rows[0].before_value is None
    assert rows[0].after_value == {
        "key": "margin_percent",
        "value": "12.5",
        "unit": "percent",
        "effective_from": (now - timedelta(days=1)).isoformat(),
    }


def test_pricing_parameter_validation(
    client: TestClient, admin_headers: dict[str, str], session: Session
) -> None:
    unknown = _put_param(client, admin_headers, "made_up_key", 1)
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "UNKNOWN_PRICING_KEY"
    assert _put_param(client, admin_headers, "labor_rate_per_day.WELDING", 1).status_code == 422
    assert _put_param(client, admin_headers, "margin_percent", -1).status_code == 422
    assert _put_param(client, admin_headers, "tax_percent", "1000.01").status_code == 422
    assert _put_param(client, admin_headers, "overhead_percent", "abc").status_code == 422
    assert _put_param(client, admin_headers, "tax_percent", "1000").status_code == 201
    # A labor rate is not a percentage: it may exceed 1000.
    assert _put_param(client, admin_headers, "labor_rate_per_day.ASSEMBLY", "2500").status_code == 201
    assert _put_param(client, admin_headers, "fallback_duration_days.TRANSPORTATION", "7").status_code == 201
    assert _put_param(client, admin_headers, "fallback_duration_days.PROCUREMENT", "5").status_code == 201


def test_duplicate_pricing_parameter_effective_from_is_409(
    client: TestClient, admin_headers: dict[str, str], clock: FakeClock
) -> None:
    when = clock().isoformat()
    assert _put_param(client, admin_headers, "tax_percent", 5, effective_from=when).status_code == 201
    duplicate = _put_param(client, admin_headers, "tax_percent", 6, effective_from=when)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "DUPLICATE_EFFECTIVE_FROM"


# ------------------------------------------------------------------------------ transport rates
def _put_rate(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    payload = {"country_code": "BR", "duration_days": "6", "price": "20.5", "currency": "USD", **body}
    return client.put(f"{ADMIN}/transport-rates", json=payload, headers=headers)


def test_transport_rate_upsert_with_audit(
    client: TestClient, admin_headers: dict[str, str], session: Session, clock: FakeClock
) -> None:
    created = _put_rate(client, admin_headers)
    assert created.status_code == 200, created.text
    body = created.json()
    assert (body["country_code"], body["region_code"], body["duration_days"], body["price"]) == (
        "BR",
        None,
        "6",
        "20.5",
    )

    clock.advance(seconds=1)  # audit rows are ordered by time
    again = _put_rate(client, admin_headers, duration_days=None, price="22")
    assert again.status_code == 200
    assert again.json()["id"] == body["id"]  # same row, replaced
    assert again.json()["duration_days"] is None  # unknown, never zero

    region = _put_rate(client, admin_headers, region_code="SP", duration_days=2, price=None)
    assert region.json()["id"] != body["id"]
    assert region.json()["price"] is None

    rates = client.get(f"{ADMIN}/transport-rates", headers=admin_headers).json()
    keys = [(r["country_code"], r["region_code"]) for r in rates]
    assert keys == sorted(keys, key=lambda k: (k[0], k[1] or ""))
    assert ("CO", None) in keys
    assert len([k for k in keys if k[0] == "BR"]) == 2

    session.rollback()
    assert len(list(session.scalars(select(TransportRate).where(TransportRate.country_code == "BR")))) == 2

    rows = audit_rows(session, "TRANSPORT_RATE", body["id"])
    assert [row.action for row in rows] == ["TRANSPORT_RATE_CREATED", "TRANSPORT_RATE_UPDATED"]
    assert rows[0].before_value is None
    assert rows[0].after_value == {
        "country_code": "BR",
        "region_code": None,
        "duration_days": "6",
        "price": "20.5",
        "currency": "USD",
        "is_active": True,
    }
    assert rows[1].before_value == rows[0].after_value
    assert rows[1].after_value is not None
    assert rows[1].after_value["duration_days"] is None
    assert rows[1].after_value["price"] == "22"


def test_transport_rate_validation(client: TestClient, admin_headers: dict[str, str]) -> None:
    mismatch = _put_rate(client, admin_headers, currency="EUR")
    assert mismatch.status_code == 422
    assert mismatch.json()["error"]["code"] == "CURRENCY_MISMATCH"
    assert _put_rate(client, admin_headers, currency="usd").status_code == 422
    assert _put_rate(client, admin_headers, country_code="br").status_code == 422
    assert _put_rate(client, admin_headers, country_code="BRA").status_code == 422
    assert _put_rate(client, admin_headers, duration_days=-1).status_code == 422
    assert _put_rate(client, admin_headers, price="-0.01").status_code == 422
    assert _put_rate(client, admin_headers, region_code="").status_code == 422
    assert _put_rate(client, admin_headers, extra_field=1).status_code == 422
