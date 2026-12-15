"""Quotation worker: claims ``BACKEND`` jobs and runs their handlers.

Run it with ``python -m app.workers.quotation_worker`` (one or more processes; ``FOR UPDATE SKIP
LOCKED`` keeps them from claiming the same job).

Job types: ``CALCULATE_QUOTATION``, ``EXPIRE_QUOTATIONS`` (periodic) and ``CLEANUP_TEMP_PDF`` (deletes a
temporary PDF, or sweeps orphans for ``{"sweep": true}``, see ``app/modules/cad/cleanup.py``) and
``GENERATE_CAD_PDF`` jobs of the BACKEND worker (PDF from the 3D catalog,
``app/modules/cad/catalog_flow.py``). More handlers are added with ``QuotationWorker.register``.

Each loop iteration: enqueue the periodic expiry job when its 5-minute bucket is new (the key
``expire:{bucket}`` makes a double enqueue harmless) and the hourly orphan sweep (key
``cleanup-sweep:{epoch // 3600}``), recover stuck jobs now and then (``BACKEND`` jobs after
``JOB_LOCK_TIMEOUT_SECONDS``, ``CAD`` jobs after ``CAD_JOB_LOCK_TIMEOUT_SECONDS``), then claim
and run one job. When no job is due it waits for ``WORKER_POLL_INTERVAL_SECONDS``. SIGTERM and
SIGINT stop the loop after the current job (graceful shutdown).

A handler runs outside any claim transaction and records its outcome in a new one. Handlers receive
an explicit ``ClaimedJob`` and must be idempotent. A ``NonRetryableJobError`` ends the job at once
(``FAILED``). Any other exception is retried with backoff until ``max_attempts``, then ``DEAD``.
Logs carry job and quotation ids, the exception class and the stack frames, never the exception
text (database errors can contain personal data).
"""

from __future__ import annotations

import logging
import os
import random
import signal
import socket
import threading
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import FrameType
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.core.clock import Clock, utc_now
from app.core.config import Settings, load_settings_or_exit
from app.core.database import get_session_factory
from app.core.logging import configure_logging
from app.infrastructure.catalog import build_catalog_service, build_ondemand_client
from app.infrastructure.catalog.ondemand import OnDemandClient
from app.infrastructure.catalog.service import CatalogService
from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.policy import (
    CALCULATE_QUOTATION,
    CLEANUP_TEMP_PDF,
    EXPIRE_QUOTATIONS,
    GENERATE_CAD_PDF,
    WORKER_BACKEND,
    WORKER_CAD,
    JitterSource,
)
from app.infrastructure.job_queue.queue import ClaimedJob, FinalHook, NonRetryableJobError
from app.infrastructure.pdf_store import build_pdf_store
from app.infrastructure.pdf_store.base import TempPdfStore
from app.infrastructure.persistence import registry  # noqa: F401  (registers every table for foreign keys)
from app.modules.cad import catalog_flow
from app.modules.cad import cleanup as cad_cleanup
from app.modules.cad import service as cad_service
from app.modules.orders import tokens as order_tokens
from app.modules.quotations import calculation, expiry
from app.modules.quotations.context import WorkflowContext

logger = logging.getLogger("app.workers.quotation")

Handler = Callable[[ClaimedJob], dict[str, Any] | None]

EXPIRY_BUCKET_SECONDS = 300
SWEEP_BUCKET_SECONDS = 3600
RECOVERY_INTERVAL = timedelta(seconds=30)


@dataclass(frozen=True)
class HandlerSpec:
    handler: Handler
    on_final: FinalHook | None = None  # runs when the job ends FAILED or DEAD (updates the parent row)


class QuotationWorker:
    def __init__(
        self,
        factory: sessionmaker[Session],
        settings: Settings,
        *,
        worker_id: str | None = None,
        clock: Clock = utc_now,
        jitter: JitterSource = random.random,
        catalog: CatalogService | None = None,
        pdf_store: TempPdfStore | None = None,
        ondemand: OnDemandClient | None = None,
    ) -> None:
        self.factory = factory
        self.settings = settings
        self.clock = clock
        self.jitter = jitter
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self._specs: dict[str, HandlerSpec] = {}
        self._last_bucket: int | None = None
        self._last_sweep_bucket: int | None = None
        self._last_recovery: datetime | None = None
        # Built from the settings unless a test passes one. None when CATALOG_ENABLED is false.
        catalog = catalog or build_catalog_service(settings, clock)
        # Built from the settings (TEMP_PDF_STORE) unless a test passes one.
        pdf_store = pdf_store or build_pdf_store(settings)
        # Built from the settings unless a test passes one. None when CAD_ONDEMAND_ENABLED is false.
        ondemand = ondemand or build_ondemand_client(settings)
        context = WorkflowContext(factory, settings, clock, catalog, pdf_store, ondemand)
        self.register(
            CALCULATE_QUOTATION,
            lambda job: calculation.calculate_quotation(context, job),
            on_final=calculation.fail_after_dead_job(context),
        )
        self.register(
            EXPIRE_QUOTATIONS,
            lambda job: expiry.expire_quotations(
                context, job, on_expired=order_tokens.revoke_tokens_of_expired
            ),
        )
        self.register(CLEANUP_TEMP_PDF, lambda job: cad_cleanup.cleanup_temp_pdf(context, job))
        self._cad_dead_hook = cad_service.fail_after_dead_job(context)
        # Always registered (the BACKEND worker only claims jobs of its own worker type): a catalog job still
        # queued after CATALOG_ENABLED went off fails with the non-retryable CATALOG_DISABLED and reaches the
        # final hook, so no quotation stays in GENERATING_CAD. Jobs of the old flow belong to the CAD worker.
        self.register(
            GENERATE_CAD_PDF,
            lambda job: catalog_flow.resolve_catalog_pdf(context, catalog, job),
            on_final=self._cad_dead_hook,
        )

    # ------------------------------------------------------------------ registration

    def register(self, job_type: str, handler: Handler, on_final: FinalHook | None = None) -> None:
        """Add or replace the handler of a job type (the registration point for later tasks)."""
        self._specs[job_type] = HandlerSpec(handler, on_final)

    @property
    def job_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._specs))

    # ------------------------------------------------------------------ one step

    def run_once(self) -> bool:
        """Claim and run at most one job. ``True`` when a job was claimed."""
        job = job_queue.claim_next(
            self.factory,
            worker_type=WORKER_BACKEND,
            job_types=self.job_types,
            worker_id=self.worker_id,
            now=self.clock(),
        )
        if job is None:
            return False
        self._execute(job)
        return True

    def _execute(self, job: ClaimedJob) -> None:
        spec = self._specs[job.job_type]
        extra = {
            "job_id": str(job.id),
            "quotation_id": None if job.quotation_id is None else str(job.quotation_id),
        }
        logger.info("job started", extra=extra)
        try:
            result = spec.handler(job)
        except NonRetryableJobError as exc:
            logger.warning("job failed, not retryable", extra=extra)
            job_queue.mark_failed(
                self.factory, job, str(exc), retryable=False, now=self.clock(), on_final=spec.on_final
            )
        except Exception as exc:
            frames = "".join(traceback.format_tb(exc.__traceback__))
            logger.error(f"job error {type(exc).__name__}\n{frames}", extra=extra)
            state = job_queue.mark_failed(
                self.factory,
                job,
                type(exc).__name__,
                retryable=True,
                now=self.clock(),
                jitter=self.jitter,
                on_final=spec.on_final,
            )
            logger.info(f"job outcome {state.value}", extra=extra)
        else:
            if job_queue.mark_succeeded(self.factory, job, result, now=self.clock()):
                logger.info("job succeeded", extra=extra)

    # ------------------------------------------------------------------ periodic work

    def schedule_periodic(self) -> bool:
        """Enqueue the expiry job of the current 5-minute bucket. ``True`` when it was newly queued."""
        now = self.clock()
        self._schedule_sweep(now)
        bucket = int(now.timestamp()) // EXPIRY_BUCKET_SECONDS
        if bucket == self._last_bucket:
            return False
        with self.factory() as session, session.begin():
            result = job_queue.enqueue(
                session,
                job_type=EXPIRE_QUOTATIONS,
                worker_type=WORKER_BACKEND,
                idempotency_key=f"expire:{bucket}",
                payload={"bucket": bucket},
                now=now,
            )
        self._last_bucket = bucket
        return result.created

    def _schedule_sweep(self, now: datetime) -> None:
        """Enqueue the hourly orphan sweep of the temporary PDF directory (one per hour in total)."""
        bucket = int(now.timestamp()) // SWEEP_BUCKET_SECONDS
        if bucket == self._last_sweep_bucket:
            return
        with self.factory() as session, session.begin():
            job_queue.enqueue(
                session,
                job_type=CLEANUP_TEMP_PDF,
                worker_type=WORKER_BACKEND,
                idempotency_key=f"cleanup-sweep:{bucket}",
                payload={"sweep": True},
                now=now,
            )
        self._last_sweep_bucket = bucket

    def recover(self) -> job_queue.RecoveryResult:
        now = self.clock()
        self._last_recovery = now

        def on_dead(session: Session, job: ClaimedJob) -> None:
            spec = self._specs.get(job.job_type)
            if spec is not None and spec.on_final is not None:
                spec.on_final(session, job)

        backend = job_queue.recover_stuck(
            self.factory,
            lock_timeout=timedelta(seconds=self.settings.JOB_LOCK_TIMEOUT_SECONDS),
            worker_type=WORKER_BACKEND,
            now=now,
            on_dead=on_dead,
            job_types=self.job_types,  # the email job types belong to the email worker
        )
        # CAD jobs are held by external workers that heartbeat, so they have their own (longer) timeout.
        cad = job_queue.recover_stuck(
            self.factory,
            lock_timeout=timedelta(seconds=self.settings.CAD_JOB_LOCK_TIMEOUT_SECONDS),
            worker_type=WORKER_CAD,
            now=now,
            on_dead=self._cad_dead_hook,
        )
        return job_queue.RecoveryResult(backend.requeued + cad.requeued, backend.dead + cad.dead)

    def _recovery_due(self) -> bool:
        return self._last_recovery is None or self.clock() - self._last_recovery >= RECOVERY_INTERVAL

    # ------------------------------------------------------------------ main loop

    def run_forever(self, stop: threading.Event) -> None:
        logger.info(f"quotation worker {self.worker_id} started, job types {self.job_types}")
        while not stop.is_set():
            try:
                self.schedule_periodic()
                if self._recovery_due():
                    outcome = self.recover()
                    if outcome.requeued or outcome.dead:
                        logger.warning(
                            f"stuck jobs recovered: {len(outcome.requeued)} requeued, "
                            f"{len(outcome.dead)} dead"
                        )
                if self.run_once():
                    continue  # more work may be due, do not wait
            except Exception as exc:  # the loop must survive a database outage
                logger.error(f"worker loop error {type(exc).__name__}")
            stop.wait(self.settings.WORKER_POLL_INTERVAL_SECONDS)
        logger.info(f"quotation worker {self.worker_id} stopped")


def main() -> int:
    settings = load_settings_or_exit()
    configure_logging()
    worker = QuotationWorker(get_session_factory(), settings)
    stop = threading.Event()

    def request_stop(signum: int, _frame: FrameType | None) -> None:
        logger.info(f"signal {signum} received, stopping after the current job")
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    worker.run_forever(stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
