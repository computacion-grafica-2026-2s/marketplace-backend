"""Contract schemas of the CAD job, the CAD result and the email job (``contract/*.schema.json``).

The schemas are verbatim copies of ``docs/phase3/cad-contract/`` in the platform repository. Messages
about a violation name the location and the rule, never the submitted value.
"""

from __future__ import annotations

import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

CONTRACT_DIRECTORY = Path(__file__).parent / "contract"
FORMAT_CHECKER = FormatChecker()


class SchemaViolationError(Exception):
    """The document does not match its schema. ``issues`` are ``(location, rule)`` pairs."""

    def __init__(self, issues: list[tuple[str, str]]) -> None:
        super().__init__("; ".join(f"{field}: {issue}" for field, issue in issues))
        self.issues = issues


@lru_cache
def _validator(name: str) -> Draft202012Validator:
    schema = json.loads((CONTRACT_DIRECTORY / name).read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FORMAT_CHECKER)


def _violations(name: str, document: Any) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    for error in sorted(_validator(name).iter_errors(document), key=lambda e: list(map(str, e.path))):
        location = ".".join(str(part) for part in error.path) or "(document)"
        issues.append((location, f"violates '{error.validator}'"))
    return issues


def _check(name: str, document: Any) -> None:
    issues = _violations(name, document)
    if issues:
        raise SchemaViolationError(issues)


def validate_cad_job(document: Any) -> None:
    _check("cad-job.schema.json", document)


def validate_send_quotation_email_job(document: Any) -> None:
    _check("send-quotation-email-job.schema.json", document)


def validate_cad_result(document: Any) -> None:
    """Schema check plus the date-time fields (the format checker needs an optional package for them)."""
    _check("cad-result.schema.json", document)
    metadata = document["metadata"]
    issues: list[tuple[str, str]] = []
    for key in ("started_at", "finished_at"):
        try:
            datetime.fromisoformat(str(metadata[key]).replace("Z", "+00:00"))
        except ValueError:
            issues.append((f"metadata.{key}", "violates 'format'"))
    if issues:
        raise SchemaViolationError(issues)


def contract_major(version: str) -> int:
    """The MAJOR number of a ``MAJOR.MINOR`` string (leading zeros allowed)."""
    return int(version.split(".", 1)[0])
