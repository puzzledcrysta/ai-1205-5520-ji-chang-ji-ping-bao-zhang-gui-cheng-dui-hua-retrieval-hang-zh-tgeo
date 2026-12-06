"""Contracts for apron dispatch RAG disposition receipts and WAL archive."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class NotamClauseProof:
    """Span-verified NOTAM excerpt in an apron disposition receipt."""

    notam_id: str
    char_lo: int
    char_hi: int
    raw_clause: str
    calibrated_prob: float


@dataclass(frozen=True)
class ApronDispatchReceipt:
    """Traceable apron disposition answer sheet persisted to SQLite WAL."""

    receipt_id: str
    dispatch_id: str
    operator_role: str
    as_of_utc: str
    epoch: int
    policy_hash: str
    standalone_query: str
    facilities: tuple[str, ...]
    hazard_tags: tuple[str, ...]
    permitted_notams: int
    isolated_notams: dict[str, str]
    acl_conflicts: tuple[str, ...]
    active_notams: int
    dropped_notams: dict[str, str]
    verdict_code: str
    held: bool
    confidence: float
    disposition_text: str
    proofs: tuple[NotamClauseProof, ...] = field(default_factory=tuple)
    cache_trace: dict[str, bool] = field(default_factory=dict)
    #: Signed temporary-authorization gate audit (accepted/withheld grants).
    authorization_audit: dict[str, Any] = field(default_factory=dict)
    #: Version pinning trace proving the issued sheet matches the live epoch.
    version_trace: dict[str, Any] = field(default_factory=dict)
