"""Short-lived signed links for the quotation PDF download (fallback for PDFs too large to attach).

The signature is ``HMAC-SHA256(APP_SECRET_KEY, "quotation-pdf:v1:{quotation_id}:{expires}")`` in hex, where
``expires`` is a Unix timestamp in whole seconds. The link grants one thing: reading the PDF of ONE
quotation until ``expires``. The prefix separates these signatures from any other use of the key (the access
tokens are JWTs with their own format). Verification is constant time and also rejects expired links.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from datetime import UTC, datetime

_PURPOSE = "quotation-pdf:v1"
_EXPIRES = re.compile(r"^[0-9]{1,12}$")
_SIGNATURE = re.compile(r"^[a-f0-9]{64}$")


def _message(quotation_id: uuid.UUID, expires: int) -> bytes:
    return f"{_PURPOSE}:{quotation_id}:{expires}".encode("ascii")


def _mac(secret: str, quotation_id: uuid.UUID, expires: int) -> str:
    return hmac.new(secret.encode("utf-8"), _message(quotation_id, expires), hashlib.sha256).hexdigest()


def sign_pdf_download(secret: str, quotation_id: uuid.UUID, expires_at: datetime) -> tuple[int, str]:
    """``(expires, signature)`` for a link that stops working at ``expires_at`` (whole seconds,
    rounded up)."""
    expires = int(expires_at.astimezone(UTC).timestamp())
    if expires_at.timestamp() > expires:
        expires += 1
    return expires, _mac(secret, quotation_id, expires)


def verify_pdf_download(
    secret: str, quotation_id: uuid.UUID, expires: str, signature: str, now: datetime
) -> bool:
    """``True`` only for an untampered, unexpired link for exactly this quotation."""
    if not _EXPIRES.fullmatch(expires) or not _SIGNATURE.fullmatch(signature):
        return False
    expected = _mac(secret, quotation_id, int(expires))
    if not hmac.compare_digest(expected, signature):
        return False
    return now.timestamp() < int(expires)
