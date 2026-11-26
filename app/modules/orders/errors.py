"""Client-visible errors of the orders module.

The 404 of an unknown token, of a token for somebody else's quotation and of a malformed token are the
same class with the same message, so the three cannot be told apart.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.core.exceptions import AppError, ConflictError, ErrorDetail, NotFoundError
from app.modules.inventory.service import Shortfall


class ConfirmationNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Confirmation link not found.")


class OrderNotFoundError(NotFoundError):
    def __init__(self) -> None:
        super().__init__("Order not found.")


class TokenRevokedError(AppError):
    status_code = 410
    code = "TOKEN_REVOKED"

    def __init__(self) -> None:
        super().__init__("This confirmation link is no longer valid. Use the link of the latest email.")


class QuotationExpiredError(AppError):
    status_code = 410
    code = "QUOTATION_EXPIRED"

    def __init__(self) -> None:
        super().__init__("This quotation has expired. Request a new quotation.")


class InvalidStatusError(ConflictError):
    code = "INVALID_STATUS"

    def __init__(self, message: str = "The quotation cannot be confirmed in its current status.") -> None:
        super().__init__(message)


class InsufficientStockError(ConflictError):
    code = "INSUFFICIENT_STOCK"

    def __init__(self, shortfalls: Sequence[Shortfall]) -> None:
        super().__init__(
            "There is not enough stock to confirm this quotation. Request a refreshed quotation.",
            details=[
                ErrorDetail(field=item.code, issue=f"missing {format(item.missing, 'f')}")
                for item in shortfalls
            ],
        )
