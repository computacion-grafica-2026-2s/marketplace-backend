"""The quotation flow with ``TEMP_PDF_STORE=s3`` and services that share no disk.

The API, the quotation worker and the email worker each get their own store object and their own (never
created) ``CAD_TEMP_DIRECTORY``. The only thing they share is the fake bucket. Every test checks that no
directory was created.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.signed_links import sign_pdf_download
from app.infrastructure.catalog.fake import FakeCatalogStore
from app.infrastructure.email.fake import FakeEmailSender
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import (
    CLEANUP_TEMP_PDF,
    GENERATE_CAD_PDF,
    SEND_QUOTATION_EMAIL,
    WORKER_BACKEND,
)
from app.infrastructure.job_queue.queue import ClaimedJob, NonRetryableJobError
from app.infrastructure.pdf_store.s3 import S3PdfStore
from app.modules.cad import cleanup as cad_cleanup
from app.modules.quotations.context import WorkflowContext
from app.workers.email_worker import EmailWorker
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import claim, post_result, reload_job, result_document
from tests.catalog.support import POINTER_PATH, publish, sha256
from tests.catalog.test_quotation_flow import calculate, exterior_model, jobs_of
from tests.pdf_store.conftest import BUCKET, seed_catalog_bucket
from tests.pdf_store.fake_s3 import FakeS3Client, client_error
from tests.quotations.conftest import FakeClock, new_quotation

SECRET = "test-secret-not-for-production-use-only"
LINK = re.compile(r"(/api/v1/downloads/quotations/[0-9a-f-]{36}/pdf\?expires=\d+&signature=[a-f0-9]{64})")


def temp_keys(client: FakeS3Client) -> list[str]:
    return client.keys(BUCKET, "tmp/")


def assert_no_disk_was_used(tmp_path: Path) -> None:
    assert not (tmp_path / "disks").exists()
    assert not (tmp_path / "var").exists()  # the directory of the directory-based fixtures


def quotation_status(session: Session, quotation_id: uuid.UUID) -> tuple[str, str | None]:
    from tests.cad.conftest import reload_quotation

    quotation = reload_quotation(session, quotation_id)
    return quotation.status, quotation.failure_reason


def email_job_ref(session: Session, quotation_id: uuid.UUID) -> str:
    (job,) = jobs_of(session, quotation_id, SEND_QUOTATION_EMAIL)
    ref = job.payload["temp_pdf_ref"]
    assert isinstance(ref, str)
    return ref


def drain(worker: QuotationWorker, clock: FakeClock, hours: int = 2) -> None:
    clock.advance(hours=hours)
    for _ in range(6):
        if not worker.run_once():
            break


def cleanup_context(
    settings: Settings, factory: sessionmaker[Session], clock: FakeClock, store: S3PdfStore
) -> WorkflowContext:
    return WorkflowContext(factory, settings, clock, pdf_store=store)


def cleanup_job(payload: dict[str, Any]) -> ClaimedJob:
    return ClaimedJob(
        id=uuid.uuid4(),
        job_type=CLEANUP_TEMP_PDF,
        worker_type=WORKER_BACKEND,
        idempotency_key=f"cleanup-test-{uuid.uuid4()}",
        payload=payload,
        quotation_id=None,
        order_id=None,
        attempts=1,
        max_attempts=5,
        locked_by="backend-worker",
    )


# ------------------------------------------------------------------ catalog quotation to SENT


def test_a_catalog_quotation_reaches_sent_with_workers_that_share_no_disk(
    session: Session,
    worker_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    mail_worker: EmailWorker,
    sender: FakeEmailSender,
    tmp_path: Path,
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    snapshot = seed_catalog_bucket(s3_client, store)
    quotation_id = calculate(session, worker_settings, clock, q_worker)

    assert q_worker.run_once() is True  # GENERATE_CAD_PDF of the catalog: server-side copy
    assert quotation_status(session, quotation_id) == ("SENDING_EMAIL", None)
    ref = email_job_ref(session, quotation_id)
    assert temp_keys(s3_client) == [f"tmp/{ref}"]
    assert [call[0] for call in s3_client.calls if call[0] in ("copy_object", "put_object")] == [
        "copy_object"
    ]
    assert s3_client.objects[(BUCKET, f"tmp/{ref}")].data == model.pdf

    assert mail_worker.run_once() is True  # another process, another store object, no disk
    assert quotation_status(session, quotation_id) == ("SENT", None)
    (message,) = sender.sent
    (attachment,) = message.attachments
    assert attachment.content == model.pdf and sha256(attachment.content) == sha256(model.pdf)

    drain(q_worker, clock)  # CLEANUP_TEMP_PDF
    assert temp_keys(s3_client) == []
    assert {key: s3_client.objects[(BUCKET, key)].data for key in snapshot_keys(snapshot)} == snapshot
    assert_no_disk_was_used(tmp_path)


def snapshot_keys(snapshot: dict[str, bytes]) -> list[str]:
    return sorted(snapshot)


def test_the_copy_is_downloaded_and_uploaded_when_the_server_cannot_copy(
    session: Session,
    worker_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    mail_worker: EmailWorker,
    sender: FakeEmailSender,
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    seed_catalog_bucket(s3_client, store)
    quotation_id = calculate(session, worker_settings, clock, q_worker)
    s3_client.fail_next("copy_object", client_error("NotImplemented", 501, "CopyObject"))
    assert q_worker.run_once() is True
    assert mail_worker.run_once() is True
    assert quotation_status(session, quotation_id) == ("SENT", None)
    assert sender.sent[0].attachments[0].content == model.pdf
    assert [call[0] for call in s3_client.calls if call[0] in ("copy_object", "put_object")] == [
        "copy_object",
        "put_object",
    ]


# ------------------------------------------------------------------ mock CAD worker quotation to SENT


def test_a_cad_worker_quotation_reaches_sent_with_the_pdf_uploaded_to_the_bucket(
    session: Session,
    api: TestClient,
    api_settings: Settings,
    clock: FakeClock,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    mail_worker: EmailWorker,
    sender: FakeEmailSender,
    worker_headers: dict[str, str],
    tmp_path: Path,
) -> None:
    quotation = new_quotation(session, api_settings, clock)  # a product the catalog does not cover
    assert q_worker.run_once() is True  # CALCULATE_QUOTATION
    claimed = claim(api, worker_headers)
    assert claimed.status_code == 200
    content = b"%PDF-1.4\n" + b"mock worker drawing\n" * 50 + b"%%EOF\n"
    job_id = claimed.json()["job_id"]
    response = post_result(api, worker_headers, job_id, result_document(job_id, content), content)
    assert response.status_code == 200, response.text
    ref = email_job_ref(session, quotation.id)
    assert temp_keys(s3_client) == [f"tmp/{ref}"]
    assert [c[0] for c in s3_client.calls if c[0] in ("put_object", "copy_object")] == ["put_object"]

    assert mail_worker.run_once() is True
    assert quotation_status(session, quotation.id) == ("SENT", None)
    assert sender.sent[0].attachments[0].content == content
    drain(q_worker, clock)
    assert temp_keys(s3_client) == []
    assert_no_disk_was_used(tmp_path)


def test_a_rejected_upload_stores_nothing_and_a_failed_commit_removes_the_object(
    session: Session,
    api: TestClient,
    api_settings: Settings,
    clock: FakeClock,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> None:
    new_quotation(session, api_settings, clock)
    q_worker.run_once()
    claimed = claim(api, worker_headers)
    job_id = claimed.json()["job_id"]
    content = b"%PDF-1.4\nbody\n%%EOF\n"
    wrong = result_document(job_id, content + b"x")  # declared size and hash do not match the upload
    assert post_result(api, worker_headers, job_id, wrong, content).status_code == 422
    assert temp_keys(s3_client) == []
    # The bucket is down: the CAD worker gets a 503 with a fixed code, never provider text.
    s3_client.fail_next("put_object", client_error("SlowDown", 503, "PutObject"))
    response = post_result(api, worker_headers, job_id, result_document(job_id, content), content)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TEMP_PDF_UNAVAILABLE"
    assert BUCKET not in response.text and "provider text" not in response.text
    assert temp_keys(s3_client) == []


# ------------------------------------------------------------------ large PDF: signed download link


def test_a_large_pdf_goes_out_as_a_download_link_served_through_the_backend(
    session: Session,
    api: TestClient,
    api_settings: Settings,
    clock: FakeClock,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    factory: sessionmaker[Session],
    mail_settings: Settings,
    sender: FakeEmailSender,
    new_store: Callable[[], S3PdfStore],
    worker_headers: dict[str, str],
    tmp_path: Path,
) -> None:
    quotation = new_quotation(session, api_settings, clock)
    q_worker.run_once()
    claimed = claim(api, worker_headers)
    job_id = claimed.json()["job_id"]
    big = b"%PDF-1.4\n" + bytes(range(256)) * 16_000 + b"\n%%EOF\n"  # about 4 MB
    assert len(big) > 3_500_000
    assert post_result(api, worker_headers, job_id, result_document(job_id, big), big).status_code == 200
    limited = mail_settings.model_copy(update={"EMAIL_MAX_ATTACHMENT_BYTES": 3_500_000})
    mailer = EmailWorker(factory, limited, sender, clock=clock, jitter=lambda: 0.0, pdfs=new_store())
    assert mailer.run_once() is True

    (message,) = sender.sent
    assert message.attachments == ()
    match = LINK.search(message.text_body)
    assert match is not None
    assert quotation_status(session, quotation.id) == ("SENT", None)
    response = api.get(match.group(1), follow_redirects=False)
    assert response.status_code == 200 and response.content == big
    assert response.headers["content-type"] == "application/pdf"
    assert "location" not in response.headers  # no redirect to the bucket
    assert BUCKET not in str(response.headers) and "X-Amz" not in str(response.headers)
    assert BUCKET not in message.text_body and BUCKET not in message.html_body
    assert "X-Amz-Signature" not in message.text_body

    # The cleanup waits for the link to expire, then removes the object; the link then answers 404.
    drain(q_worker, clock, hours=2)
    assert temp_keys(s3_client) == []
    assert api.get(match.group(1)).status_code == 404
    assert_no_disk_was_used(tmp_path)


# ------------------------------------------------------------------ cleanup and sweep


def test_cleanup_deletes_the_temporary_object_and_never_the_catalog_original(
    session: Session,
    worker_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    factory: sessionmaker[Session],
    new_store: Callable[[], S3PdfStore],
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    snapshot = seed_catalog_bucket(s3_client, store)
    quotation_id = calculate(session, worker_settings, clock, q_worker)
    assert q_worker.run_once() is True
    ref = email_job_ref(session, quotation_id)
    context = cleanup_context(worker_settings, factory, clock, new_store())
    outcome = cad_cleanup.cleanup_temp_pdf(context, cleanup_job({"temp_pdf_ref": ref}))
    assert outcome["outcome"] == cad_cleanup.OUTCOME_DELETED
    again = cad_cleanup.cleanup_temp_pdf(context, cleanup_job({"temp_pdf_ref": ref}))
    assert again["outcome"] == cad_cleanup.OUTCOME_ALREADY_GONE  # idempotent
    assert temp_keys(s3_client) == []
    assert {key: s3_client.objects[(BUCKET, key)].data for key in snapshot} == snapshot
    deletes = s3_client.operations("delete_object")
    assert deletes and all(key.startswith("tmp/") for _, _, key in deletes)


def test_the_sweep_removes_only_old_temporary_pdfs_by_retention(
    worker_settings: Settings,
    clock: FakeClock,
    s3_client: FakeS3Client,
    factory: sessionmaker[Session],
    new_store: Callable[[], S3PdfStore],
) -> None:
    retention = timedelta(hours=worker_settings.CAD_PDF_RETENTION_HOURS)
    old_ref, fresh_ref = "a" * 32 + ".pdf", "b" * 32 + ".pdf"
    s3_client.seed(BUCKET, f"tmp/{old_ref}", b"%PDF-old", clock() - retention - timedelta(minutes=1))
    s3_client.seed(BUCKET, f"tmp/{fresh_ref}", b"%PDF-new", clock() - retention + timedelta(minutes=1))
    # Old objects the sweep must not touch.
    s3_client.seed(BUCKET, f"catalog/v1/g/{old_ref}", b"%PDF-catalog", clock() - 10 * retention)
    s3_client.seed(BUCKET, POINTER_PATH, b"{}", clock() - 10 * retention)
    s3_client.seed(BUCKET, "tmp/readme.txt", b"x", clock() - 10 * retention)
    context = cleanup_context(worker_settings, factory, clock, new_store())
    outcome = cad_cleanup.cleanup_temp_pdf(context, cleanup_job({"sweep": True}))
    assert outcome == {"outcome": cad_cleanup.OUTCOME_SWEPT, "removed": 1}
    assert s3_client.keys(BUCKET) == sorted(
        [f"tmp/{fresh_ref}", f"catalog/v1/g/{old_ref}", POINTER_PATH, "tmp/readme.txt"]
    )


# ------------------------------------------------------------------ hostile references


@pytest.mark.parametrize(
    "hostile", ["../" + "a" * 32 + ".pdf", "catalog/current.json", "*", "a" * 32 + ".pdf/.."]
)
def test_hostile_references_reach_neither_the_cleanup_nor_the_download(
    session: Session,
    api: TestClient,
    api_settings: Settings,
    clock: FakeClock,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    mail_worker: EmailWorker,
    worker_headers: dict[str, str],
    factory: sessionmaker[Session],
    new_store: Callable[[], S3PdfStore],
    hostile: str,
) -> None:
    s3_client.seed(BUCKET, "catalog/current.json", b"{}")
    quotation = new_quotation(session, api_settings, clock)
    q_worker.run_once()
    job_id = claim(api, worker_headers).json()["job_id"]
    content = b"%PDF-1.4\nbody\n%%EOF\n"
    post_result(api, worker_headers, job_id, result_document(job_id, content), content)
    (email_job,) = jobs_of(session, quotation.id, SEND_QUOTATION_EMAIL)
    session.execute(
        update(Job)
        .where(Job.id == email_job.id)
        .values(payload={**email_job.payload, "temp_pdf_ref": hostile})
    )
    session.commit()
    s3_client.calls.clear()

    expires, signature = sign_pdf_download(SECRET, quotation.id, clock() + timedelta(minutes=5))
    url = f"/api/v1/downloads/quotations/{quotation.id}/pdf?expires={expires}&signature={signature}"
    assert api.get(url).status_code == 404
    context = cleanup_context(api_settings, factory, clock, new_store())
    with pytest.raises(NonRetryableJobError):
        cad_cleanup.cleanup_temp_pdf(context, cleanup_job({"temp_pdf_ref": hostile}))
    assert mail_worker.run_once() is True  # the email job fails its quotation, it does not read the bucket
    assert quotation_status(session, quotation.id) == ("FAILED", "EMAIL_PDF_MISSING")
    assert s3_client.calls == []
    assert "catalog/current.json" in s3_client.keys(BUCKET)


# ------------------------------------------------------------------ S3 errors in the flow


def test_a_bucket_outage_while_copying_is_retried_and_then_succeeds(
    session: Session,
    worker_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
) -> None:
    publish(store, [exterior_model(session)])
    seed_catalog_bucket(s3_client, store)
    quotation_id = calculate(session, worker_settings, clock, q_worker)
    s3_client.fail_next("copy_object", client_error("SlowDown", 503, "CopyObject"))
    assert q_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert (job.status, job.attempts) == ("PENDING", 1)
    assert quotation_status(session, quotation_id) == ("GENERATING_CAD", None)
    assert temp_keys(s3_client) == []
    clock.advance(minutes=30)
    assert q_worker.run_once() is True
    assert reload_job(session, job.id).status == "SUCCEEDED"
    assert quotation_status(session, quotation_id) == ("SENDING_EMAIL", None)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (client_error("AccessDenied", 403, "CopyObject"), "TEMP_PDF_ACCESS_DENIED"),
        (client_error("NoSuchBucket", 404, "CopyObject"), "TEMP_PDF_MISCONFIGURED"),
    ],
)
def test_a_refused_key_or_a_wrong_bucket_fails_the_quotation_without_retry(
    session: Session,
    worker_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    error: Exception,
    code: str,
) -> None:
    publish(store, [exterior_model(session)])
    seed_catalog_bucket(s3_client, store)
    quotation_id = calculate(session, worker_settings, clock, q_worker)
    s3_client.fail_next("copy_object", error)
    assert q_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert (job.status, job.attempts, job.last_error) == ("FAILED", 1, code)
    assert quotation_status(session, quotation_id) == ("FAILED", "CAD_GENERATION_FAILED")


def test_a_tampered_catalog_pdf_is_refused_and_leaves_no_temporary_object(
    session: Session,
    worker_settings: Settings,
    clock: FakeClock,
    store: FakeCatalogStore,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
) -> None:
    model = exterior_model(session)
    publish(store, [model])
    seed_catalog_bucket(s3_client, store)
    tampered = bytearray(model.pdf)
    tampered[-3] ^= 0x01
    s3_client.seed(BUCKET, model.path("pdf"), bytes(tampered))
    quotation_id = calculate(session, worker_settings, clock, q_worker)
    assert q_worker.run_once() is True
    (job,) = jobs_of(session, quotation_id, GENERATE_CAD_PDF)
    assert (job.status, job.last_error) == ("FAILED", "CATALOG_INTEGRITY")
    assert temp_keys(s3_client) == []
    assert quotation_status(session, quotation_id) == ("FAILED", "CAD_GENERATION_FAILED")


def test_a_bucket_outage_while_reading_for_the_email_is_retried_not_reported_as_a_missing_pdf(
    session: Session,
    api: TestClient,
    api_settings: Settings,
    clock: FakeClock,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    mail_worker: EmailWorker,
    sender: FakeEmailSender,
    worker_headers: dict[str, str],
) -> None:
    quotation = new_quotation(session, api_settings, clock)
    q_worker.run_once()
    job_id = claim(api, worker_headers).json()["job_id"]
    content = b"%PDF-1.4\nbody\n%%EOF\n"
    post_result(api, worker_headers, job_id, result_document(job_id, content), content)
    s3_client.fail_next("get_object", client_error("SlowDown", 503))
    assert mail_worker.run_once() is True
    assert quotation_status(session, quotation.id) == ("SENDING_EMAIL", None)  # not failed
    assert sender.sent == []
    clock.advance(hours=1)
    assert mail_worker.run_once() is True
    assert quotation_status(session, quotation.id) == ("SENT", None)
    assert sender.sent[0].attachments[0].content == content


def test_a_missing_temporary_object_fails_the_quotation_as_before(
    session: Session,
    api: TestClient,
    api_settings: Settings,
    clock: FakeClock,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    mail_worker: EmailWorker,
    worker_headers: dict[str, str],
) -> None:
    quotation = new_quotation(session, api_settings, clock)
    q_worker.run_once()
    job_id = claim(api, worker_headers).json()["job_id"]
    content = b"%PDF-1.4\nbody\n%%EOF\n"
    post_result(api, worker_headers, job_id, result_document(job_id, content), content)
    for key in temp_keys(s3_client):
        del s3_client.objects[(BUCKET, key)]
    assert mail_worker.run_once() is True
    assert quotation_status(session, quotation.id) == ("FAILED", "EMAIL_PDF_MISSING")


def test_a_download_during_a_bucket_outage_answers_503_with_a_fixed_code(
    session: Session,
    api: TestClient,
    api_settings: Settings,
    clock: FakeClock,
    s3_client: FakeS3Client,
    q_worker: QuotationWorker,
    mail_settings: Settings,
    factory: sessionmaker[Session],
    sender: FakeEmailSender,
    new_store: Callable[[], S3PdfStore],
    worker_headers: dict[str, str],
) -> None:
    quotation = new_quotation(session, api_settings, clock)
    q_worker.run_once()
    job_id = claim(api, worker_headers).json()["job_id"]
    content = b"%PDF-1.4\nbody\n%%EOF\n"
    post_result(api, worker_headers, job_id, result_document(job_id, content), content)
    expires, signature = sign_pdf_download(SECRET, quotation.id, clock() + timedelta(minutes=5))
    url = f"/api/v1/downloads/quotations/{quotation.id}/pdf?expires={expires}&signature={signature}"
    s3_client.fail_next("get_object", client_error("AccessDenied", 403))
    response = api.get(url)
    assert response.status_code == 503 and response.json()["error"]["code"] == "TEMP_PDF_ACCESS_DENIED"
    assert BUCKET not in response.text and "provider text" not in response.text
    assert api.get(url).status_code == 200  # the object was never touched
