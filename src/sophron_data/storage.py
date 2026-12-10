"""The store: untouched raw payloads plus append-only Parquet tables.

Layout under the store root (a local directory or an ``s3://`` / ``gs://`` prefix)::

    raw/<source>/<dataset>/<key>/<YYYYmmddTHHMMSSffffffZ>_<sha256[:12]>.<ext>[.gz]
    tables/<table>/part-<YYYYmmddTHHMMSSffffffZ>-<uuid>.parquet
    state/<name>.json
    runs/<YYYY-mm-dd>/<run id>.json

Raw payloads are stored once per distinct content: saving a payload identical to the latest one
for the same key returns the existing file. Table appends keep only rows whose content hash is
not already in the table, so re-running a collector never duplicates data, and a changed value
becomes a new version of the record. The store assumes a single writer at a time (the scheduled
jobs share one concurrency group).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import posixpath
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import fsspec
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as pads
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from sophron_data.config import Settings
from sophron_data.provenance import ROW_HASH_FIELD
from sophron_data.schemas import TableSpec, row_hashes

RAW_DIR = "raw"
TABLES_DIR = "tables"
STATE_DIR = "state"
RUNS_DIR = "runs"

_UNCOMPRESSED_EXTENSIONS = frozenset({"xlsx", "zip", "pdf", "gz", "png", "jpg", "jpeg"})
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._=-]+")


@dataclass(frozen=True, slots=True)
class RawObject:
    """A raw payload saved in the store."""

    path: str
    """Path relative to the store root; this is what rows carry in ``raw_ref``."""

    sha256: str
    size: int
    is_new: bool
    """False when the payload was identical to the latest one stored for the same key."""


@dataclass(frozen=True, slots=True)
class AppendResult:
    table: str
    written: int
    skipped: int
    path: str | None = None


class Store:
    """Raw files and Parquet tables under one root, on any fsspec filesystem."""

    def __init__(self, root: str, storage_options: Mapping[str, Any] | None = None) -> None:
        self.url = root
        fs, path = fsspec.core.url_to_fs(root, **dict(storage_options or {}))
        self.fs: fsspec.AbstractFileSystem = fs
        self.root: str = path.rstrip("/")
        self.is_local = "file" in _protocols(fs)
        self._arrow_fs: pafs.FileSystem = (
            pafs.LocalFileSystem() if self.is_local else pafs.PyFileSystem(pafs.FSSpecHandler(fs))
        )
        self._hash_cache: dict[str, set[str]] = {}

    @classmethod
    def from_settings(cls, settings: Settings) -> Store:
        return cls(settings.storage.root, settings.storage.options)

    def __repr__(self) -> str:
        return f"Store({self.url!r})"

    # ------------------------------------------------------------------ paths
    def path(self, *parts: str) -> str:
        return posixpath.join(self.root, *parts)

    def relative(self, path: str) -> str:
        prefix = self.root + "/"
        return path[len(prefix) :] if path.startswith(prefix) else path

    # ------------------------------------------------------------- raw files
    def save_raw(
        self,
        *,
        source: str,
        dataset: str,
        key: str,
        payload: bytes,
        extension: str,
        retrieved_at: datetime,
    ) -> RawObject:
        """Save a raw payload unless it is identical to the latest one for the same key."""
        sha = hashlib.sha256(payload).hexdigest()
        directory = self.path(RAW_DIR, _safe(source), _safe(dataset), _safe(key))
        latest = self._latest_file(directory)
        if latest is not None and f"_{sha[:12]}." in posixpath.basename(latest):
            return RawObject(self.relative(latest), sha, len(payload), is_new=False)

        extension = extension.lstrip(".").lower()
        compress = extension not in _UNCOMPRESSED_EXTENSIONS
        stamp = retrieved_at.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        name = f"{stamp}_{sha[:12]}.{extension}" + (".gz" if compress else "")
        path = posixpath.join(directory, name)
        self.fs.makedirs(directory, exist_ok=True)
        data = gzip.compress(payload, mtime=0) if compress else payload
        with self.fs.open(path, "wb") as handle:
            handle.write(data)
        return RawObject(self.relative(path), sha, len(payload), is_new=True)

    def read_raw(self, ref: str) -> bytes:
        """Read a raw payload by its ``raw_ref`` (decompressing ``.gz`` files)."""
        with self.fs.open(self.path(ref), "rb") as handle:
            data: bytes = handle.read()
        return gzip.decompress(data) if ref.endswith(".gz") else data

    def raw_files(self, source: str, dataset: str, key: str) -> list[str]:
        """Raw payloads saved for one key, oldest first, as store-relative paths."""
        directory = self.path(RAW_DIR, _safe(source), _safe(dataset), _safe(key))
        return [self.relative(p) for p in self._list_files(directory)]

    def _latest_file(self, directory: str) -> str | None:
        files = self._list_files(directory)
        return files[-1] if files else None

    def _list_files(self, directory: str) -> list[str]:
        if not self.fs.exists(directory):
            return []
        entries = self.fs.ls(directory, detail=True)
        return sorted(e["name"] for e in entries if e.get("type") == "file")

    # ----------------------------------------------------------------- tables
    def table_files(self, table: str) -> list[str]:
        files = self._list_files(self.path(TABLES_DIR, table))
        return [f for f in files if f.endswith(".parquet")]

    def dataset(self, spec: TableSpec) -> pads.Dataset | None:
        """All versions of a table as a lazy Arrow dataset, or None if nothing was written."""
        files = self.table_files(spec.name)
        if not files:
            return None
        return pads.dataset(
            files, schema=spec.arrow_schema, format="parquet", filesystem=self._arrow_fs
        )

    def read(
        self,
        spec: TableSpec,
        columns: Sequence[str] | None = None,
        filter: pc.Expression | None = None,
    ) -> pd.DataFrame:
        """Read every version of a table (optionally a subset of columns or rows)."""
        dataset = self.dataset(spec)
        table = (
            spec.empty_table()
            if dataset is None
            else dataset.to_table(columns=list(columns) if columns else None, filter=filter)
        )
        if dataset is None and columns:
            table = table.select(list(columns))
        frame: pd.DataFrame = table.to_pandas()
        return frame

    def read_latest(
        self,
        spec: TableSpec,
        columns: Sequence[str] | None = None,
        filter: pc.Expression | None = None,
    ) -> pd.DataFrame:
        """The newest version of each record (latest ``retrieved_at``, then ``published_at``)."""
        wanted = list(columns) if columns else spec.column_names
        needed = list(dict.fromkeys([*wanted, *spec.key, "retrieved_at", "published_at"]))
        frame = self.read(spec, columns=needed, filter=filter)
        if not frame.empty:
            frame = frame.sort_values(["retrieved_at", "published_at"], kind="stable")
            frame = frame.drop_duplicates(subset=list(spec.key), keep="last")
            frame = frame.sort_values(list(spec.key), kind="stable").reset_index(drop=True)
        return frame[wanted]

    def append(self, spec: TableSpec, frame: pd.DataFrame) -> AppendResult:
        """Append rows that are not already in the table (by content hash)."""
        if len(frame) == 0:  # nothing to validate or write, whatever its columns
            return AppendResult(spec.name, 0, 0)
        table = spec.conform(frame)
        hashes = row_hashes(table, spec.hash_columns)
        table = table.append_column(ROW_HASH_FIELD, hashes)

        known = self._existing_hashes(spec)
        keep: list[bool] = []
        batch_seen: set[str] = set()
        for row_hash in hashes.to_pylist():
            is_new = row_hash not in known and row_hash not in batch_seen
            keep.append(is_new)
            batch_seen.add(row_hash)
        new_rows = table.filter(pa.array(keep, type=pa.bool_()))
        skipped = table.num_rows - new_rows.num_rows
        if new_rows.num_rows == 0:
            return AppendResult(spec.name, 0, skipped)

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        directory = self.path(TABLES_DIR, spec.name)
        path = posixpath.join(directory, f"part-{stamp}-{uuid.uuid4().hex[:8]}.parquet")
        self.fs.makedirs(directory, exist_ok=True)
        with self.fs.open(path, "wb") as handle:
            pq.write_table(new_rows, handle, compression="zstd")
        known.update(new_rows.column(ROW_HASH_FIELD.name).to_pylist())
        return AppendResult(spec.name, new_rows.num_rows, skipped, self.relative(path))

    def _existing_hashes(self, spec: TableSpec) -> set[str]:
        if spec.name not in self._hash_cache:
            dataset = self.dataset(spec)
            hashes: set[str] = set()
            if dataset is not None:
                column = dataset.to_table(columns=[ROW_HASH_FIELD.name]).column(0)
                hashes = set(column.to_pylist())
            self._hash_cache[spec.name] = hashes
        return self._hash_cache[spec.name]

    def compact(self, spec: TableSpec) -> int:
        """Rewrite a table into a single file. Returns the number of files replaced."""
        files = self.table_files(spec.name)
        if len(files) <= 1:
            return 0
        dataset = self.dataset(spec)
        assert dataset is not None
        table = dataset.to_table()
        seen: set[str] = set()
        first_occurrence: list[bool] = []
        for value in table.column(ROW_HASH_FIELD.name).to_pylist():
            first_occurrence.append(value not in seen)
            seen.add(value)
        table = table.filter(pa.array(first_occurrence, type=pa.bool_()))
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        path = self.path(TABLES_DIR, spec.name, f"part-{stamp}-compacted.parquet")
        with self.fs.open(path, "wb") as handle:
            pq.write_table(table, handle, compression="zstd")
        for old in files:
            self.fs.rm(old)
        self._hash_cache.pop(spec.name, None)
        return len(files)

    def count_rows(self, spec: TableSpec) -> int:
        dataset = self.dataset(spec)
        return 0 if dataset is None else int(dataset.count_rows())

    # ------------------------------------------------------- small JSON files
    def write_json(self, relpath: str, payload: Any) -> str:
        path = self.path(relpath)
        self.fs.makedirs(posixpath.dirname(path), exist_ok=True)
        with self.fs.open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, default=str)
        return relpath

    def read_json(self, relpath: str) -> Any | None:
        path = self.path(relpath)
        if not self.fs.exists(path):
            return None
        with self.fs.open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)


def _safe(segment: str) -> str:
    cleaned = _UNSAFE_CHARS.sub("_", segment).strip("._")
    return cleaned or "_"


def _protocols(fs: fsspec.AbstractFileSystem) -> tuple[str, ...]:
    protocol = fs.protocol
    return (protocol,) if isinstance(protocol, str) else tuple(protocol)
