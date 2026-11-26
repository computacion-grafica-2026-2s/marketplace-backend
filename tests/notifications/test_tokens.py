"""Confirmation token issuing (app/modules/orders/tokens.py)."""

from __future__ import annotations

import hashlib
import re
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.modules.orders import tokens
from app.modules.orders.models import ConfirmationToken
from tests.notifications.conftest import tokens_of
from tests.quotations.conftest import FakeClock, make_user, new_quotation


def test_tokens_are_256_bit_url_safe_and_unique() -> None:
    issued = {tokens.generate_token() for _ in range(200)}
    assert len(issued) == 200
    for token in issued:
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)  # 32 bytes in unpadded base64url


def test_only_the_sha256_digest_is_stored(session: Session, cad_settings: Settings, clock: FakeClock) -> None:
    quotation = new_quotation(session, cad_settings, clock, make_user(session))
    raw = tokens.revoke_and_issue(session, quotation.id, quotation.expires_at, clock())
    session.commit()
    (row,) = tokens_of(session, quotation.id)
    assert isinstance(row.token_hash, bytes) and len(row.token_hash) == 32
    assert row.token_hash == hashlib.sha256(raw.encode()).digest() == tokens.hash_token(raw)
    assert raw.encode() not in row.token_hash and row.expires_at == quotation.expires_at
    assert (row.revoked_at, row.used_at, row.last_outcome) == (None, None, None)


def test_issuing_again_revokes_the_live_token_and_keeps_one_live(
    session: Session, cad_settings: Settings, clock: FakeClock
) -> None:
    quotation = new_quotation(session, cad_settings, clock, make_user(session))
    first = tokens.revoke_and_issue(session, quotation.id, quotation.expires_at, clock())
    session.commit()
    clock.advance(minutes=5)
    second = tokens.revoke_and_issue(session, quotation.id, quotation.expires_at, clock())
    session.commit()
    rows = tokens_of(session, quotation.id)
    assert len(rows) == 2 and first != second
    assert [row.revoked_at for row in rows] == [clock(), None]
    assert tokens.live_token_hashes(session, quotation.id) == [tokens.hash_token(second)]


def test_the_database_allows_only_one_live_token(
    session: Session, cad_settings: Settings, clock: FakeClock
) -> None:
    quotation = new_quotation(session, cad_settings, clock, make_user(session))
    tokens.revoke_and_issue(session, quotation.id, quotation.expires_at, clock())
    session.commit()
    session.add(
        ConfirmationToken(
            quotation_id=quotation.id,
            token_hash=b"x" * 32,
            expires_at=quotation.expires_at,
            created_at=clock() + timedelta(seconds=1),
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_a_revoked_token_is_not_deleted(session: Session, cad_settings: Settings, clock: FakeClock) -> None:
    quotation = new_quotation(session, cad_settings, clock, make_user(session))
    tokens.revoke_and_issue(session, quotation.id, quotation.expires_at, clock())
    assert tokens.revoke_live_tokens(session, quotation.id, clock()) == 1
    assert tokens.revoke_live_tokens(session, quotation.id, clock()) == 0
    session.commit()
    assert session.scalars(select(ConfirmationToken.revoked_at)).one() == clock()
