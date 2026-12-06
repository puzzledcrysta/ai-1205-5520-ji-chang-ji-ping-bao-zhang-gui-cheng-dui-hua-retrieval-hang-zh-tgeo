"""Data contracts for NOTAM TTL effective window evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class NotamTtlDescriptor:
    """Lifecycle and UTC half-open window metadata for a NOTAM bulletin."""

    notam_id: str
    facility_id: str
    serial: int
    status: str  # ACTIVE | EXPIRED | CANCELLED | PENDING
    activate_utc: str
    expire_utc: str


@dataclass(frozen=True)
class NotamOverlapAlert:
    """Diagnostic when two ACTIVE NOTAM serials overlap for one facility."""

    facility_id: str
    serial_low: int
    serial_high: int
    overlap_start_sec: int
    overlap_end_sec: int


@dataclass(frozen=True)
class NotamTtlBatchResult:
    """Output from evaluating NOTAM TTL windows at dispatch timestamp."""

    policy_hash: str
    dispatch_sec: int
    cache_reused: bool
    active_notam_ids: tuple[str, ...]
    dropped_notams: dict[str, str]
    overlap_alerts: tuple[NotamOverlapAlert, ...] = field(default_factory=tuple)
