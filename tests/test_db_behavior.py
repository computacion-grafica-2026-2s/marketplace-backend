"""Database behavior verified against docs/phase1/schema.sql, ported to the migrated database.

Each test runs inside a transaction that is rolled back, so tests do not affect each other.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError


@pytest.fixture
def conn(migrated_engine: Engine) -> Iterator[Connection]:
    with migrated_engine.connect() as connection:
        transaction = connection.begin()
        try:
            yield connection
        finally:
            transaction.rollback()


def insert(conn: Connection, sql: str, **params: Any) -> uuid.UUID:
    """Run an INSERT ... RETURNING id and return the new id."""
    value = conn.execute(text(sql), params).scalar_one()
    assert isinstance(value, uuid.UUID)
    return value


def make_user(conn: Connection, email: str = "customer@example.invalid") -> uuid.UUID:
    return insert(
        conn,
        "INSERT INTO users (name, email, password_hash) VALUES ('Test', :email, 'x') RETURNING id",
        email=email,
    )


def make_product(conn: Connection) -> uuid.UUID:
    return insert(
        conn,
        "INSERT INTO products (code, name, inventor_template_id) "
        "VALUES (:code, 'PLACEHOLDER product', 'tpl') RETURNING id",
        code=f"P-{uuid.uuid4().hex[:8]}",
    )


def make_material(conn: Connection) -> uuid.UUID:
    return insert(
        conn,
        "INSERT INTO materials (code, name, unit, on_hand_quantity) "
        "VALUES (:code, 'PLACEHOLDER material', 'kg', 100) RETURNING id",
        code=f"M-{uuid.uuid4().hex[:8]}",
    )


def make_quotation(conn: Connection, status: str = "PENDING") -> uuid.UUID:
    return insert(
        conn,
        """
        INSERT INTO quotations (user_id, product_id, status, configuration, destination,
                                destination_country_code, currency, validity_days, expires_at,
                                total_price)
        VALUES (:user_id, :product_id, :status, '{"table_width": "1200"}', '{"country": "CO"}',
                'CO', 'USD', 7, now() + interval '7 days', 100.00)
        RETURNING id
        """,
        user_id=make_user(conn, f"{uuid.uuid4().hex}@example.invalid"),
        product_id=make_product(conn),
        status=status,
    )


def make_quotation_material(
    conn: Connection, quotation_id: uuid.UUID, required: str, planned: str, missing: str
) -> uuid.UUID:
    return insert(
        conn,
        """
        INSERT INTO quotation_materials (quotation_id, material_id, material_code, material_name, unit,
                                         required_quantity, stock_available_quantity,
                                         planned_stock_quantity, missing_quantity, unit_price, subtotal)
        VALUES (:q, :m, 'M', 'PLACEHOLDER', 'kg', :required, 10, :planned, :missing, 1, 1)
        RETURNING id
        """,
        q=quotation_id,
        m=make_material(conn),
        required=required,
        planned=planned,
        missing=missing,
    )


def make_order(conn: Connection, quotation_id: uuid.UUID, user_id: uuid.UUID) -> uuid.UUID:
    return insert(
        conn,
        "INSERT INTO orders (quotation_id, user_id) VALUES (:q, :u) RETURNING id",
        q=quotation_id,
        u=user_id,
    )


def constraint_of(exc: IntegrityError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def test_duplicate_email_differing_only_by_case_is_rejected(conn: Connection) -> None:
    make_user(conn, "Ana@Example.invalid")
    with pytest.raises(IntegrityError) as info, conn.begin_nested():
        make_user(conn, "ana@example.INVALID")
    assert constraint_of(info.value) == "ux_users_email_lower"


def test_reserved_quantity_above_on_hand_is_rejected(conn: Connection) -> None:
    with pytest.raises(IntegrityError) as info, conn.begin_nested():
        conn.execute(
            text(
                "INSERT INTO materials (code, name, unit, on_hand_quantity, reserved_quantity) "
                "VALUES ('M-X', 'PLACEHOLDER', 'kg', 5, 6)"
            )
        )
    assert constraint_of(info.value) == "materials_check"


def test_quotation_material_with_planned_plus_missing_not_equal_required_is_rejected(
    conn: Connection,
) -> None:
    quotation_id = make_quotation(conn)
    with pytest.raises(IntegrityError) as info, conn.begin_nested():
        make_quotation_material(conn, quotation_id, required="10", planned="4", missing="5")
    assert constraint_of(info.value) == "quotation_materials_check"
    # The consistent row is accepted.
    make_quotation_material(conn, quotation_id, required="10", planned="4", missing="6")


def test_snapshot_is_immutable_in_generating_cad_but_status_can_change(conn: Connection) -> None:
    quotation_id = make_quotation(conn, status="GENERATING_CAD")

    with pytest.raises(DBAPIError, match="immutable"), conn.begin_nested():
        conn.execute(
            text('UPDATE quotations SET configuration = \'{"table_width": "9999"}\' WHERE id = :id'),
            {"id": quotation_id},
        )
    with pytest.raises(DBAPIError, match="immutable"), conn.begin_nested():
        conn.execute(text("UPDATE quotations SET total_price = 1 WHERE id = :id"), {"id": quotation_id})

    conn.execute(text("UPDATE quotations SET status = 'GENERATING_PDF' WHERE id = :id"), {"id": quotation_id})
    status = conn.execute(
        text("SELECT status FROM quotations WHERE id = :id"), {"id": quotation_id}
    ).scalar_one()
    assert status == "GENERATING_PDF"


def test_snapshot_can_change_while_pending(conn: Connection) -> None:
    quotation_id = make_quotation(conn, status="PENDING")
    conn.execute(text("UPDATE quotations SET total_price = 55 WHERE id = :id"), {"id": quotation_id})


def test_quotation_materials_update_after_sent_is_rejected(conn: Connection) -> None:
    quotation_id = make_quotation(conn, status="PENDING")
    material_row = make_quotation_material(conn, quotation_id, required="10", planned="4", missing="6")
    conn.execute(text("UPDATE quotation_materials SET unit_price = 2 WHERE id = :id"), {"id": material_row})

    conn.execute(text("UPDATE quotations SET status = 'SENT' WHERE id = :id"), {"id": quotation_id})
    with pytest.raises(DBAPIError, match="immutable"), conn.begin_nested():
        conn.execute(
            text("UPDATE quotation_materials SET unit_price = 3 WHERE id = :id"), {"id": material_row}
        )
    with pytest.raises(DBAPIError, match="immutable"), conn.begin_nested():
        conn.execute(text("DELETE FROM quotation_materials WHERE id = :id"), {"id": material_row})


def test_second_order_for_the_same_quotation_is_rejected(conn: Connection) -> None:
    quotation_id = make_quotation(conn)
    user_id = conn.execute(
        text("SELECT user_id FROM quotations WHERE id = :id"), {"id": quotation_id}
    ).scalar_one()
    make_order(conn, quotation_id, user_id)
    with pytest.raises(IntegrityError) as info, conn.begin_nested():
        make_order(conn, quotation_id, user_id)
    assert constraint_of(info.value) == "orders_quotation_id_key"


def test_duplicate_job_idempotency_key_is_rejected(conn: Connection) -> None:
    sql = (
        "INSERT INTO jobs (job_type, worker_type, idempotency_key) "
        "VALUES ('EXPIRE_QUOTATIONS', 'BACKEND', 'expire:1')"
    )
    conn.execute(text(sql))
    with pytest.raises(IntegrityError) as info, conn.begin_nested():
        conn.execute(text(sql))
    assert constraint_of(info.value) == "jobs_idempotency_key_key"


def test_processing_job_without_lock_fields_is_rejected(conn: Connection) -> None:
    with pytest.raises(IntegrityError) as info, conn.begin_nested():
        conn.execute(
            text(
                "INSERT INTO jobs (job_type, worker_type, idempotency_key, status) "
                "VALUES ('EXPIRE_QUOTATIONS', 'BACKEND', 'k1', 'PROCESSING')"
            )
        )
    assert constraint_of(info.value) == "jobs_check"
    conn.execute(
        text(
            "INSERT INTO jobs (job_type, worker_type, idempotency_key, status, locked_at, locked_by) "
            "VALUES ('EXPIRE_QUOTATIONS', 'BACKEND', 'k2', 'PROCESSING', now(), 'worker-1')"
        )
    )


@pytest.mark.parametrize(
    ("table", "constraint"),
    [
        ("quotations", "quotations_status_check"),
        ("orders", "orders_status_check"),
        ("jobs", "jobs_status_check"),
    ],
)
def test_invalid_status_is_rejected(conn: Connection, table: str, constraint: str) -> None:
    with pytest.raises(IntegrityError) as info, conn.begin_nested():
        if table == "quotations":
            make_quotation(conn, status="BOGUS")
        elif table == "orders":
            quotation_id = make_quotation(conn)
            user_id = conn.execute(
                text("SELECT user_id FROM quotations WHERE id = :id"), {"id": quotation_id}
            ).scalar_one()
            conn.execute(
                text("INSERT INTO orders (quotation_id, user_id, status) VALUES (:q, :u, 'BOGUS')"),
                {"q": quotation_id, "u": user_id},
            )
        else:
            conn.execute(
                text(
                    "INSERT INTO jobs (job_type, worker_type, idempotency_key, status) "
                    "VALUES ('EXPIRE_QUOTATIONS', 'BACKEND', 'k', 'BOGUS')"
                )
            )
    assert constraint_of(info.value) == constraint
