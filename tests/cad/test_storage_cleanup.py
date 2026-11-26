"""Temporary PDF storage, the orphan sweep, the CLEANUP_TEMP_PDF handler and the worker schedule."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.infrastructure.job_queue import queue as jq
from app.infrastructure.job_queue.models import Job
from app.infrastructure.job_queue.policy import CLEANUP_TEMP_PDF, WORKER_BACKEND
from app.modules.cad import cleanup, storage
from app.workers.quotation_worker import SWEEP_BUCKET_SECONDS, QuotationWorker
from tests.cad.conftest import SessionFactory, minimal_pdf, stored_files
from tests.quotations.conftest import FakeClock

REF = "0123456789abcdef0123456789abcdef.pdf"


def age(path: Path, when: float) -> None:
    os.utime(path, (when, when), follow_symlinks=False)


# ------------------------------------------------------------------------------------ store_pdf


def test_store_pdf_uses_a_random_name_mode_0600_and_creates_the_directory(tmp_path: Path) -> None:
    directory = tmp_path / "a" / "b"
    names = {storage.store_pdf(directory, minimal_pdf(str(i))) for i in range(20)}
    assert len(names) == 20
    assert all(storage.PDF_REF_PATTERN.fullmatch(n) for n in names)
    for path in directory.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert {p.name for p in directory.iterdir()} == names  # no temporary leftovers
    name = sorted(names)[0]
    assert storage.read_pdf(directory, name) is not None


def test_store_pdf_is_not_affected_by_a_permissive_umask(tmp_path: Path) -> None:
    previous = os.umask(0)
    try:
        name = storage.store_pdf(tmp_path, b"%PDF-1.4\n%%EOF\n")
    finally:
        os.umask(previous)
    assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600


def test_a_failed_write_leaves_no_partial_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        storage.store_pdf(tmp_path, b"%PDF-1.4\n%%EOF\n")
    assert list(tmp_path.iterdir()) == []


def test_read_and_delete_refuse_anything_that_is_not_a_reference(tmp_path: Path) -> None:
    for bad in ["../x.pdf", "a/b.pdf", "/etc/passwd", REF.upper(), REF + "x", "x.pdf", "", REF[:-4] + ".txt"]:
        assert storage.read_pdf(tmp_path, bad) is None
        with pytest.raises(ValueError):
            storage.delete_pdf(tmp_path, bad)


def test_delete_pdf_removes_a_file_once_and_tolerates_a_missing_one(tmp_path: Path) -> None:
    name = storage.store_pdf(tmp_path, b"%PDF-1.4\n%%EOF\n")
    assert storage.delete_pdf(tmp_path, name) is True
    assert storage.delete_pdf(tmp_path, name) is False
    assert storage.delete_pdf(tmp_path / "missing", REF) is False


def test_delete_pdf_never_follows_or_removes_a_symlink(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    directory = tmp_path / "pdfs"
    directory.mkdir()
    (directory / REF).symlink_to(outside)
    assert storage.delete_pdf(directory, REF) is False
    assert storage.read_pdf(directory, REF) is None
    assert outside.read_text() == "keep me"
    assert (directory / REF).is_symlink()


# --------------------------------------------------------------------------------- cleanup_orphans


def test_cleanup_removes_old_files_and_keeps_new_ones(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    old = storage.store_pdf(tmp_path, b"old")
    new = storage.store_pdf(tmp_path, b"new")
    edge = storage.store_pdf(tmp_path, b"edge")
    age(tmp_path / old, now - 25 * 3600)
    age(tmp_path / new, now - 3600)
    age(tmp_path / edge, now - 24 * 3600)
    limit = datetime.fromtimestamp(now - 24 * 3600, UTC)
    removed = storage.cleanup_orphans(tmp_path, limit)
    assert removed == [old]
    assert {p.name for p in tmp_path.iterdir()} == {new, edge}  # exactly at the limit is kept


def test_cleanup_ignores_names_that_do_not_match_symlinks_and_directories(tmp_path: Path) -> None:
    ancient = 1_000_000_000.0
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "precious.pdf"
    target.write_bytes(b"%PDF-1.4\n%%EOF\n")
    age(target, ancient)
    directory = tmp_path / "pdfs"
    directory.mkdir()
    keep = [
        "notes.txt",
        "report.pdf",
        REF.upper(),
        "0123456789abcdef0123456789abcde.pdf",  # 31 characters
        "0123456789abcdef0123456789abcdef0.pdf",  # 33 characters
        "0123456789abcdef0123456789abcdef.pdf.bak",
        ".hidden",
        ".0123456789abcdef0123456789abcdef.pdf",
    ]
    for name in keep:
        (directory / name).write_bytes(b"x")
        age(directory / name, ancient)
    (directory / REF).symlink_to(target)  # matches the pattern but is a link
    folder = directory / ("f" * 32 + ".pdf")
    folder.mkdir()  # matches the pattern but is a directory
    (folder / "inner.pdf").write_bytes(b"x")
    age(folder, ancient)
    age(directory / REF, ancient)
    assert storage.cleanup_orphans(directory, datetime.fromtimestamp(ancient + 10, UTC)) == []
    assert sorted(p.name for p in directory.iterdir()) == sorted([*keep, REF, folder.name])
    assert (folder / "inner.pdf").exists()
    assert target.exists()
    assert (directory / REF).is_symlink()


def test_cleanup_removes_leftovers_of_an_interrupted_write_and_tolerates_a_missing_directory(
    tmp_path: Path,
) -> None:
    leftover = tmp_path / (".0123456789abcdef0123456789abcdef.tmp")
    leftover.write_bytes(b"partial")
    age(leftover, 1_000_000_000.0)
    assert storage.cleanup_orphans(tmp_path, datetime.fromtimestamp(1_000_000_100, UTC)) == [leftover.name]
    assert storage.cleanup_orphans(tmp_path / "missing", datetime.now(UTC)) == []


# --------------------------------------------------------------------------------------- handler


def run_handler(
    factory: SessionFactory,
    settings: Settings,
    clock: FakeClock,
    payload: dict[str, object],
    key: str,
) -> Job:
    worker = QuotationWorker(factory, settings, worker_id="w", clock=clock, jitter=lambda: 0.0)
    with factory() as s, s.begin():
        job_id = jq.enqueue(
            s,
            job_type=CLEANUP_TEMP_PDF,
            worker_type=WORKER_BACKEND,
            idempotency_key=key,
            payload=payload,
            now=clock(),
        ).job_id
    assert worker.run_once() is True
    with factory() as s:
        return s.scalars(select(Job).where(Job.id == job_id)).one()


def test_the_handler_deletes_the_referenced_file_and_is_idempotent(
    factory: SessionFactory, cad_settings: Settings, clock: FakeClock, pdf_dir: Path
) -> None:
    name = storage.store_pdf(pdf_dir, minimal_pdf())
    first = run_handler(factory, cad_settings, clock, {"temp_pdf_ref": name}, "c1")
    assert (first.status, first.result) == ("SUCCEEDED", {"outcome": cleanup.OUTCOME_DELETED})
    assert stored_files(pdf_dir) == []
    second = run_handler(factory, cad_settings, clock, {"temp_pdf_ref": name}, "c2")
    assert (second.status, second.result) == ("SUCCEEDED", {"outcome": cleanup.OUTCOME_ALREADY_GONE})


@pytest.mark.parametrize("ref", ["../../etc/passwd", "../" + REF, "x.pdf", 5, None])
def test_the_handler_never_uses_a_bad_reference_as_a_path(
    factory: SessionFactory,
    cad_settings: Settings,
    clock: FakeClock,
    pdf_dir: Path,
    tmp_path: Path,
    ref: object,
) -> None:
    victim = tmp_path / "victim.pdf"
    victim.write_bytes(b"keep")
    job = run_handler(factory, cad_settings, clock, {"temp_pdf_ref": ref}, "bad")
    assert job.status == "FAILED"  # not retried: a retry cannot fix a bad reference
    assert victim.read_bytes() == b"keep"


def test_the_sweep_job_removes_only_files_older_than_the_retention(
    factory: SessionFactory, cad_settings: Settings, clock: FakeClock, pdf_dir: Path
) -> None:
    old = storage.store_pdf(pdf_dir, b"old")
    recent = storage.store_pdf(pdf_dir, b"recent")
    age(
        pdf_dir / old,
        (clock() - timedelta(hours=cad_settings.CAD_PDF_RETENTION_HOURS, minutes=1)).timestamp(),
    )
    age(pdf_dir / recent, (clock() - timedelta(hours=1)).timestamp())
    job = run_handler(factory, cad_settings, clock, {"sweep": True}, "sweep:1")
    assert (job.status, job.result) == ("SUCCEEDED", {"outcome": cleanup.OUTCOME_SWEPT, "removed": 1})
    assert [p.name for p in stored_files(pdf_dir)] == [recent]


def test_the_retention_comes_from_the_setting(
    factory: SessionFactory, cad_settings: Settings, clock: FakeClock, pdf_dir: Path
) -> None:
    short = cad_settings.model_copy(update={"CAD_PDF_RETENTION_HOURS": 1})
    name = storage.store_pdf(pdf_dir, b"x")
    age(pdf_dir / name, (clock() - timedelta(hours=2)).timestamp())
    assert run_handler(factory, short, clock, {"sweep": True}, "sweep:2").result == {
        "outcome": cleanup.OUTCOME_SWEPT,
        "removed": 1,
    }


# ------------------------------------------------------------------------------ periodic sweep


def test_the_worker_queues_one_sweep_per_hour_whatever_the_number_of_workers(
    factory: SessionFactory, cad_settings: Settings, clock: FakeClock, session: Session
) -> None:
    workers = [QuotationWorker(factory, cad_settings, worker_id=f"w{i}", clock=clock) for i in range(3)]

    def sweeps() -> list[Job]:
        session.rollback()
        return list(
            session.scalars(select(Job).where(Job.job_type == CLEANUP_TEMP_PDF).order_by(Job.created_at))
        )

    for worker in workers:
        worker.schedule_periodic()
        worker.schedule_periodic()
    first = sweeps()
    assert len(first) == 1
    assert first[0].payload == {"sweep": True}
    assert first[0].worker_type == WORKER_BACKEND
    assert first[0].idempotency_key == f"cleanup-sweep:{int(clock().timestamp()) // SWEEP_BUCKET_SECONDS}"
    clock.advance(minutes=30)
    for worker in workers:
        worker.schedule_periodic()
    assert len(sweeps()) == 1  # 09:30 is still the 09:00 hour
    clock.advance(hours=2)
    for worker in workers:
        worker.schedule_periodic()
    assert len(sweeps()) == 2
