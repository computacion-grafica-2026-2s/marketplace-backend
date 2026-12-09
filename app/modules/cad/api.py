"""Internal CAD API for CAD workers (mounted at ``/api/v1/internal/cad``).

Not for browsers: only the worker credential is accepted (``require_cad_worker``), a user JWT gives 401.
Routes are mounted only when ``INTERNAL_API_ENABLED`` and ``CAD_WORKER_ENABLED`` are true (see
``app/main.py``), and the whole ``/internal`` prefix can be restricted by network. Routers hold no
business logic: see ``service.py``.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import Clock, get_clock
from app.core.config import Settings
from app.core.database import get_session
from app.modules.authentication.dependencies import get_app_settings
from app.modules.cad import service
from app.modules.cad.errors import InvalidWorkerCredentialError
from app.modules.cad.schemas import ClaimRequest, HeartbeatRequest, HeartbeatResponse, ResultResponse
from app.modules.quotations.context import WorkflowContext

_bearer = HTTPBearer(auto_error=False, description="Worker credential (CAD_WORKER_API_KEY)")
_MAX_RESULT_PART_BYTES = 64 * 1024


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).digest()


def check_worker_credential(presented: str | None, settings: Settings) -> None:
    """401 unless ``presented`` equals ``CAD_WORKER_API_KEY`` (constant-time comparison).

    Both values are hashed first so that the comparison time does not depend on their lengths. A browser
    JWT is just a wrong value here. The credential is never logged.
    """
    if presented is None:
        raise InvalidWorkerCredentialError()
    expected = settings.CAD_WORKER_API_KEY.get_secret_value()
    if not hmac.compare_digest(_digest(presented), _digest(expected)):
        raise InvalidWorkerCredentialError()


def require_cad_worker(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> None:
    """Dependency of every internal route (it also documents the scheme in OpenAPI)."""
    check_worker_credential(None if credentials is None else credentials.credentials, settings)


class WorkerRoute(APIRoute):
    """Checks the credential BEFORE the request body is read, so an unauthenticated client cannot make the
    server parse or spool a large multipart upload."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            scheme, _, value = request.headers.get("authorization", "").partition(" ")
            presented = value.strip() if scheme.lower() == "bearer" and value.strip() else None
            check_worker_credential(presented, request.app.state.settings)
            return await handler(request)

        return guarded


router = APIRouter(prefix="/internal/cad", tags=["internal-cad"], route_class=WorkerRoute)


def get_cad_context(
    session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
    request: Request,
) -> WorkflowContext:
    """Services open their own short transactions: give them a factory bound to the request's engine."""
    factory = sessionmaker(bind=session.get_bind(), autoflush=False, expire_on_commit=False)
    return WorkflowContext(factory, settings, clock, pdf_store=request.app.state.pdf_store)


Context = Annotated[WorkflowContext, Depends(get_cad_context)]
_PROTECTED = [Depends(require_cad_worker)]


@router.post(
    "/jobs/claim",
    dependencies=_PROTECTED,
    responses={200: {"description": "cad-job payload"}, 204: {"description": "No job"}},
)
def claim_job(body: ClaimRequest, ctx: Context) -> Any:
    payload = service.claim_job(ctx, body.worker_id, body.supported_contract_versions)
    if payload is None:
        return Response(status_code=204)
    return payload


@router.post("/jobs/{job_id}/heartbeat", dependencies=_PROTECTED, response_model=HeartbeatResponse)
def heartbeat(job_id: uuid.UUID, body: HeartbeatRequest, ctx: Context) -> HeartbeatResponse:
    expires = service.heartbeat(ctx, job_id, body.worker_id)
    return HeartbeatResponse(job_id=job_id, lock_expires_at=expires.isoformat())


@router.post("/jobs/{job_id}/result", dependencies=_PROTECTED, response_model=ResultResponse)
def submit_result(
    job_id: uuid.UUID,
    ctx: Context,
    result: Annotated[str, Form(max_length=_MAX_RESULT_PART_BYTES)],
    pdf: Annotated[UploadFile | None, File()] = None,
) -> ResultResponse:
    # The file name of the upload is ignored: the stored name is generated by the backend.
    outcome = service.submit_result(ctx, job_id, result, None if pdf is None else pdf.file)
    return ResultResponse(job_id=job_id, job_status=outcome.job_status, status=outcome.status.value)
