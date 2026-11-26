"""Request and response bodies of the internal CAD API (the job payload and result use JSON Schema)."""

from __future__ import annotations

import uuid
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

WorkerId = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[\x21-\x7e]+$")]
ContractVersion = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,6}\.[0-9]{1,6}$")]


class ClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: WorkerId
    supported_contract_versions: Annotated[list[ContractVersion], Field(min_length=1, max_length=20)]


class HeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: WorkerId


class HeartbeatResponse(BaseModel):
    job_id: uuid.UUID
    lock_expires_at: str


class ResultResponse(BaseModel):
    job_id: uuid.UUID
    job_status: str
    status: str
