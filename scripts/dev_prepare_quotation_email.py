"""Development helper: drive one quotation to ``SENDING_EMAIL`` so the real email worker can send it.

Run it against a migrated and seeded development database (``APP_ENV=development``) while the API runs
(``uvicorn``, same environment)::

    uv run python -m scripts.dev_prepare_quotation_email --email customer@example.com

It creates (or reuses) a customer, creates a DRONE_CHASSIS quotation (no 3D models: the job is for the CAD
worker), runs the calculation as the quotation
worker would, then acts as the CAD worker: claims the CAD job and submits a minimal valid PDF
through the internal
HTTP API (``CAD_WORKER_API_KEY`` from the environment). The result is a queued ``SEND_QUOTATION_EMAIL``
job. Start
``python -m app.workers.email_worker`` to send it (see README, "Manual check with Mailpit").

``--pdf-extra-bytes N`` pads the PDF with N bytes of comment so a PDF larger than
``EMAIL_MAX_ATTACHMENT_BYTES`` can be tried (download-link mode). Nothing secret is printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.config import Settings, load_settings_or_exit
from app.core.database import get_session_factory
from app.infrastructure.persistence import registry  # noqa: F401  (registers every table)
from app.modules.products.models import Product
from app.modules.quotations import service as quotation_service
from app.modules.quotations.models import Quotation
from app.modules.quotations.schemas import QuotationCreate
from app.modules.users.models import User
from app.workers.quotation_worker import QuotationWorker


def minimal_pdf(extra_bytes: int = 0) -> bytes:
    """A one-page PDF with a correct cross-reference table (opens in any viewer)."""
    content = b"BT /F1 18 Tf 72 720 Td (Quotation drawing - development PDF) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    body = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    if extra_bytes > 0:
        body += b"%" + b"x" * extra_bytes + b"\n"
    xref_at = len(body)
    body += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        body += f"{offset:010d} 00000 n \n".encode()
    body += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    return bytes(body)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--email", default="customer@example.com", help="recipient (customer account)")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000", help="running API (uvicorn)")
    parser.add_argument("--pdf-extra-bytes", type=int, default=0, help="pad the PDF (download-link mode)")
    args = parser.parse_args(argv)

    settings = load_settings_or_exit()
    if settings.APP_ENV not in ("development", "test"):
        print("refusing to run outside development or test", file=sys.stderr)
        return 2
    factory = get_session_factory()
    now = datetime.now(UTC)

    with factory() as session:
        user = session.scalars(select(User).where(User.email == args.email)).first()
        if user is None:
            user = User(name="Dev Customer", email=args.email, password_hash="!not-a-valid-password-hash")
            session.add(user)
            session.commit()
        product = session.scalars(select(Product).where(Product.code == "DRONE_CHASSIS")).one()
        request = QuotationCreate.model_validate(
            {
                "product_id": str(product.id),
                "configuration": {"arm_length": 250, "frame_material": "aluminium"},
                "destination": {
                    "country_code": "CO",
                    "city": "Bogota",
                    "postal_code": "110111",
                    "address_line": "Calle 1 # 2-3",
                },
            }
        )
        quotation = quotation_service.create_quotation(
            session, user=user, request=request, settings=settings, now=now
        )
        quotation_id = quotation.id

    worker = QuotationWorker(factory, settings, worker_id="dev-prepare")
    for _ in range(20):  # the calculation job is normally the first due job of a fresh database
        if not worker.run_once():
            break
        with factory() as session:
            current = session.get(Quotation, quotation_id)
            if current is not None and current.status == "GENERATING_CAD":
                break

    return _act_as_cad_worker(args, settings, quotation_id)


def _act_as_cad_worker(args: argparse.Namespace, settings: Settings, quotation_id: uuid.UUID) -> int:
    """Claim the CAD job and submit a PDF through the internal HTTP API, as the CAD worker does."""
    import httpx  # development dependency

    key = settings.CAD_WORKER_API_KEY.get_secret_value()
    base = f"{args.api_url.rstrip('/')}/api/v1/internal/cad"
    headers = {"Authorization": f"Bearer {key}"}
    with httpx.Client(timeout=30) as client:
        claim = client.post(
            f"{base}/jobs/claim",
            headers=headers,
            json={"worker_id": "dev-cad-worker", "supported_contract_versions": ["1.0"]},
        )
        if claim.status_code != 200 or claim.json()["quotation_id"] != str(quotation_id):
            print(f"no CAD job for the new quotation (claim answered {claim.status_code})", file=sys.stderr)
            return 1
        claimed = claim.json()
        pdf = minimal_pdf(args.pdf_extra_bytes)
        moment = datetime.now(UTC).isoformat()
        document = {
            "contract_version": "1.0",
            "job_id": claimed["job_id"],
            "success": True,
            "pdf": {"size_bytes": len(pdf), "sha256": hashlib.sha256(pdf).hexdigest()},
            "metadata": {
                "worker_id": "dev-cad-worker",
                "worker_version": "0.0.0",
                "started_at": moment,
                "finished_at": moment,
            },
        }
        result = client.post(
            f"{base}/jobs/{claimed['job_id']}/result",
            headers=headers,
            data={"result": json.dumps(document)},
            files={"pdf": ("drawing.pdf", pdf, "application/pdf")},
        )
        if result.status_code != 200:
            print(f"the result was refused ({result.status_code})", file=sys.stderr)
            return 1
    print(f"quotation {quotation_id} is SENDING_EMAIL for {args.email}; PDF {len(pdf)} bytes")
    print("start the email worker: uv run python -m app.workers.email_worker")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
