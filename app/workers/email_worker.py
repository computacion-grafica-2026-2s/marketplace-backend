"""Email worker: claims ``SEND_QUOTATION_EMAIL`` and ``SEND_ORDER_CONFIRMATION_EMAIL`` jobs and sends them.

Run it with ``python -m app.workers.email_worker`` (one or more processes; ``FOR UPDATE SKIP LOCKED`` keeps
them from claiming the same job).

It claims only ``BACKEND`` jobs of those two types. The quotation worker never claims them and this
worker never
claims quotation-worker types (``CALCULATE_QUOTATION``, ``EXPIRE_QUOTATIONS``, ``CLEANUP_TEMP_PDF``). Each
worker also recovers only the stuck jobs of its own types (``JOB_LOCK_TIMEOUT_SECONDS``), so the final hook of
a job that runs out of attempts is always the right one.

The loop is the one of the quotation worker without periodic jobs: recover stuck jobs now and then, claim and
run one job, wait ``WORKER_POLL_INTERVAL_SECONDS`` only when no job was due. SIGTERM and SIGINT
stop it after the
current job (exit code 0).

Outcomes: a handler result marks the job ``SUCCEEDED``. ``EmailRetryableError`` and any other exception are
retried with the backoff of the job-queue policy (6 attempts, 1 minute base, 1 hour cap) and end ``DEAD``;
``NonRetryableJobError`` ends the job ``FAILED`` at once. When a job ends ``FAILED`` or ``DEAD``
the final hook
of its type runs in the same transaction (the quotation becomes ``FAILED``/``EMAIL_DELIVERY_FAILED``).

Logs carry job and quotation ids, the exception class and stack frames. They never carry exception text, the
recipient, links, tokens or credentials.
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
from app.infrastructure.email.base import EmailSender
from app.infrastructure.email.brevo import DEFAULT_BASE_URL as BREVO_DEFAULT_BASE_URL
from app.infrastructure.email.brevo import BrevoEmailSender
from app.infrastructure.email.resend import DEFAULT_BASE_URL as RESEND_DEFAULT_BASE_URL
from app.infrastructure.email.resend import ResendEmailSender
from app.infrastructure.email.smtp import SmtpEmailSender
from app.infrastructure.job_queue import queue as job_queue
from app.infrastructure.job_queue.policy import (
    SEND_ORDER_CONFIRMATION_EMAIL,
    SEND_QUOTATION_EMAIL,
    WORKER_BACKEND,
    JitterSource,
)
from app.infrastructure.job_queue.queue import ClaimedJob, FinalHook, NonRetryableJobError
from app.infrastructure.persistence import registry  # noqa: F401  (registers every table for foreign keys)
from app.modules.cad.storage import PdfDirectory
from app.modules.notifications import order_email, quotation_email
from app.modules.notifications.errors import EmailRetryableError
from app.modules.notifications.ports import EmailDependencies, PdfStore
from app.modules.orders import service as orders_service
from app.modules.orders import tokens

logger = logging.getLogger("app.workers.email")

Handler = Callable[[ClaimedJob], dict[str, Any] | None]
RECOVERY_INTERVAL = timedelta(seconds=30)


@dataclass(frozen=True)
class HandlerSpec:
    handler: Handler
    on_final: FinalHook | None = None


def _api_base_url(settings: Settings, default: str) -> str:
    return default if settings.EMAIL_API_BASE_URL is None else str(settings.EMAIL_API_BASE_URL)


def build_sender(settings: Settings) -> EmailSender:
    """The sender chosen by ``EMAIL_PROVIDER`` (Settings already checked that its values are set)."""
    if settings.EMAIL_PROVIDER == "brevo":
        assert settings.EMAIL_API_KEY is not None
        return BrevoEmailSender(
            api_key=settings.EMAIL_API_KEY.get_secret_value(),
            from_address=settings.EMAIL_FROM,
            base_url=_api_base_url(settings, BREVO_DEFAULT_BASE_URL),
            timeout_seconds=settings.EMAIL_TIMEOUT_SECONDS,
        )
    if settings.EMAIL_PROVIDER == "resend":
        assert settings.EMAIL_API_KEY is not None
        return ResendEmailSender(
            api_key=settings.EMAIL_API_KEY.get_secret_value(),
            from_address=settings.EMAIL_FROM,
            base_url=_api_base_url(settings, RESEND_DEFAULT_BASE_URL),
            timeout_seconds=settings.EMAIL_TIMEOUT_SECONDS,
        )
    assert settings.EMAIL_HOST is not None and settings.EMAIL_PORT is not None
    return SmtpEmailSender(
        host=settings.EMAIL_HOST,
        port=settings.EMAIL_PORT,
        from_address=settings.EMAIL_FROM,
        username=settings.EMAIL_USERNAME,
        password=None if settings.EMAIL_PASSWORD is None else settings.EMAIL_PASSWORD.get_secret_value(),
        use_starttls=settings.EMAIL_USE_STARTTLS,
        timeout_seconds=settings.EMAIL_TIMEOUT_SECONDS,
    )


class EmailWorker:
    def __init__(
        self,
        factory: sessionmaker[Session],
        settings: Settings,
        sender: EmailSender,
        *,
        pdfs: PdfStore | None = None,
        worker_id: str | None = None,
        clock: Clock = utc_now,
        jitter: JitterSource = random.random,
    ) -> None:
        self.factory = factory
        self.settings = settings
        self.clock = clock
        self.jitter = jitter
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self._last_recovery: datetime | None = None
        self.deps = EmailDependencies(
            factory=factory,
            settings=settings,
            clock=clock,
            sender=sender,
            pdfs=pdfs if pdfs is not None else PdfDirectory(settings.CAD_TEMP_DIRECTORY),
            issue_token=tokens.revoke_and_issue,
            revoke_tokens=tokens.revoke_live_tokens,
            lookup_order=orders_service.get_order_summary,
        )
        deps = self.deps
        self._specs: dict[str, HandlerSpec] = {
            SEND_QUOTATION_EMAIL: HandlerSpec(
                lambda job: quotation_email.send_quotation_email(deps, job),
                quotation_email.fail_quotation_hook(deps),
            ),
            SEND_ORDER_CONFIRMATION_EMAIL: HandlerSpec(
                lambda job: order_email.send_order_confirmation_email(deps, job),
                order_email.alert_hook(),
            ),
        }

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
        except EmailRetryableError as exc:
            state = job_queue.mark_failed(
                self.factory,
                job,
                f"retryable: {exc.reason}",
                retryable=True,
                now=self.clock(),
                jitter=self.jitter,
                on_final=spec.on_final,
            )
            logger.info(f"job outcome {state.value}", extra=extra)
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

    # ------------------------------------------------------------------ recovery
    def recover(self) -> job_queue.RecoveryResult:
        now = self.clock()
        self._last_recovery = now

        def on_dead(session: Session, job: ClaimedJob) -> None:
            spec = self._specs.get(job.job_type)
            if spec is not None and spec.on_final is not None:
                spec.on_final(session, job)

        return job_queue.recover_stuck(
            self.factory,
            lock_timeout=timedelta(seconds=self.settings.JOB_LOCK_TIMEOUT_SECONDS),
            worker_type=WORKER_BACKEND,
            job_types=self.job_types,
            now=now,
            on_dead=on_dead,
        )

    def _recovery_due(self) -> bool:
        return self._last_recovery is None or self.clock() - self._last_recovery >= RECOVERY_INTERVAL

    # ------------------------------------------------------------------ main loop
    def run_forever(self, stop: threading.Event) -> None:
        logger.info(f"email worker {self.worker_id} started, job types {self.job_types}")
        while not stop.is_set():
            try:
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
        logger.info(f"email worker {self.worker_id} stopped")


def main() -> int:
    settings = load_settings_or_exit()
    configure_logging()
    worker = EmailWorker(get_session_factory(), settings, build_sender(settings))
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
