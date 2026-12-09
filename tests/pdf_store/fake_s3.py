"""An in-memory stand-in for the boto3 S3 client methods the PDF store uses.

It follows the real answers where the store depends on them: ``NoSuchKey`` on a missing key, paginated
``list_objects_v2`` (``IsTruncated`` and ``NextContinuationToken``), a ``delete_object`` that succeeds for a
missing key, and ``LastModified`` as an aware datetime. The method signatures are explicit on purpose: a call
with an ``ACL`` argument is a ``TypeError`` here, so a test of the store proves no ACL is ever sent.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError


@dataclass
class StoredObject:
    data: bytes
    metadata: dict[str, str] = field(default_factory=dict)
    content_type: str | None = None
    modified: datetime = field(default_factory=lambda: datetime.now(UTC))


def client_error(code: str, status: int, operation: str = "GetObject") -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": "provider text that must never be logged"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        operation,
    )


class _Body:
    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)

    def read(self, amount: int = -1) -> bytes:
        return self._stream.read(amount)

    def close(self) -> None:
        self._stream.close()


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], StoredObject] = {}
        self.calls: list[tuple[str, str, str]] = []  # (operation, bucket, key)
        self.failures: dict[str, list[Exception]] = {}  # operation -> errors raised by the next calls

    # ------------------------------------------------------------------ test helpers

    def seed(self, bucket: str, key: str, data: bytes, modified: datetime | None = None) -> None:
        self.objects[(bucket, key)] = StoredObject(data, modified=modified or datetime.now(UTC))

    def keys(self, bucket: str, prefix: str = "") -> list[str]:
        return sorted(key for (b, key) in self.objects if b == bucket and key.startswith(prefix))

    def fail_next(self, operation: str, error: Exception, times: int = 1) -> None:
        self.failures.setdefault(operation, []).extend([error] * times)

    def operations(self, name: str) -> list[tuple[str, str, str]]:
        return [call for call in self.calls if call[0] == name]

    def _enter(self, operation: str, bucket: str, key: str) -> None:
        self.calls.append((operation, bucket, key))
        pending = self.failures.get(operation)
        if pending:
            raise pending.pop(0)

    # ------------------------------------------------------------------ the S3 API subset

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str | None = None,
        Metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._enter("put_object", Bucket, Key)
        self.objects[(Bucket, Key)] = StoredObject(bytes(Body), dict(Metadata or {}), ContentType)
        return {}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._enter("get_object", Bucket, Key)
        stored = self.objects.get((Bucket, Key))
        if stored is None:
            raise client_error("NoSuchKey", 404)
        return {
            "Body": _Body(stored.data),
            "Metadata": dict(stored.metadata),
            "ContentLength": len(stored.data),
        }

    def copy_object(
        self,
        *,
        Bucket: str,
        Key: str,
        CopySource: dict[str, str],
        MetadataDirective: str,
        ContentType: str,
        Metadata: dict[str, str],
    ) -> dict[str, Any]:
        self._enter("copy_object", Bucket, Key)
        source = self.objects.get((CopySource["Bucket"], CopySource["Key"]))
        if source is None:
            raise client_error("NoSuchKey", 404, "CopyObject")
        assert MetadataDirective == "REPLACE"
        self.objects[(Bucket, Key)] = StoredObject(source.data, dict(Metadata), ContentType)
        return {}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._enter("delete_object", Bucket, Key)
        self.objects.pop((Bucket, Key), None)
        return {}

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str = "", MaxKeys: int = 1000, ContinuationToken: str | None = None
    ) -> dict[str, Any]:
        self._enter("list_objects_v2", Bucket, Prefix)
        # Like S3, the continuation token marks a key (here: the last one returned), not a position, so
        # deleting objects between pages does not skip any.
        keys = [
            key for key in self.keys(Bucket, Prefix) if ContinuationToken is None or key > ContinuationToken
        ]
        page = keys[:MaxKeys]
        result: dict[str, Any] = {
            "Contents": [
                {"Key": key, "LastModified": self.objects[(Bucket, key)].modified, "Size": 1} for key in page
            ],
            "IsTruncated": len(keys) > MaxKeys,
        }
        if result["IsTruncated"]:
            result["NextContinuationToken"] = page[-1]
        return result
