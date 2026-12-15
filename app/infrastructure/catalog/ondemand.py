"""On-demand 3D model client: ask the cad-worker to build a GLB to a free size, cache it in S3.

The backend has no build123d. When a configuration is not a pre-generated combination it POSTs
``{template_id, parameters}`` to the cad-worker on-demand HTTP service, which resolves the group, computes
the canonical key, builds the GLB on a cache miss, uploads it to ``catalog/ondemand/<group>/<key>.glb`` and
answers with that path plus the part labels. The backend then presigns the path from the same S3 bucket as
the catalog.

The port (``OnDemandClient``) has two implementations: ``HttpOnDemandClient`` (httpx) and
``FakeOnDemandClient`` (in memory, for tests). Both raise only the two errors below, never provider text, a
URL or the credential:

* ``OnDemandUnavailableError`` (retryable): timeout, connection error, HTTP 5xx or 502 "model storage is
  unavailable". The service turns it into a 503 the viewer can retry.
* ``OnDemandModelNotAvailableError`` (not retryable): HTTP 404 "unknown template" or 400 "invalid
  parameters". The service turns it into the same 404 as a missing pre-generated combination.

The credential travels only in the ``Authorization: Bearer`` header and is never logged.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NoReturn, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError

logger = logging.getLogger("app.catalog.ondemand")

ONDEMAND_PATH = "/ondemand/model"


class OnDemandError(Exception):
    """Base class of every on-demand failure. The message is a fixed text, safe to log."""

    retryable = False

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or type(self).__name__)


class OnDemandUnavailableError(OnDemandError):
    """Timeout, connection error, a 5xx answer or 502 storage error: trying again can help."""

    retryable = True


class OnDemandModelNotAvailableError(OnDemandError):
    """Unknown template (404) or invalid parameters (400): a retry will not help."""


@dataclass(frozen=True)
class OnDemandPart:
    name: str
    label: str


@dataclass(frozen=True)
class OnDemandModel:
    """The cad-worker answer: the group, the key, the cached GLB path, the part labels and the PDF ref.

    ``cached`` describes the GLB only; there is no separate flag for the PDF. The three ``pdf_*`` fields are
    the technical-drawing PDF the on-demand build also produces and caches next to the GLB, under
    ``catalog/ondemand/<group>/<key>.pdf`` in the same S3 bucket the backend catalog reads. They form a
    ``(path, size_bytes, sha256)`` reference the quotation flow uses exactly like a manifest PDF ref.
    """

    group: str
    key: str
    glb_path: str
    cached: bool
    parts: tuple[OnDemandPart, ...]
    pdf_path: str
    pdf_size_bytes: int
    pdf_sha256: str


class OnDemandClient(Protocol):
    def build(self, template_id: str, parameters: Mapping[str, str]) -> OnDemandModel:
        """Build (or fetch from cache) the GLB for ``(template_id, parameters)``.

        Raises ``OnDemandModelNotAvailableError`` (not producible) or ``OnDemandUnavailableError``
        (transient). Never returns provider text.
        """
        ...


# ---------------------------------------------------------------- response parsing


class _Part(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    name: StrictStr
    label: StrictStr


class _Response(BaseModel):
    """The 200 body of POST /ondemand/model (cad-worker on-demand service contract)."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    key: StrictStr = Field(min_length=1)
    group: StrictStr = Field(min_length=1)
    glb_path: StrictStr = Field(min_length=1)
    cached: StrictBool
    parts: list[_Part] = []
    pdf_path: StrictStr = Field(min_length=1)
    pdf_size_bytes: StrictInt = Field(gt=0)
    pdf_sha256: StrictStr = Field(min_length=1)


def _parse(body: bytes) -> OnDemandModel:
    try:
        parsed = _Response.model_validate_json(body)
    except ValidationError:
        raise OnDemandUnavailableError("the on-demand answer is not valid") from None
    return OnDemandModel(
        group=parsed.group,
        key=parsed.key,
        glb_path=parsed.glb_path,
        cached=parsed.cached,
        parts=tuple(OnDemandPart(name=p.name, label=p.label) for p in parsed.parts),
        pdf_path=parsed.pdf_path,
        pdf_size_bytes=parsed.pdf_size_bytes,
        pdf_sha256=parsed.pdf_sha256,
    )


# ---------------------------------------------------------------- HTTP implementation


class HttpOnDemandClient:
    """Calls the cad-worker on-demand HTTP service with a bearer credential and a timeout."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + ONDEMAND_PATH
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._transport = transport  # tests inject httpx.MockTransport

    def __repr__(self) -> str:  # no credential, ever
        return f"HttpOnDemandClient(url={self._url!r})"

    def build(self, template_id: str, parameters: Mapping[str, str]) -> OnDemandModel:
        payload = {"template_id": template_id, "parameters": dict(parameters)}
        headers = {"Authorization": f"Bearer {self._api_key}", "accept": "application/json"}
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.post(self._url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("on-demand request failed", extra={"error_class": type(exc).__name__})
            raise OnDemandUnavailableError("the on-demand service is unreachable") from None
        if response.is_success:
            return _parse(response.content)
        self._raise_for_status(response.status_code)

    def _raise_for_status(self, status_code: int) -> NoReturn:
        # 404 unknown template / 400 invalid parameters are not producible; everything else (401 bad
        # credential, 500 build failure, 502 storage, any other 5xx) is a transient/operational failure the
        # viewer can retry. The credential is ours and a 401 means a deployment mistake, not a bad request.
        if status_code in (400, 404):
            logger.info("on-demand model not available", extra={"status_code": status_code})
            raise OnDemandModelNotAvailableError("the on-demand model is not available")
        logger.warning("on-demand service error", extra={"status_code": status_code})
        raise OnDemandUnavailableError("the on-demand service failed")


# ---------------------------------------------------------------- in-memory fake


class FakeOnDemandClient:
    """In-memory ``OnDemandClient`` for tests. Makes no network call.

    ``answers`` maps a ``(template_id, frozenset(parameters.items()))`` key to an ``OnDemandModel`` or an
    ``OnDemandError`` to raise. ``default`` answers any request that is not in ``answers``; without one an
    unseeded request raises ``OnDemandModelNotAvailableError``.
    """

    def __init__(self, default: OnDemandModel | OnDemandError | None = None) -> None:
        self.answers: dict[tuple[str, frozenset[tuple[str, str]]], OnDemandModel | OnDemandError] = {}
        self.default = default
        self.calls: list[tuple[str, dict[str, str]]] = []

    def set(
        self,
        template_id: str,
        parameters: Mapping[str, str],
        answer: OnDemandModel | OnDemandError,
    ) -> None:
        self.answers[(template_id, frozenset(parameters.items()))] = answer

    def build(self, template_id: str, parameters: Mapping[str, str]) -> OnDemandModel:
        self.calls.append((template_id, dict(parameters)))
        answer = self.answers.get((template_id, frozenset(parameters.items())), self.default)
        if answer is None:
            raise OnDemandModelNotAvailableError("the on-demand model is not available")
        if isinstance(answer, OnDemandError):
            raise answer
        return answer


__all__ = [
    "FakeOnDemandClient",
    "HttpOnDemandClient",
    "OnDemandClient",
    "OnDemandError",
    "OnDemandModel",
    "OnDemandModelNotAvailableError",
    "OnDemandPart",
    "OnDemandUnavailableError",
]
