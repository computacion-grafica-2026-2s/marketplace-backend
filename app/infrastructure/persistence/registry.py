"""Imports every module's models so ``Base.metadata`` is complete (used by Alembic and tests)."""

from app.infrastructure.job_queue.models import Job
from app.infrastructure.persistence.base import Base
from app.modules.authentication.models import RefreshToken
from app.modules.inventory.models import InventoryReservation
from app.modules.materials.models import (
    AdminAuditLog,
    Material,
    MaterialPrice,
    PricingParameter,
    TransportRate,
)
from app.modules.notifications.models import EmailLog
from app.modules.orders.models import ConfirmationToken, Order
from app.modules.production.models import (
    OperationComponentInput,
    OperationDependency,
    OperationMaterial,
    ProductComponent,
    ProductionOperation,
)
from app.modules.products.models import Product, ProductParameter
from app.modules.quotations.models import Quotation, QuotationMaterial
from app.modules.users.models import User

__all__ = [
    "AdminAuditLog",
    "Base",
    "ConfirmationToken",
    "EmailLog",
    "InventoryReservation",
    "Job",
    "Material",
    "MaterialPrice",
    "OperationComponentInput",
    "OperationDependency",
    "OperationMaterial",
    "Order",
    "PricingParameter",
    "Product",
    "ProductComponent",
    "ProductParameter",
    "ProductionOperation",
    "Quotation",
    "QuotationMaterial",
    "RefreshToken",
    "TransportRate",
    "User",
]
