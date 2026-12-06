"""Terminal-zone BLOCK-first isolation policy evaluator."""

from __future__ import annotations

from typing import Sequence

from ..core.apron_journal import AclDirective
from .contracts import ApronOperatorCred, TerminalAclRule, ZoneAccessVerdict


def load_terminal_rules(raw_rows: Sequence[dict]) -> tuple[TerminalAclRule, ...]:
    """Validate and normalize terminal ACL rule dicts."""
    rules: list[TerminalAclRule] = []
    for idx, row in enumerate(raw_rows):
        raw_dir = str(row.get("directive", AclDirective.BLOCK)).upper().strip()
        if raw_dir not in {AclDirective.GRANT, AclDirective.BLOCK}:
            raise ValueError(f"invalid terminal ACL directive '{raw_dir}' at row {idx}")
        rules.append(
            TerminalAclRule(
                policy_id=str(row.get("policy_id", f"TP-{idx:03d}")),
                directive=raw_dir,
                role=str(row.get("role", "*")).upper().strip(),
                zone=str(row.get("zone", "*")).upper().strip(),
                min_badge=int(row.get("min_badge", 1)),
            )
        )
    return tuple(rules)


def decide_terminal_zone(
    zone: str,
    cred: ApronOperatorCred,
    policies: Sequence[TerminalAclRule],
) -> ZoneAccessVerdict:
    """Evaluate terminal-zone isolation with BLOCK overriding GRANT."""
    z_up = zone.upper().strip()
    r_up = cred.role.upper().strip()
    combined = list(policies) + list(cred.adhoc_rules)

    blocks: list[str] = []
    grants: list[str] = []
    badge_misses: list[str] = []

    for rule in combined:
        if rule.role not in {"*", r_up} or rule.zone not in {"*", z_up}:
            continue
        if rule.directive == AclDirective.BLOCK:
            blocks.append(rule.policy_id)
        elif cred.badge_level >= rule.min_badge:
            grants.append(rule.policy_id)
        else:
            badge_misses.append(rule.policy_id)

    blocks_sorted = tuple(sorted(set(blocks)))
    grants_sorted = tuple(sorted(set(grants)))
    badge_sorted = tuple(sorted(set(badge_misses)))

    if blocks_sorted:
        return ZoneAccessVerdict(
            zone=z_up,
            granted=False,
            reason="BLOCK_OVERRIDES_GRANT" if grants_sorted else "EXPLICIT_ZONE_BLOCK",
            blocking_policies=blocks_sorted,
            overridden_grants=grants_sorted,
        )

    if grants_sorted:
        return ZoneAccessVerdict(
            zone=z_up,
            granted=True,
            reason="TERMINAL_GRANTED",
            blocking_policies=(),
            overridden_grants=(),
        )

    if badge_sorted:
        return ZoneAccessVerdict(
            zone=z_up,
            granted=False,
            reason="BADGE_LEVEL_INSUFFICIENT",
            blocking_policies=(),
            overridden_grants=badge_sorted,
        )

    return ZoneAccessVerdict(
        zone=z_up,
        granted=False,
        reason="DEFAULT_TERMINAL_ISOLATED",
        blocking_policies=(),
        overridden_grants=(),
    )
