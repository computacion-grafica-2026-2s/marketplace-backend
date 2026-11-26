"""What the quotation workflow (worker handlers) needs: sessions, settings and a clock."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import Clock
from app.core.config import Settings


@dataclass(frozen=True)
class WorkflowContext:
    factory: sessionmaker[Session]
    settings: Settings
    clock: Clock
