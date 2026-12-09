"""Public route of the signed PDF download (see ``download.py``). Mounted at ``/api/v1/downloads``."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from app.core.clock import Clock, get_clock
from app.core.config import Settings
from app.core.database import get_session
from app.modules.authentication.dependencies import get_app_settings
from app.modules.cad import download

router = APIRouter(prefix="/downloads", tags=["downloads"])


@router.get(
    "/quotations/{quotation_id}/pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}, 404: {"description": "Invalid, expired or gone"}},
)
def download_quotation_pdf(
    request: Request,
    quotation_id: str,
    session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
    expires: Annotated[str | None, Query(max_length=20)] = None,
    signature: Annotated[str | None, Query(max_length=128)] = None,
) -> Response:
    content = download.load_signed_pdf(
        session,
        settings,
        quotation_id=quotation_id,
        expires=expires,
        signature=signature,
        now=clock(),
        pdf_store=request.app.state.pdf_store,
    )
    return Response(
        content=content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="quotation.pdf"',
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )
