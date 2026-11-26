"""Handler of the periodic ``EXPIRE_QUOTATIONS`` job.

Moves ``SENT`` and ``SENDING_EMAIL`` quotations whose ``expires_at`` has passed to ``EXPIRED``
through the state machine. Confirmation checks ``expires_at`` itself, so the sweep only tidies
statuses. Revoking confirmation tokens belongs to the orders module (a later task).

Idempotent: expired rows no longer match. Batches commit separately, rows are taken with
``FOR UPDATE SKIP LOCKED`` so a confirmation holding a row is not blocked or overtaken.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.infrastructure.job_queue.queue import ClaimedJob
from app.modules.quotations import state_machine as sm
from app.modules.quotations.context import WorkflowContext
from app.modules.quotations.models import Quotation

BATCH_SIZE = 200


def expire_quotations(ctx: WorkflowContext, _job: ClaimedJob) -> dict[str, Any]:
    now = ctx.clock()
    expired = 0
    while True:
        with ctx.factory() as session, session.begin():
            rows = session.scalars(
                select(Quotation)
                .where(
                    Quotation.status.in_((sm.SENT, sm.SENDING_EMAIL)),
                    Quotation.expires_at <= now,
                )
                .order_by(Quotation.expires_at, Quotation.id)
                .limit(BATCH_SIZE)
                .with_for_update(skip_locked=True)
            ).all()
            for quotation in rows:
                sm.transition(quotation, sm.EXPIRED)
                quotation.completed_at = now
            expired += len(rows)
        if len(rows) < BATCH_SIZE:
            return {"expired": expired}
