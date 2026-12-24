"""Immutable raw snapshot store.

Every fetch is written byte-exact and never modified. Two reasons this tier
exists, both from the planning docs:

1. Fetching is the only irreplaceable step. The Sellerboard report is a rolling
   7-day window, so a day missed for 7 consecutive runs is gone for good. Raw
   bytes on disk mean a parsing bug costs a re-parse, not lost data.
2. Restatements stay visible. Amazon revises figures for 48-72 hours; keeping
   every snapshot is what makes "why did last Tuesday's revenue change?"
   answerable instead of a mystery.

Snapshots are tiny (a few KB), so nothing is ever pruned.

Two backends, same interface: a local directory for development and tests, and
S3 for deployment. The pipeline does not know which it has.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path

# Sortable, filesystem-safe, and unambiguous about timezone.
_STAMP = "%Y%m%dT%H%M%SZ"
_STAMP_RE = re.compile(r"(\d{8}T\d{6}Z)")


def new_stamp() -> str:
    return datetime.now(timezone.utc).strftime(_STAMP)


def stamp_of(name: str) -> str:
    """Extract the timestamp from a snapshot path, for ordering."""
    match = _STAMP_RE.search(name)
    if not match:
        raise ValueError(f"not a snapshot path: {name!r}")
    return match.group(1)


class SnapshotStore(ABC):
    """Append-only store of raw report bytes."""

    @abstractmethod
    def put(self, report_id: str, stamp: str, data: bytes) -> str:
        """Store one snapshot; return its identifier."""

    @abstractmethod
    def list(self, report_id: str) -> list[str]:
        """All snapshot identifiers for a report, oldest first."""

    @abstractmethod
    def get(self, ident: str) -> bytes: ...

    def latest(self, report_id: str) -> str | None:
        found = self.list(report_id)
        return found[-1] if found else None


class LocalStore(SnapshotStore):
    """Filesystem backend. Use for development and tests."""

    def __init__(self, root: str | Path = "data/raw") -> None:
        self.root = Path(root)

    def _dir(self, report_id: str) -> Path:
        return self.root / report_id

    def put(self, report_id: str, stamp: str, data: bytes) -> str:
        directory = self._dir(report_id)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{stamp}.csv"
        if path.exists():
            raise FileExistsError(f"snapshot already exists, refusing to overwrite: {path}")
        path.write_bytes(data)
        return str(path)

    def list(self, report_id: str) -> list[str]:
        directory = self._dir(report_id)
        if not directory.exists():
            return []
        return sorted((str(p) for p in directory.glob("*.csv")), key=stamp_of)

    def get(self, ident: str) -> bytes:
        return Path(ident).read_bytes()


class S3Store(SnapshotStore):
    """S3 backend. Keys are ``{prefix}/{report_id}/{stamp}.csv``."""

    def __init__(self, bucket: str, prefix: str = "raw", client: object | None = None) -> None:
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self._client = client

    @property
    def client(self):  # pragma: no cover - requires AWS
        if self._client is None:
            import boto3

            self._client = boto3.client("s3")
        return self._client

    def _key(self, report_id: str, stamp: str) -> str:
        return f"{self.prefix}/{report_id}/{stamp}.csv"

    def put(self, report_id: str, stamp: str, data: bytes) -> str:  # pragma: no cover
        key = self._key(report_id, stamp)
        # IfNoneMatch makes the write fail rather than clobber an existing
        # snapshot, preserving the append-only guarantee under retries.
        self.client.put_object(
            Bucket=self.bucket, Key=key, Body=data, ContentType="text/csv", IfNoneMatch="*"
        )
        return f"s3://{self.bucket}/{key}"

    def list(self, report_id: str) -> list[str]:  # pragma: no cover
        paginator = self.client.get_paginator("list_objects_v2")
        prefix = f"{self.prefix}/{report_id}/"
        keys: list[str] = []
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            keys.extend(obj["Key"] for obj in page.get("Contents", []))
        return sorted((f"s3://{self.bucket}/{k}" for k in keys), key=stamp_of)

    def get(self, ident: str) -> bytes:  # pragma: no cover
        key = ident.removeprefix(f"s3://{self.bucket}/")
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()


def from_env() -> SnapshotStore:
    """Pick a backend from the environment: S3 when a bucket is set, else local."""
    import os

    bucket = os.environ.get("AMZREPORT_S3_BUCKET", "").strip()
    if bucket:
        return S3Store(bucket, os.environ.get("AMZREPORT_S3_PREFIX", "raw"))
    return LocalStore(os.environ.get("AMZREPORT_LOCAL_ROOT", "data/raw"))
