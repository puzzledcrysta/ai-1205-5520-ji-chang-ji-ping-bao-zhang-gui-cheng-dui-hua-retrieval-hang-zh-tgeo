"""Data contracts for versioned NOTAM & terminal-scope rule registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RegistrySnapshot:
    """Active airfield policy epoch stored in SQLite WAL."""

    epoch: int
    airfield_code: str
    policy_hash: str
    operator: str
    committed_utc: str
    reason: str
    terminal_acl: tuple[dict[str, Any], ...]
    notam_patches: dict[str, dict[str, Any]] = field(default_factory=dict)
    scoring_cfg: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RegistryMutation:
    """Optimistic-lock mutation request for NOTAM or terminal ACL policy."""

    expected_epoch: int
    operator: str
    reason: str
    terminal_acl: list[dict[str, Any]] | None = None
    notam_patches: dict[str, dict[str, Any]] | None = None
    scoring_cfg: dict[str, Any] | None = None
    #: Optional content fence: when set, commit also requires the live
    #: policy_hash to equal this value (rejects late old-version submissions).
    base_policy_hash: str | None = None


@dataclass(frozen=True)
class RegistryLogRow:
    """Historical epoch metadata row."""

    epoch: int
    airfield_code: str
    policy_hash: str
    operator: str
    committed_utc: str
    reason: str
    is_current: bool
