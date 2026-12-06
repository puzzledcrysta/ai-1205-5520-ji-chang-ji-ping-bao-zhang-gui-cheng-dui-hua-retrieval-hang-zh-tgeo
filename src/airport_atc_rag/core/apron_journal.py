"""Apron SQLite WAL store wrapper, StrEnum codes, and integer UTC seconds helpers."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator


class AclDirective(StrEnum):
    """Terminal-zone ACL rule directive."""

    GRANT = "GRANT"
    BLOCK = "BLOCK"


class NotamStatus(StrEnum):
    """NOTAM bulletin lifecycle status."""

    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    PENDING = "PENDING"


class VerdictKind(StrEnum):
    """Final dispatch disposition outcome code."""

    VERIFIED_DISPATCH = "VERIFIED_DISPATCH"
    TERMINAL_ACL_BLOCKED = "TERMINAL_ACL_BLOCKED"
    NO_ACTIVE_NOTAM = "NO_ACTIVE_NOTAM"
    HOLD_DISPATCH_OOD = "HOLD_DISPATCH_OOD"
    HOLD_DISPATCH_LOW_EVIDENCE = "HOLD_DISPATCH_LOW_EVIDENCE"


class ApronRuleError(Exception):
    """Structured exception for airport apron RAG rules."""

    def __init__(self, err_code: str, detail: str) -> None:
        self.err_code = err_code
        self.detail = detail
        super().__init__(f"{err_code} :: {detail}")


class EpochLockConflict(ApronRuleError):
    """Raised when optimistic epoch check fails on registry commit."""

    def __init__(self, expected_epoch: int, live_epoch: int) -> None:
        super().__init__(
            "EPOCH_LOCK_CONFLICT",
            f"caller expected epoch {expected_epoch}, live registry epoch is {live_epoch}",
        )
        self.expected_epoch = expected_epoch
        self.live_epoch = live_epoch


class StalePolicyVersion(ApronRuleError):
    """Raised when a late write carries an outdated policy_hash fence."""

    def __init__(self, expected_hash: str, live_hash: str) -> None:
        super().__init__(
            "STALE_POLICY_VERSION",
            f"caller base policy_hash {expected_hash[:12]} is no longer live ({live_hash[:12]})",
        )
        self.expected_hash = expected_hash
        self.live_hash = live_hash


class NotamWindowOverlapError(ApronRuleError):
    """Raised on overlapping active NOTAM windows for the same airfield facility."""

    def __init__(self, facility_id: str, serial_a: int, serial_b: int) -> None:
        super().__init__(
            "NOTAM_WINDOW_OVERLAP",
            f"facility {facility_id} has overlapping ACTIVE NOTAM serials {serial_a} and {serial_b}",
        )
        self.facility_id = facility_id
        self.serial_a = serial_a
        self.serial_b = serial_b


class TimezoneMissingError(ApronRuleError):
    """Raised when timestamp string has no UTC offset."""


class ApronSqliteStore:
    """Thread-safe WAL SQLite store helper for airport_atc_rag."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")

    @contextlib.contextmanager
    def exclusive_tx(self) -> Iterator[sqlite3.Connection]:
        """Acquire thread lock and BEGIN IMMEDIATE WAL transaction."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    def execute_script(self, ddl: str) -> None:
        """Run DDL statements under store lock."""
        with self._lock:
            self.conn.executescript(ddl)

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        """Run read query under store lock."""
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        """Run single-row read query under store lock."""
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def close(self) -> None:
        """Close SQLite connection."""
        with self._lock:
            self.conn.close()


def compute_sha256_tree(obj: Any) -> str:
    """Deterministic SHA-256 over canonical UTF-8 JSON representation."""
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def persist_json_atomic(path: str | Path, obj: Any) -> str:
    """Atomically replace target JSON manifest and return SHA-256 digest."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.with_name(f".{dest.name}.{os.getpid()}.stage")
    content = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    with open(staging, "w", encoding="utf-8") as fp:
        fp.write(content)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(staging, dest)
    return compute_sha256_tree(obj)


def utc_iso_to_seconds(ts_raw: str) -> int:
    """Parse timezone-aware ISO-8601 string into integer UTC epoch seconds."""
    text = ts_raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise TimezoneMissingError("TIMEZONE_REQUIRED", f"timestamp '{ts_raw}' missing timezone offset")
    return int(dt.astimezone(timezone.utc).timestamp())


def load_json_asset(asset_path: str | Path) -> Any:
    """Load JSON config or sample file with structured error reporting."""
    p = Path(asset_path)
    if not p.is_file():
        raise ApronRuleError("ASSET_NOT_FOUND", f"missing JSON asset: {p}")
    with open(p, "r", encoding="utf-8") as fp:
        return json.load(fp)
