"""Data contracts for terminal-zone and ramp-scope ACL isolation."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class TerminalAclRule:
    """Single terminal/airside ACL rule."""

    policy_id: str
    directive: str  # GRANT | BLOCK
    role: str
    zone: str
    min_badge: int = 1


@dataclass(frozen=True)
class ApronOperatorCred:
    """Airside coordinator / ground handler identity and badge tier."""

    role: str
    badge_level: int
    adhoc_rules: tuple[TerminalAclRule, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ZoneAccessVerdict:
    """Isolation verdict for one terminal/airside zone."""

    zone: str
    granted: bool
    reason: str
    blocking_policies: tuple[str, ...]
    overridden_grants: tuple[str, ...]


@dataclass(frozen=True)
class RampIsolationOutput:
    """Pre-retrieval terminal-zone ACL isolation result over NOTAM bulletins."""

    policy_hash: str
    cache_reused: bool
    permitted_notam_ids: tuple[str, ...]
    isolated_notams: dict[str, str]
    zone_verdicts: dict[str, ZoneAccessVerdict]
    conflict_notes: tuple[str, ...]
