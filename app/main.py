"""FastAPI application factory. Run with ``uvicorn --factory app.main:create_app --no-access-log``.

``--no-access-log`` turns off uvicorn's own access log, which would print raw paths (and so
confirmation tokens). The app logs requests itself with route templates.
"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core import health
from app.core.clock import utc_now
from app.core.config import Settings, load_settings_or_exit
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import CorrelationIdMiddleware
from app.infrastructure.catalog import build_catalog_service, build_ondemand_client
from app.infrastructure.pdf_store import build_pdf_store
from app.infrastructure.persistence import registry  # noqa: F401  (registers every table for foreign keys)
from app.modules.admin import api as admin_api
from app.modules.authentication import api as auth_api
from app.modules.authentication.rate_limit import RateLimiter
from app.modules.cad import api as cad_api
from app.modules.cad import download_api
from app.modules.configuration import api as configuration_api
from app.modules.inventory import admin_api as inventory_admin_api
from app.modules.materials import admin_api as materials_admin_api
from app.modules.orders import api as orders_api
from app.modules.production import admin_api as production_admin_api
from app.modules.products import api as products_api
from app.modules.quotations import admin_api as quotations_admin_api
from app.modules.quotations import api as quotations_api
from app.modules.users import api as users_api

API_PREFIX = "/api/v1"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings_or_exit()
    configure_logging()

    app = FastAPI(title="Marketplace API", version="0.1.0", docs_url="/docs", openapi_url="/openapi.json")
    app.state.settings = settings
    # None when CATALOG_ENABLED is false. The clock is read at call time so tests can move it.
    app.state.catalog = build_catalog_service(settings, lambda: getattr(app.state, "clock", utc_now)())
    # The on-demand build client, or None when CAD_ONDEMAND_ENABLED is false (then the model endpoint keeps
    # its 404 for a configuration that is not a pre-generated combination).
    app.state.ondemand = build_ondemand_client(settings)
    # The temporary PDF store of TEMP_PDF_STORE (a directory by default; the S3 prefix needs no shared disk).
    app.state.pdf_store = build_pdf_store(settings)
    app.state.rate_limiter = RateLimiter()  # in-process, single-process only (see rate_limit.py)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(orders_api.ConfirmationHeadersMiddleware, api_prefix=API_PREFIX)
    # Added last so it is the outermost middleware and covers every response.
    app.add_middleware(CorrelationIdMiddleware)

    register_exception_handlers(app)
    app.include_router(health.router, prefix=API_PREFIX)
    app.include_router(auth_api.router, prefix=API_PREFIX)
    app.include_router(users_api.router, prefix=API_PREFIX)
    app.include_router(products_api.router, prefix=API_PREFIX)
    app.include_router(configuration_api.router, prefix=API_PREFIX)
    app.include_router(quotations_api.router, prefix=API_PREFIX)
    app.include_router(orders_api.confirmations_router, prefix=API_PREFIX)
    app.include_router(orders_api.quotation_confirm_router, prefix=API_PREFIX)
    app.include_router(orders_api.orders_router, prefix=API_PREFIX)
    app.include_router(orders_api.admin_router, prefix=API_PREFIX)
    # Admin API (role ADMIN only, tag "admin"): every router uses require_admin on every route.
    for admin_router in (
        admin_api.router,
        materials_admin_api.router,
        inventory_admin_api.router,
        production_admin_api.router,
        quotations_admin_api.router,
    ):
        app.include_router(admin_router, prefix=API_PREFIX)
    app.include_router(download_api.router, prefix=API_PREFIX)
    if settings.INTERNAL_API_ENABLED and settings.CAD_WORKER_ENABLED:
        # Worker-only routes under /internal. Absent (404) when switched off.
        app.include_router(cad_api.router, prefix=API_PREFIX)
    return app
