"""Writes to ``admin_audit_log`` (owned by the materials module). Append-only, in the caller's transaction."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.modules.materials.models import AdminAuditLog


def record(
    session: Session,
    *,
    actor_user_id: uuid.UUID,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    now: datetime,
) -> AdminAuditLog:
    """Add one audit row. The caller commits it together with the change it describes."""
    row = AdminAuditLog(
        actor_user_id=actor_user_id,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id),
        before_value=before,
        after_value=after,
        created_at=now,
    )
    session.add(row)
    session.flush()
    return row
