"""Handler of ``CALCULATE_QUOTATION``: planning, pricing and the snapshots, in one transaction.

Order of events (docs/phase1/03-quotations-orders-jobs.md, "Transaction boundaries"):

1. Own short transaction: ``PENDING`` (or ``REQUIRES_REVIEW``) becomes ``CALCULATING``. A job that
   runs again after a crash finds ``CALCULATING`` and simply goes on.
2. One REPEATABLE READ transaction reads the configuration and master data, plans, prices and then
   writes the ``quotation_materials`` rows, every snapshot, the stage durations, the estimate, the
   delivery date and the total price, moves the status to ``GENERATING_CAD`` and enqueues
   ``GENERATE_CAD_PDF``. Everything commits together, or nothing does.
   With the 3D catalog on and models of the product's template in the manifest, the job is a
   catalog job for the backend worker (``_catalog_model``, app/modules/cad/catalog_flow.py), or the
   quotation fails with ``MODEL_NOT_FOUND`` when the combination is missing.
3. The snapshot guard trigger forbids edits once the status is ``GENERATING_CAD``, so snapshot
   columns are written only in step 2, in the same UPDATE as the status change, and never later.

Failure paths:

* Data errors (formula, DAG validation, missing material price, currency mismatch, broken CAD
  mapping, missing master data) roll step 2 back, set ``FAILED`` with a safe ``failure_reason`` code
  in a separate transaction and raise ``NonRetryableJobError`` (the job is not retried).
* An unavailable estimate without fallback sets ``REQUIRES_REVIEW`` (the job succeeds).
* Any other exception (database, unexpected) propagates: the job is retried with backoff and, when
  the attempts are used up, the quotation is set to ``FAILED`` by ``fail_after_dead_job``.

The handler is idempotent. It never writes to ``materials`` (stock stays untouched).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import WEEKDAY_CODES
from app.infrastructure.catalog.errors import CatalogError
from app.infrastructure.catalog.manifest import Manifest, ModelEntry
from app.infrastructure.catalog.ondemand import (
    OnDemandModel,
    OnDemandModelNotAvailableError,
    OnDemandUnavailableError,
)
from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.policy import GENERATE_CAD_PDF, WORKER_BACKEND, WORKER_CAD
from app.infrastructure.job_queue.queue import ClaimedJob, NonRetryableJobError
from app.modules.configuration import domain as configuration_domain
from app.modules.configuration import service as configuration_service
from app.modules.configuration.domain import CadMappingError
from app.modules.materials import service as materials_service
from app.modules.production.domain.errors import DagValidationError, FormulaError, PlanningDataError
from app.modules.production.domain.formula import (
    enum_flags,
    find_flag_collisions,
    parse_condition,
    parse_quantity,
)
from app.modules.production.domain.model import Catalog, EstimateStatus, OperationType
from app.modules.production.domain.planning import PlanningResult, plan_quotation
from app.modules.production.domain.working_calendar import WorkingCalendar
from app.modules.production.repository import ProductionRepository
from app.modules.quotations import pricing, snapshots
from app.modules.quotations import state_machine as sm
from app.modules.quotations.context import WorkflowContext
from app.modules.quotations.models import Quotation, QuotationMaterial
from app.modules.quotations.pricing import (
    MaterialPriceInput,
    ParameterValue,
    PricedOperation,
    PricingError,
    PricingInput,
    PricingResult,
)

logger = logging.getLogger("app.quotations.calculation")

FALLBACK_KEY_PREFIX = "fallback_duration_days."
FALLBACK_KEYS = {
    OperationType.PROCUREMENT: f"{FALLBACK_KEY_PREFIX}PROCUREMENT",
    OperationType.TRANSPORTATION: f"{FALLBACK_KEY_PREFIX}TRANSPORTATION",
}
QUANTITY_STEP = Decimal("0.0001")
CAD_OUTPUT_FORMAT = "PDF"
# Marks the payload of a GENERATE_CAD_PDF job that the backend resolves from the 3D catalog.
SOURCE_CATALOG = "catalog"
# An on-demand PDF has no manifest version (it is built to a free size, not part of a published catalog). The
# catalog job carries this stable sentinel in `catalog.version`; resolve_catalog_pdf only reads the pdf
# path/size/sha256 to fetch_verified/copy from the SAME S3 bucket, so the version value is informational.
ONDEMAND_CATALOG_VERSION = "ondemand"

# failure_reason codes (safe, stable)
REASON_INVALID_FORMULA = "INVALID_FORMULA"
REASON_INVALID_STRUCTURE = "INVALID_PRODUCT_STRUCTURE"
REASON_PLANNING_DATA = "PLANNING_DATA_INVALID"
REASON_CAD_MAPPING = "CAD_MAPPING_INVALID"
REASON_ESTIMATE_UNAVAILABLE = "ESTIMATE_UNAVAILABLE"
REASON_MODEL_NOT_FOUND = "MODEL_NOT_FOUND"  # the catalog has the template but not this combination
# A template of CATALOG_REQUIRED_TEMPLATES while the bucket has no catalog/current.json.
REASON_CATALOG_NOT_PUBLISHED = "CATALOG_NOT_PUBLISHED"
REASON_CALCULATION_FAILED = "CALCULATION_FAILED"  # transient errors that exhausted their retries

OUTCOME_CALCULATED = "CALCULATED"
OUTCOME_REQUIRES_REVIEW = "REQUIRES_REVIEW"
OUTCOME_SKIPPED = "SKIPPED"

_DATA_ERRORS = (FormulaError, DagValidationError, PlanningDataError, PricingError, CadMappingError)


class CalculationDataError(Exception):
    """Internal: a data problem found by the calculation itself (carries the failure reason)."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _reason_for(exc: Exception) -> tuple[str, str]:
    """Failure reason code (stored on the quotation) and detail (stored on the job, safe text)."""
    if isinstance(exc, CalculationDataError):
        return exc.reason, exc.detail
    if isinstance(exc, FormulaError):
        return REASON_INVALID_FORMULA, f"{exc.code}: {exc.message}"
    if isinstance(exc, DagValidationError):
        return REASON_INVALID_STRUCTURE, ",".join(exc.codes) or exc.code
    if isinstance(exc, PlanningDataError):
        return REASON_PLANNING_DATA, f"{exc.code}: {exc.message}"
    if isinstance(exc, PricingError):
        return exc.code, exc.message
    if isinstance(exc, CadMappingError):
        return REASON_CAD_MAPPING, "the product cannot be turned into a CAD job"
    raise TypeError("not a data error")  # pragma: no cover


# ----------------------------------------------------------------------------------- entry point


def calculate_quotation(ctx: WorkflowContext, job: ClaimedJob) -> dict[str, Any]:
    """Run one calculation job. Safe to run twice for the same job."""
    quotation_id = job.quotation_id
    if quotation_id is None:
        raise NonRetryableJobError("the job has no quotation")
    run = int(job.payload.get("run", 1))

    if not _start(ctx, quotation_id):
        return {"outcome": OUTCOME_SKIPPED}
    # Read and validated once, before the transaction: the same instance is used inside it, so the bucket is
    # never read while the quotation row is locked (even if the cache TTL expires meanwhile).
    try:
        manifest = ctx.catalog.manifest() if ctx.catalog is not None else None
    except CatalogError as exc:
        if exc.retryable:
            raise  # the bucket is unreachable for now: the job is retried with its backoff
        # Credentials refused, wrong bucket or endpoint, malformed manifest: a retry cannot fix it.
        _fail_quotation(ctx, job, quotation_id, exc.code)
        raise NonRetryableJobError(exc.code) from exc
    # The slow on-demand HTTP build runs HERE, before the REPEATABLE READ transaction, for the same reason
    # the manifest is read here: the cad-worker call must never happen while the quotation row is locked. A
    # transient OnDemandUnavailableError propagates and the job is retried with backoff (the quotation is not
    # failed); a not-available result becomes the MODEL_NOT_FOUND data error below. The resolved model (or
    # None) is passed into the transaction exactly like the manifest.
    try:
        ondemand_model = _resolve_ondemand(ctx, quotation_id, manifest)
    except OnDemandModelNotAvailableError:
        _fail_quotation(ctx, job, quotation_id, REASON_MODEL_NOT_FOUND)
        raise NonRetryableJobError(f"{REASON_MODEL_NOT_FOUND}: on-demand model not available") from None
    except OnDemandUnavailableError as exc:
        # Transient on-demand outage: let it propagate so the job is retried with backoff, never a permanent
        # quotation failure. No provider text leaks (the exception message is a fixed code).
        logger.warning(
            "on-demand build failed, job will be retried",
            extra={"quotation_id": str(quotation_id), "error_class": type(exc).__name__},
        )
        raise
    try:
        with ctx.factory() as session, session.begin():
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            return _calculate_and_write(ctx, session, quotation_id, run, manifest, ondemand_model)
    except _DATA_ERRORS + (CalculationDataError,) as exc:
        reason, detail = _reason_for(exc)
        _fail_quotation(ctx, job, quotation_id, reason)
        raise NonRetryableJobError(f"{reason}: {detail}") from exc


def _resolve_ondemand(
    ctx: WorkflowContext, quotation_id: uuid.UUID, manifest: Manifest | None
) -> OnDemandModel | None:
    """Build the PDF on demand when the combination is missing, BEFORE the row-locking transaction.

    Returns ``None`` (no on-demand build) unless every condition holds: the catalog is on (``manifest`` is
    not ``None``), an on-demand client is wired (``CAD_ONDEMAND_ENABLED``), the product's template can be
    built on demand (``interior-study`` / ``exterior-study``, never the music box) and the manifest has no
    exact match for the configuration. Otherwise the standard ``_catalog_model`` decision stands (manifest
    hit, CAD worker flow, or ``MODEL_NOT_FOUND``).

    The quotation row is only read, never locked, so this does its slow HTTP work outside the transaction.
    Raises ``OnDemandModelNotAvailableError`` / ``OnDemandUnavailableError`` for the caller to map.
    """
    if ctx.ondemand is None or manifest is None:
        return None
    with ctx.factory() as session:
        quotation = session.get(Quotation, quotation_id)
        if quotation is None:
            return None
        loaded = configuration_service.definitions_for_existing(session, quotation.product_id)
        if loaded is None:
            return None
        product, definitions = loaded
        template_id = product.inventor_template_id
        if not template_id or template_id not in configuration_service.ONDEMAND_TEMPLATES:
            return None
        normalized = configuration_domain.configuration_from_json(quotation.configuration, definitions)
    parameters = configuration_domain.catalog_parameters(normalized)
    if manifest.find(template_id, parameters) is not None:
        return None  # the exact combination is pre-generated: the manifest path handles it
    return ctx.ondemand.build(template_id, parameters)


def _fail_quotation(ctx: WorkflowContext, job: ClaimedJob, quotation_id: uuid.UUID, reason: str) -> None:
    """``FAILED`` with a safe reason, in its own transaction (the caller then ends the job for good)."""
    with ctx.factory() as session, session.begin():
        _apply_failure(session, quotation_id, reason, ctx.clock())
    logger.warning(
        "quotation calculation failed (data error)",
        extra={"job_id": str(job.id), "quotation_id": str(quotation_id), "failure_reason": reason},
    )


def _start(ctx: WorkflowContext, quotation_id: uuid.UUID) -> bool:
    """PENDING or REQUIRES_REVIEW to CALCULATING. ``False`` when there is nothing to calculate."""
    with ctx.factory() as session, session.begin():
        quotation = _lock(session, quotation_id)
        if quotation is None:
            raise NonRetryableJobError("quotation not found")
        if quotation.status in (sm.PENDING, sm.REQUIRES_REVIEW):
            sm.transition(quotation, sm.CALCULATING)
            return True
        return quotation.status == sm.CALCULATING  # a rerun after a crash goes on


def _lock(session: Session, quotation_id: uuid.UUID) -> Quotation | None:
    return session.execute(
        select(Quotation).where(Quotation.id == quotation_id).with_for_update()
    ).scalar_one_or_none()


def _apply_failure(session: Session, quotation_id: uuid.UUID, reason: str, now: datetime) -> None:
    """``FAILED`` with a safe reason. A quotation that is not being calculated is left alone."""
    quotation = _lock(session, quotation_id)
    if quotation is None:
        return
    if quotation.status == sm.PENDING:
        sm.transition(quotation, sm.CALCULATING)  # the diagram has no PENDING -> FAILED edge
    if quotation.status == sm.CALCULATING:
        sm.transition(quotation, sm.FAILED)
        quotation.failure_reason = reason
        quotation.completed_at = now


def fail_after_dead_job(ctx: WorkflowContext) -> job_queue.FinalHook:
    """Hook for the queue: the calculation job is final (DEAD or FAILED), so the quotation fails too."""

    def hook(session: Session, job: ClaimedJob) -> None:
        if job.quotation_id is not None:
            _apply_failure(session, job.quotation_id, REASON_CALCULATION_FAILED, ctx.clock())

    return hook


# ------------------------------------------------------------------------------- the transaction


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(QUANTITY_STEP, rounding=ROUND_HALF_UP)


def _calendar(ctx: WorkflowContext) -> WorkingCalendar:
    return WorkingCalendar(frozenset(WEEKDAY_CODES.index(code) for code in ctx.settings.WORKING_DAYS))


def referenced_names(catalog: Catalog) -> frozenset[str]:
    """Every ``p.<name>`` that an active formula or condition of the loaded products reads.

    A formula that does not parse is skipped here: planning reports it as its own data error.
    """
    names: set[str] = set()

    def add(source: str, *, is_condition: bool) -> None:
        try:
            parsed = parse_condition(source) if is_condition else parse_quantity(source)
        except FormulaError:
            return
        names.update(parsed.parameters)

    for product in catalog.products:
        for component in product.components:
            if component.is_active:
                add(component.quantity_formula, is_condition=False)
        for operation in product.operations:
            if not operation.is_active:
                continue
            if operation.condition_expr:
                add(operation.condition_expr, is_condition=True)
            for material in operation.materials:
                add(material.quantity_formula, is_condition=False)
    return frozenset(names)


def formula_parameters(
    definitions: Sequence[configuration_domain.ParameterDefinition],
    normalized: Mapping[str, configuration_domain.NormalizedValue],
    used_names: Collection[str] | None = None,
) -> dict[str, Decimal | bool]:
    """The values a formula can read: numbers and booleans by name, and one boolean per ENUM option.

    ``p.<parameter>_<option>`` is true for the chosen option and false for the others (an ENUM that was left
    out gives all false). The ENUM parameter itself is not a value.

    Name collisions are looked for among every parameter definition (as the structural validation does), not
    only the values received. A collision is a data error only when a formula reads the name: ``used_names``
    holds the names the formulas read, and ``None`` (unknown) makes every collision an error.
    """
    params: dict[str, Decimal | bool] = {
        name: value for name, value in normalized.items() if isinstance(value, Decimal | bool)
    }
    enum_options = {
        d.name: d.options or () for d in definitions if d.data_type == configuration_domain.DATA_ENUM
    }
    plain_names = [d.name for d in definitions if d.data_type != configuration_domain.DATA_ENUM]
    collisions = find_flag_collisions(enum_options, plain_names)
    if used_names is not None:
        collisions = {name: sources for name, sources in collisions.items() if name in used_names}
    if collisions:
        name, sources = next(iter(sorted(collisions.items())))
        raise CalculationDataError(
            REASON_PLANNING_DATA, f"ENUM_FLAG_COLLISION: 'p.{name}' is defined by {' and '.join(sources)}"
        )
    for parameter, options in enum_options.items():
        selected = normalized.get(parameter)
        params.update(enum_flags(parameter, options, selected if isinstance(selected, str) else None))
    return params


def _calculate_and_write(
    ctx: WorkflowContext,
    session: Session,
    quotation_id: uuid.UUID,
    run: int,
    manifest: Manifest | None,
    ondemand_model: OnDemandModel | None = None,
) -> dict[str, Any]:
    quotation = _lock(session, quotation_id)
    if quotation is None or quotation.status != sm.CALCULATING:
        return {"outcome": OUTCOME_SKIPPED}

    now = ctx.clock()
    calculation_date = now.date()

    loaded = configuration_service.definitions_for_existing(session, quotation.product_id)
    if loaded is None:
        raise CalculationDataError(REASON_PLANNING_DATA, "PRODUCT_NOT_FOUND: the product no longer exists")
    product, definitions = loaded
    normalized = configuration_domain.configuration_from_json(quotation.configuration, definitions)
    repository = ProductionRepository(session)
    catalog = repository.load_catalog(quotation.product_id)
    params = formula_parameters(definitions, normalized, referenced_names(catalog))
    stock = repository.load_materials_for(catalog)
    transport = materials_service.find_transport(
        session, quotation.destination_country_code, quotation.destination_region_code
    )
    fallback_rows = materials_service.current_pricing_parameters(session, FALLBACK_KEYS.values(), now)
    fallbacks = {
        op_type: fallback_rows[key].value for op_type, key in FALLBACK_KEYS.items() if key in fallback_rows
    }
    plan = plan_quotation(
        catalog,
        str(quotation.product_id),
        params,
        stock,
        _calendar(ctx),
        calculation_date,
        transport_duration_days=transport.duration_days,
        fallbacks=fallbacks,
    )
    fallback_snapshot = {FALLBACK_KEYS[t]: v for t, v in fallbacks.items()}
    assumptions = snapshots.assumptions_snapshot(
        settings=ctx.settings,
        plan=plan,
        validity_days=quotation.validity_days,
        currency=quotation.currency,
        calculation_date=calculation_date,
        calculated_at=now,
        transport=transport,
        fallbacks=fallback_snapshot,
        run=run,
    )
    schedule_snapshot = snapshots.schedule_snapshot(plan)

    # Replace rows of an earlier run (REQUIRES_REVIEW recalculation or a crashed attempt).
    session.execute(delete(QuotationMaterial).where(QuotationMaterial.quotation_id == quotation.id))

    if plan.estimate_status is EstimateStatus.UNAVAILABLE:
        quotation.production_schedule_snapshot = schedule_snapshot
        quotation.assumptions_snapshot = assumptions
        quotation.estimate_status = "UNAVAILABLE"
        quotation.failure_reason = REASON_ESTIMATE_UNAVAILABLE
        sm.transition(quotation, sm.REQUIRES_REVIEW)
        session.flush()
        return {"outcome": OUTCOME_REQUIRES_REVIEW}

    cad_parts = configuration_domain.map_to_cad_parts(
        configuration_service.template_info(product), definitions, normalized
    )
    catalog_pdf = _catalog_model(
        manifest,
        template_id=product.inventor_template_id,
        normalized=normalized,
        required_templates=ctx.settings.CATALOG_REQUIRED_TEMPLATES,
        ondemand_model=ondemand_model,
    )
    material_rows, price = _price(session, quotation, plan, transport, now)

    assert plan.schedule.total_days is not None and plan.delivery_date is not None
    assert plan.schedule.stage_breakdown is not None
    stages = plan.schedule.stage_breakdown
    session.add_all(material_rows)
    quotation.production_schedule_snapshot = schedule_snapshot
    quotation.pricing_snapshot = price.snapshot
    quotation.assumptions_snapshot = assumptions
    quotation.procurement_duration = stages.get(OperationType.PROCUREMENT, Decimal(0))
    quotation.fabrication_duration = stages.get(OperationType.FABRICATION, Decimal(0))
    quotation.assembly_duration = stages.get(OperationType.ASSEMBLY, Decimal(0))
    quotation.packaging_duration = stages.get(OperationType.PACKAGING, Decimal(0))
    quotation.transportation_duration = stages.get(OperationType.TRANSPORTATION, Decimal(0))
    quotation.estimated_total_duration = plan.schedule.total_days
    quotation.estimate_status = "AVAILABLE"
    quotation.estimated_delivery_date = plan.delivery_date
    quotation.total_price = price.total
    quotation.failure_reason = None
    sm.transition(quotation, sm.GENERATING_CAD)
    session.flush()  # one UPDATE: the snapshot guard sees OLD.status = CALCULATING

    cad_key = f"cad:{quotation.id}:{run}"
    cad_job_id = uuid.uuid4()
    if catalog_pdf is None:
        cad_worker_type = WORKER_CAD
        cad_payload = build_cad_payload(
            ctx.settings.CAD_CONTRACT_VERSION, cad_job_id, quotation.id, cad_key, cad_parts
        )
    else:
        # The PDF comes from the 3D catalog (a pre-generated manifest entry or an on-demand build): the job
        # is for the backend worker, never for the CAD worker. Both resolve through the same PDF reference.
        cad_worker_type = WORKER_BACKEND
        cad_payload = catalog_job_payload(
            ctx.settings.CAD_CONTRACT_VERSION,
            cad_job_id,
            quotation.id,
            cad_key,
            catalog_version=catalog_pdf.version,
            key=catalog_pdf.key,
            path=catalog_pdf.path,
            size_bytes=catalog_pdf.size_bytes,
            sha256=catalog_pdf.sha256,
        )
    enqueued = job_queue.enqueue(
        session,
        job_type=GENERATE_CAD_PDF,
        worker_type=cad_worker_type,
        idempotency_key=cad_key,
        payload=cad_payload,
        quotation_id=quotation.id,
        job_id=cad_job_id,
        now=now,
    )
    return {
        "outcome": OUTCOME_CALCULATED,
        "cad_job_id": str(enqueued.job_id),
        "total_price": format(price.total, "f"),
        "pricing_configured": price.pricing_configured,
    }


def catalog_job_payload(
    contract_version: str,
    job_id: uuid.UUID,
    quotation_id: uuid.UUID,
    idempotency_key: str,
    *,
    catalog_version: str,
    key: str,
    path: str,
    size_bytes: int,
    sha256: str,
) -> dict[str, Any]:
    """Payload of the catalog job. It is NOT a ``cad-job`` document: a CAD worker would refuse it."""
    return {
        "contract_version": contract_version,
        "job_id": str(job_id),
        "quotation_id": str(quotation_id),
        "idempotency_key": idempotency_key,
        "source": SOURCE_CATALOG,
        "catalog": {
            "version": catalog_version,
            "key": key,
            "pdf": {"path": path, "size_bytes": size_bytes, "sha256": sha256},
        },
    }


@dataclass(frozen=True)
class _CatalogPdfRef:
    """The PDF reference the catalog job carries: the version/key plus the object (path, size, SHA-256)."""

    version: str
    key: str
    path: str
    size_bytes: int
    sha256: str

    @classmethod
    def from_entry(cls, version: str, entry: ModelEntry) -> _CatalogPdfRef:
        return cls(
            version=version,
            key=entry.key,
            path=entry.pdf.path,
            size_bytes=entry.pdf.size_bytes,
            sha256=entry.pdf.sha256,
        )

    @classmethod
    def from_ondemand(cls, model: OnDemandModel) -> _CatalogPdfRef:
        return cls(
            version=ONDEMAND_CATALOG_VERSION,
            key=model.key,
            path=model.pdf_path,
            size_bytes=model.pdf_size_bytes,
            sha256=model.pdf_sha256,
        )


def _catalog_model(
    manifest: Manifest | None,
    *,
    template_id: str | None,
    normalized: configuration_domain.NormalizedConfiguration,
    required_templates: Collection[str] = (),
    ondemand_model: OnDemandModel | None = None,
) -> _CatalogPdfRef | None:
    """Catalog PDF reference for the configuration, or ``None`` for the CAD worker flow.

    A template in ``required_templates`` never reaches the CAD worker: without a published catalog the
    quotation fails with ``CATALOG_NOT_PUBLISHED``, and when the manifest lacks the template or the
    combination it fails with ``MODEL_NOT_FOUND``. Any other template gets ``None`` when the catalog is off or
    its manifest holds no model of it (products without models keep the CAD worker), and ``MODEL_NOT_FOUND``
    when it has models but not this combination.

    When the exact combination is missing but it was built on demand before the transaction
    (``ondemand_model`` is set, only for the on-demand templates), that PDF is used instead of raising
    ``MODEL_NOT_FOUND``. The manifest and the on-demand result were both resolved before the transaction and
    are passed in, so this does no I/O.
    """
    if not template_id:
        return None
    required = template_id in required_templates
    if required and (manifest is None or not manifest.published):
        raise CalculationDataError(REASON_CATALOG_NOT_PUBLISHED, "the 3D catalog has not been published")
    if manifest is None:
        return None
    entry = manifest.find(template_id, configuration_domain.catalog_parameters(normalized))
    if entry is not None:
        return _CatalogPdfRef.from_entry(manifest.version, entry)
    # Built on demand before the transaction (only for the on-demand templates, when no exact match exists):
    # use that PDF instead of the CAD worker flow or MODEL_NOT_FOUND.
    if ondemand_model is not None:
        return _CatalogPdfRef.from_ondemand(ondemand_model)
    if not required and not manifest.has_template(template_id):
        return None
    raise CalculationDataError(REASON_MODEL_NOT_FOUND, "the catalog has no model for this combination")


def build_cad_payload(
    contract_version: str,
    job_id: uuid.UUID,
    quotation_id: uuid.UUID,
    idempotency_key: str,
    cad_parts: Mapping[str, Any],
) -> dict[str, Any]:
    """The ``cad-job.schema.json`` payload: logical identifiers only, no paths."""
    return {
        "contract_version": contract_version,
        "job_id": str(job_id),
        "quotation_id": str(quotation_id),
        "idempotency_key": idempotency_key,
        "product": cad_parts["product"],
        "parameters": cad_parts["parameters"],
        "output": {"format": CAD_OUTPUT_FORMAT},
    }


def _price(
    session: Session,
    quotation: Quotation,
    plan: PlanningResult,
    transport: materials_service.TransportInfo,
    now: datetime,
) -> tuple[list[QuotationMaterial], PricingResult]:
    required = [r for r in plan.requirements if r.required > 0]
    ids = [uuid.UUID(r.material_id) for r in required]
    details = materials_service.material_details(session, ids)
    prices = materials_service.current_material_prices(session, ids, now)

    inputs: list[MaterialPriceInput] = []
    rows: list[QuotationMaterial] = []
    for requirement in required:
        material_id = uuid.UUID(requirement.material_id)
        found = prices.get(material_id)
        if found is not None and found.currency != quotation.currency:
            raise PricingError(
                "CURRENCY_MISMATCH", f"price of {requirement.material_code} has another currency"
            )
        quantity = _quantize(requirement.required)
        inputs.append(
            MaterialPriceInput(
                material_id=requirement.material_id,
                material_code=requirement.material_code,
                required_quantity=quantity,
                unit_price=None if found is None else found.unit_price,
                price_effective_from=None if found is None else found.effective_from,
            )
        )
        if found is None:
            continue  # compute_price raises MATERIAL_PRICE_MISSING below
        detail = details[material_id]
        available = _quantize(requirement.available)
        planned = min(quantity, available)  # quantized values keep planned + missing = required exact
        rows.append(
            QuotationMaterial(
                quotation_id=quotation.id,
                material_id=material_id,
                material_code=detail.code,
                material_name=detail.name,
                unit=detail.unit,
                required_quantity=quantity,
                stock_available_quantity=available,
                planned_stock_quantity=planned,
                missing_quantity=quantity - planned,
                procurement_lead_time_days=requirement.procurement_lead_time_days,
                unit_price=found.unit_price,
                subtotal=_quantize(quantity * found.unit_price),
            )
        )

    if transport.price is not None and transport.currency != quotation.currency:
        raise PricingError("CURRENCY_MISMATCH", "the transport rate has another currency")

    operations = [
        PricedOperation(node.node_type.value, node.name, node.duration_days)
        for node in plan.schedule.nodes
        if node.node_type in (OperationType.FABRICATION, OperationType.ASSEMBLY, OperationType.PACKAGING)
    ]
    parameter_rows = materials_service.current_pricing_parameters(session, pricing.PRICING_KEYS, now)
    result = pricing.compute_price(
        PricingInput(
            currency=quotation.currency,
            materials=inputs,
            operations=operations,
            transport_price=transport.price,
            parameters={
                key: ParameterValue(info.value, info.effective_from) for key, info in parameter_rows.items()
            },
        )
    )
    return rows, result
