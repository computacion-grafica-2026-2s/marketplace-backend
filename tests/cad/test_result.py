"""The result endpoint: validation, storage, state changes, idempotency, failures and cleanup on error."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue import queue as jq
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import CLEANUP_TEMP_PDF, SEND_QUOTATION_EMAIL, WORKER_BACKEND
from app.modules.cad import service, storage
from app.modules.cad.contract import CONTRACT_DIRECTORY
from app.modules.quotations import state_machine as sm
from app.modules.quotations.context import WorkflowContext
from app.modules.quotations.models import Quotation
from app.modules.users.models import User
from app.workers.quotation_worker import QuotationWorker
from tests.cad.conftest import (
    INTERNAL,
    SessionFactory,
    build_client,
    claim,
    failure,
    make_cad_job,
    minimal_pdf,
    post_result,
    reload_job,
    reload_quotation,
    result_document,
    stored_files,
    user_headers,
)
from tests.quotations.conftest import FakeClock


class Setup:
    """A claimed job plus everything a test needs to upload for it."""

    def __init__(
        self,
        client: TestClient,
        session: Session,
        settings: Settings,
        clock: FakeClock,
        worker: QuotationWorker,
        headers: dict[str, str],
        user: User | None = None,
    ) -> None:
        self.client, self.session, self.settings, self.clock = client, session, settings, clock
        self.worker, self.headers = worker, headers
        self.quotation, job = make_cad_job(session, settings, clock, worker, user)
        self.job_id = job.id
        assert claim(client, headers).status_code == 200

    def post(self, document: dict[str, Any] | str, pdf: bytes | None = None, **kwargs: Any) -> Any:
        return post_result(self.client, self.headers, self.job_id, document, pdf, **kwargs)

    def upload_ok(self, pdf: bytes | None = None) -> Any:
        content = pdf if pdf is not None else minimal_pdf()
        return self.post(result_document(self.job_id, content), content)

    def job(self) -> Job:
        return reload_job(self.session, self.job_id)

    def state(self) -> Quotation:
        return reload_quotation(self.session, self.quotation.id)

    def emails(self) -> list[Job]:
        self.session.rollback()
        return list(self.session.scalars(select(Job).where(Job.job_type == SEND_QUOTATION_EMAIL)))


@pytest.fixture
def setup(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
) -> Setup:
    return Setup(client, session, cad_settings, clock, worker, worker_headers)


def error_code(response: Any) -> str:
    return str(response.json()["error"]["code"])


# ---------------------------------------------------------------------------------------- success


def test_success_stores_the_pdf_and_moves_job_quotation_and_email_job(setup: Setup, pdf_dir: Path) -> None:
    content = minimal_pdf("hello")
    response = setup.upload_ok(content)
    assert response.status_code == 200
    assert response.json() == {
        "job_id": str(setup.job_id),
        "job_status": "SUCCEEDED",
        "status": "RECORDED",
    }
    (stored,) = stored_files(pdf_dir)
    assert storage.PDF_REF_PATTERN.fullmatch(stored.name)
    assert stored.read_bytes() == content
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    assert stat.S_IMODE(pdf_dir.stat().st_mode) == 0o700
    job = setup.job()
    assert job.status == "SUCCEEDED" and job.completed_at == setup.clock()
    assert job.result == {
        "temp_pdf_ref": stored.name,
        "pdf_sha256": hashlib.sha256(content).hexdigest(),
        "size_bytes": len(content),
        "pdf_retention_until": (setup.clock() + timedelta(hours=24)).isoformat(),
    }
    quotation = setup.state()
    assert (quotation.status, quotation.failure_reason) == (sm.SENDING_EMAIL, None)
    (email,) = setup.emails()
    assert (email.worker_type, email.status, email.quotation_id) == ("BACKEND", "PENDING", quotation.id)
    assert email.idempotency_key == f"email:{quotation.id}:1"
    schema = json.loads((CONTRACT_DIRECTORY / "send-quotation-email-job.schema.json").read_text())
    assert list(Draft202012Validator(schema).iter_errors(email.payload)) == []
    assert email.payload == {
        "contract_version": "1.0",
        "quotation_id": str(quotation.id),
        "temp_pdf_ref": stored.name,
        "pdf_sha256": hashlib.sha256(content).hexdigest(),
        "pdf_retention_until": (setup.clock() + timedelta(hours=24)).isoformat(),
    }


def test_nothing_from_the_request_reaches_the_file_system(
    setup: Setup, pdf_dir: Path, tmp_path: Path
) -> None:
    content = minimal_pdf()
    document = result_document(setup.job_id, content)
    document["metadata"]["worker_id"] = "../../../../etc/cron.d/evil"
    document["metadata"]["worker_version"] = "..\\..\\evil"
    response = setup.post(document, content, filename="../../../evil.pdf")
    assert response.status_code == 200
    (stored,) = stored_files(pdf_dir)
    assert storage.PDF_REF_PATTERN.fullmatch(stored.name)
    assert "evil" not in stored.name
    everything = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}
    assert everything == {
        Path("var"),
        Path("var/pdfs"),
        Path("var/pdfs") / stored.name,
    }


@pytest.mark.parametrize(
    "job_id", ["..%2F..%2Fetc%2Fpasswd", "%2e%2e", "not-a-uuid", "00000000-0000-0000-0000-000000000000"]
)
def test_a_hostile_job_id_in_the_path_has_no_effect(setup: Setup, pdf_dir: Path, job_id: str) -> None:
    content = minimal_pdf()
    response = post_result(setup.client, setup.headers, job_id, result_document(job_id, content), content)
    assert response.status_code in (404, 422)
    assert stored_files(pdf_dir) == []


def test_a_job_id_that_differs_from_the_path_is_422(setup: Setup, pdf_dir: Path) -> None:
    content = minimal_pdf()
    response = setup.post(result_document(uuid.uuid4(), content), content)
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "result.job_id"
    assert stored_files(pdf_dir) == []
    assert setup.job().status == "PROCESSING"


# ------------------------------------------------------------------------------ invalid documents


def broken_documents(job_id: uuid.UUID) -> dict[str, tuple[Any, bytes | None]]:
    good = minimal_pdf()
    base = result_document(job_id, good)

    def without(key: str) -> dict[str, Any]:
        return {k: v for k, v in base.items() if k != key}

    def changed(**changes: Any) -> dict[str, Any]:
        return {**base, **changes}

    return {
        "not json": ("{not json", good),
        "json array": ("[]", good),
        "no metadata": (without("metadata"), good),
        "no success flag": (without("success"), good),
        "success without pdf object": (without("pdf"), good),
        "extra field": (changed(extra=1), good),
        "bad hash format": (changed(pdf={"size_bytes": len(good), "sha256": "ABC"}), good),
        "zero size": (changed(pdf={"size_bytes": 0, "sha256": "a" * 64}), good),
        "bad version": (changed(contract_version="one"), good),
        "bad timestamp": (changed(metadata={**base["metadata"], "started_at": "yesterday"}), good),
        "failure with pdf object": (
            changed(success=False, error=failure(), pdf=base["pdf"]),
            None,
        ),
        "failure without error": ({**without("pdf"), "success": False}, None),
        "unknown category": (result_document(job_id, error=failure(category="WHATEVER")), None),
        "retryable not boolean": (
            result_document(job_id, error={"category": "TIMEOUT", "message": "m", "retryable": "yes"}),
            None,
        ),
        "message too long": (result_document(job_id, error=failure(message="x" * 501)), None),
        "success but no pdf part": (base, None),
        "failure but pdf part": (result_document(job_id, error=failure()), good),
    }


@pytest.mark.parametrize("case", list(broken_documents(uuid.uuid4())))
def test_an_invalid_result_is_422_in_the_standard_envelope(setup: Setup, pdf_dir: Path, case: str) -> None:
    document, pdf = broken_documents(setup.job_id)[case]
    response = setup.post(document, pdf)
    assert response.status_code == 422, response.text
    body = response.json()["error"]
    assert body["code"] == "VALIDATION_FAILED"
    assert body["correlation_id"]
    assert isinstance(body["details"], list) and body["details"]
    assert stored_files(pdf_dir) == []
    assert setup.job().status == "PROCESSING"
    assert setup.state().status == sm.GENERATING_PDF


def test_the_result_part_is_required(setup: Setup) -> None:
    response = setup.client.post(
        f"{INTERNAL}/jobs/{setup.job_id}/result",
        files={"pdf": ("a.pdf", minimal_pdf(), "application/pdf")},
        headers=setup.headers,
    )
    assert response.status_code == 422
    assert error_code(response) == "VALIDATION_FAILED"


def test_errors_do_not_echo_submitted_values(setup: Setup) -> None:
    secret = "SECRET-VALUE-9f3a"
    document = result_document(setup.job_id, minimal_pdf(), contract_version=secret)
    response = setup.post(document, minimal_pdf())
    assert response.status_code == 422
    assert secret not in response.text


# --------------------------------------------------------------------------------- PDF checks


@pytest.mark.parametrize(
    ("case", "field"),
    [("sha", "result.pdf.sha256"), ("size", "result.pdf.size_bytes"), ("magic", "pdf")],
)
def test_a_pdf_that_does_not_match_its_description_is_422(
    setup: Setup, pdf_dir: Path, case: str, field: str
) -> None:
    content = minimal_pdf()
    document = result_document(setup.job_id, content)
    upload = content
    if case == "sha":
        upload = minimal_pdf("changed")[: len(content)].ljust(len(content), b" ")
    elif case == "size":
        upload = content + b" "
    else:
        upload = b"GIF89a" + content[6:]
        document = result_document(setup.job_id, upload)
    response = setup.post(document, upload)
    assert response.status_code == 422
    assert error_code(response) == "CAD_PDF_INVALID"
    assert response.json()["error"]["details"][0]["field"] == field
    assert stored_files(pdf_dir) == []
    assert (setup.job().status, setup.state().status) == ("PROCESSING", sm.GENERATING_PDF)


def test_a_declared_hash_for_other_bytes_is_422(setup: Setup, pdf_dir: Path) -> None:
    document = result_document(setup.job_id, minimal_pdf("a"))
    response = setup.post(document, minimal_pdf("b"))
    assert response.status_code == 422
    assert stored_files(pdf_dir) == []


def test_an_oversize_pdf_is_413(
    cad_settings: Settings,
    factory: SessionFactory,
    session: Session,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
    pdf_dir: Path,
) -> None:
    small = cad_settings.model_copy(update={"CAD_MAX_PDF_BYTES": 200})
    for client in build_client(small, factory, clock):
        setup = Setup(client, session, small, clock, worker, worker_headers)
        big = b"%PDF-1.4\n" + b"0" * 300 + b"\n%%EOF\n"
        response = setup.post(result_document(setup.job_id, big), big)
        assert response.status_code == 413
        assert error_code(response) == "CAD_PDF_TOO_LARGE"
        assert stored_files(pdf_dir) == []
        exact = b"%PDF-1.4\n" + b"0" * (200 - 9 - 7) + b"\n%%EOF\n"
        assert len(exact) == 200
        assert (
            setup.post(result_document(setup.job_id, exact), exact).status_code == 200
        )  # the limit is inclusive


# --------------------------------------------------------------------------------- job states


def test_a_result_for_an_unknown_job_is_404(setup: Setup, pdf_dir: Path) -> None:
    unknown = uuid.uuid4()
    content = minimal_pdf()
    response = post_result(setup.client, setup.headers, unknown, result_document(unknown, content), content)
    assert response.status_code == 404
    assert error_code(response) == "NOT_FOUND"
    assert stored_files(pdf_dir) == []


def test_a_result_for_a_job_nobody_claimed_is_409(
    client: TestClient,
    session: Session,
    cad_settings: Settings,
    clock: FakeClock,
    worker: QuotationWorker,
    worker_headers: dict[str, str],
    pdf_dir: Path,
) -> None:
    _, job = make_cad_job(session, cad_settings, clock, worker)
    content = minimal_pdf()
    response = post_result(client, worker_headers, job.id, result_document(job.id, content), content)
    assert response.status_code == 409
    assert error_code(response) == "CAD_JOB_NOT_CLAIMED"
    assert stored_files(pdf_dir) == []
    assert reload_job(session, job.id).status == "PENDING"


def test_a_result_for_a_job_of_another_type_is_404(
    client: TestClient,
    factory: SessionFactory,
    clock: FakeClock,
    worker_headers: dict[str, str],
    pdf_dir: Path,
) -> None:
    with factory() as s, s.begin():
        other = jq.enqueue(
            s, job_type=CLEANUP_TEMP_PDF, worker_type=WORKER_BACKEND, idempotency_key="k", now=clock()
        ).job_id
    content = minimal_pdf()
    response = post_result(client, worker_headers, other, result_document(other, content), content)
    assert response.status_code == 404
    assert stored_files(pdf_dir) == []


def test_the_quotation_changing_underneath_is_409_and_leaves_no_file(setup: Setup, pdf_dir: Path) -> None:
    setup.session.execute(
        update(Quotation).where(Quotation.id == setup.quotation.id).values(status=sm.EXPIRED)
    )
    setup.session.commit()
    response = setup.upload_ok()
    assert response.status_code == 409
    assert error_code(response) == "CAD_QUOTATION_STATE_INVALID"
    assert stored_files(pdf_dir) == []
    assert setup.job().status == "FAILED"
    assert setup.state().status == sm.EXPIRED
    assert setup.emails() == []


def test_a_failed_transaction_removes_the_file_and_changes_nothing(
    setup: Setup, pdf_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*_: object, **__: object) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(jq, "enqueue", explode)
    assert setup.upload_ok().status_code == 500
    monkeypatch.undo()
    assert stored_files(pdf_dir) == []
    assert (setup.job().status, setup.state().status) == ("PROCESSING", sm.GENERATING_PDF)
    assert setup.emails() == []
    assert setup.upload_ok().status_code == 200  # the worker may simply retry


# ------------------------------------------------------------------------------- idempotency


def test_the_same_result_twice_is_accepted_without_duplicate_work(setup: Setup, pdf_dir: Path) -> None:
    content = minimal_pdf()
    first = setup.upload_ok(content)
    (stored,) = stored_files(pdf_dir)
    second = setup.upload_ok(content)
    assert (first.status_code, second.status_code) == (200, 200)
    assert second.json()["status"] == "DUPLICATE"
    assert stored_files(pdf_dir) == [stored]
    assert len(setup.emails()) == 1
    stored_result = setup.job().result
    assert stored_result is not None and stored_result["temp_pdf_ref"] == stored.name
    assert setup.state().status == sm.SENDING_EMAIL


def test_a_different_pdf_for_a_finished_job_is_409_conflict(setup: Setup, pdf_dir: Path) -> None:
    setup.upload_ok(minimal_pdf("one"))
    (stored,) = stored_files(pdf_dir)
    other = setup.upload_ok(minimal_pdf("two"))
    assert other.status_code == 409
    assert error_code(other) == "CAD_RESULT_CONFLICT"
    assert stored_files(pdf_dir) == [stored]
    assert len(setup.emails()) == 1


def test_a_failure_after_a_success_is_a_conflict(setup: Setup) -> None:
    setup.upload_ok()
    response = setup.post(result_document(setup.job_id, error=failure("INVALID_GEOMETRY", False)))
    assert response.status_code == 409
    assert error_code(response) == "CAD_RESULT_CONFLICT"
    assert setup.state().status == sm.SENDING_EMAIL


def test_a_success_after_a_final_failure_is_a_conflict(setup: Setup, pdf_dir: Path) -> None:
    assert (
        setup.post(result_document(setup.job_id, error=failure("INVALID_GEOMETRY", False))).status_code == 200
    )
    response = setup.upload_ok()
    assert response.status_code == 409
    assert error_code(response) == "CAD_RESULT_CONFLICT"
    assert stored_files(pdf_dir) == []
    assert setup.state().status == sm.FAILED


def test_concurrent_identical_uploads_produce_one_file_one_email_job(
    cad_settings: Settings,
    factory: SessionFactory,
    setup: Setup,
    pdf_dir: Path,
) -> None:
    ctx = WorkflowContext(factory, cad_settings, setup.clock)
    content = minimal_pdf()
    document = json.dumps(result_document(setup.job_id, content))
    barrier = threading.Barrier(4)

    def run(_: int) -> str:
        barrier.wait()
        return service.submit_result(ctx, setup.job_id, document, io.BytesIO(content)).status.value

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(run, range(4)))
    assert sorted(outcomes) == ["DUPLICATE", "DUPLICATE", "DUPLICATE", "RECORDED"]
    assert len(stored_files(pdf_dir)) == 1
    assert len(setup.emails()) == 1


# ----------------------------------------------------------------------------------- failures


def test_a_retryable_failure_requeues_with_backoff_and_ends_in_a_safe_quotation_failure(
    setup: Setup, pdf_dir: Path
) -> None:
    owner = setup.session.get(User, setup.quotation.user_id)
    assert owner is not None
    owner_headers = user_headers(setup.settings, owner)
    secret = "C:\\Users\\bob\\inventor.log SECRET-DETAIL"
    document = result_document(setup.job_id, error=failure("TIMEOUT", True, secret))
    now = setup.clock()
    delays = [(60, 66), (120, 132)]
    for attempt, (low, high) in enumerate(delays, start=1):
        response = setup.post(document)
        assert response.status_code == 200
        assert response.json()["job_status"] == "PENDING"
        job = setup.job()
        assert job.status == "PENDING" and job.attempts == attempt and job.locked_by is None
        assert timedelta(seconds=low) <= job.available_at - now <= timedelta(seconds=high)
        assert job.last_error == f"TIMEOUT: {secret}"
        assert setup.state().status == sm.GENERATING_PDF
        assert claim(setup.client, setup.headers).status_code == 204  # not due yet
        setup.clock.advance(seconds=high + 1)
        now = setup.clock()
        assert claim(setup.client, setup.headers).status_code == 200
    final = setup.post(document)  # the third and last attempt
    assert final.status_code == 200 and final.json()["job_status"] == "DEAD"
    job = setup.job()
    assert (job.status, job.attempts) == ("DEAD", 3)
    quotation = setup.state()
    assert (quotation.status, quotation.failure_reason) == (sm.FAILED, "CAD_GENERATION_FAILED")
    assert quotation.completed_at == setup.clock()
    for path in ("", "/status"):
        shown = setup.client.get(f"/api/v1/quotations/{quotation.id}{path}", headers=owner_headers)
        assert shown.status_code == 200 and "SECRET-DETAIL" not in shown.text
    assert stored_files(pdf_dir) == []
    assert setup.emails() == []
    assert setup.post(document).status_code == 200  # a repeat of the final failure is idempotent


def test_a_repeated_retryable_failure_while_the_job_waits_is_idempotent(setup: Setup) -> None:
    document = result_document(setup.job_id, error=failure("TIMEOUT", True))
    assert setup.post(document).status_code == 200
    available_at = setup.job().available_at
    again = setup.post(document)
    assert again.status_code == 200 and again.json()["status"] == "DUPLICATE"
    job = setup.job()
    assert (job.status, job.attempts, job.available_at) == ("PENDING", 1, available_at)
    different = setup.post(result_document(setup.job_id, error=failure("EXPORT_FAILED", True)))
    assert different.status_code == 409 and error_code(different) == "CAD_JOB_NOT_CLAIMED"


@pytest.mark.parametrize(
    "category", ["INVALID_GEOMETRY", "UNKNOWN_TEMPLATE", "INVALID_PARAMETER", "INTERNAL"]
)
def test_a_non_retryable_failure_fails_the_quotation_without_leaking_the_message(
    setup: Setup, pdf_dir: Path, category: str
) -> None:
    owner = setup.session.get(User, setup.quotation.user_id)
    assert owner is not None
    message = "License server lic.internal.example refused user jdoe"
    response = setup.post(result_document(setup.job_id, error=failure(category, False, message)))
    assert response.status_code == 200
    assert response.json()["job_status"] == "FAILED"
    job = setup.job()
    assert job.status == "FAILED" and job.attempts == 1
    assert job.last_error == f"{category}: {message}"
    quotation = setup.state()
    assert (quotation.status, quotation.failure_reason) == (sm.FAILED, f"CAD_{category}")
    status = setup.client.get(
        f"/api/v1/quotations/{quotation.id}/status", headers=user_headers(setup.settings, owner)
    )
    assert status.json()["failure_reason"] == f"CAD_{category}"
    assert "jdoe" not in status.text and "lic.internal" not in status.text
    assert setup.emails() == [] and stored_files(pdf_dir) == []
    repeated = setup.post(result_document(setup.job_id, error=failure(category, False, "other text")))
    assert repeated.status_code == 200 and repeated.json()["status"] == "DUPLICATE"
    other = setup.post(result_document(setup.job_id, error=failure("TIMEOUT", False)))
    assert other.status_code == 409 and error_code(other) == "CAD_RESULT_CONFLICT"


def test_a_failure_message_with_path_characters_is_stored_as_text_only(setup: Setup, tmp_path: Path) -> None:
    message = "../../etc/passwd\x00 ; rm -rf /"
    response = setup.post(result_document(setup.job_id, error=failure("INTERNAL", False, message)))
    assert response.status_code == 200
    assert setup.state().failure_reason == "CAD_INTERNAL"
    assert "\x00" not in (setup.job().last_error or "")
    assert list(tmp_path.rglob("*.pdf")) == []


def test_a_result_with_a_long_message_is_truncated_in_the_job(setup: Setup) -> None:
    message = "m" * 500
    setup.post(result_document(setup.job_id, error=failure("INTERNAL", False, message)))
    assert len(setup.job().last_error or "") <= 1000
