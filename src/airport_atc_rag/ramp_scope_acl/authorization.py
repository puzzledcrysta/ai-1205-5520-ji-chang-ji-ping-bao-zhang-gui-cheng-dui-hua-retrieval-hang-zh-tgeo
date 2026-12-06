"""Shared operator credential normalization and signed temporary-authorization gate.

The passage pre-check entry (``POST /api/apron/acl`` / ``/api/apron/precheck``)
and the formal dispatch answer (``AirportAtcRagSystem.handle_dispatch``) both
build ``ApronOperatorCred`` through :func:`build_operator_credential`, so the
same 岗位 (role) and 授权 (authorization) always reach the same
``BLOCK > GRANT > DEFAULT_TERMINAL_ISOLATED`` verdict.

A *temporary* (ad-hoc) GRANT targeting the sensitive tower operation zone
(``TOWER-OPS`` / 塔台运行区) or the aviation fuel farm (``FUEL-FARM`` / 航油区)
is only effective when it carries a valid 签批 (sign-off).  An unsigned or
expired temporary grant is withheld from the decision and audited; it can
never relax the default isolation of those two zones.  Registry BLOCK rules
still override every GRANT (including a signed one) per INV-01.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from ..core.apron_journal import utc_iso_to_seconds
from .contracts import ApronOperatorCred, TerminalAclRule

#: Zones whose default isolation may never be relaxed by an unsigned temp grant.
PROTECTED_TOWER_OPS = "TOWER-OPS"
PROTECTED_FUEL_FARM = "FUEL-FARM"
DEFAULT_PROTECTED_ZONES: tuple[str, ...] = (PROTECTED_TOWER_OPS, PROTECTED_FUEL_FARM)

#: Chinese zone labels accepted by the pre-check / dispatch payloads.
DEFAULT_ZONE_ALIASES: dict[str, str] = {
    "塔台运行区": PROTECTED_TOWER_OPS,
    "塔台操作区": PROTECTED_TOWER_OPS,
    "塔台管制区": PROTECTED_TOWER_OPS,
    "塔台区": PROTECTED_TOWER_OPS,
    "塔台": PROTECTED_TOWER_OPS,
    "跑道塔台": PROTECTED_TOWER_OPS,
    "航油区": PROTECTED_FUEL_FARM,
    "航油库区": PROTECTED_FUEL_FARM,
    "航油站": PROTECTED_FUEL_FARM,
    "航油": PROTECTED_FUEL_FARM,
    "油区": PROTECTED_FUEL_FARM,
    "航空油区": PROTECTED_FUEL_FARM,
}

#: Audit / reason codes emitted by the sign-off gate.
CODE_SIGNED_GRANT = "SIGNED_TEMP_GRANT"
CODE_UNSIGNED_PROTECTED = "UNSIGNED_TEMP_GRANT_PROTECTED_ZONE"
CODE_EXPIRED_PROTECTED = "TEMP_AUTHORIZATION_EXPIRED"
CODE_GRANT_ACCEPTED = "TEMP_GRANT_ACCEPTED"


@dataclass(frozen=True)
class CredentialBuild:
    """Normalized credential plus a full authorization audit trail."""

    cred: ApronOperatorCred
    accepted_rules: tuple[TerminalAclRule, ...]
    rejected_grants: tuple[dict[str, Any], ...]
    signoff_records: tuple[dict[str, Any], ...]
    protected_zones: tuple[str, ...] = DEFAULT_PROTECTED_ZONES

    def audit_dict(self) -> dict[str, Any]:
        """JSON-serializable audit block embedded in receipts / precheck replies."""
        return {
            "protected_zones": list(self.protected_zones),
            "accepted": [
                {
                    "policy_id": r.policy_id,
                    "directive": r.directive,
                    "role": r.role,
                    "zone": r.zone,
                    "min_badge": r.min_badge,
                }
                for r in self.accepted_rules
                if r.directive == "GRANT"
            ],
            "rejected": [dict(item) for item in self.rejected_grants],
            "signoffs": [dict(item) for item in self.signoff_records],
        }

    def rejected_for_zone(self, zone: str) -> tuple[dict[str, Any], ...]:
        z = zone.upper().strip()
        return tuple(item for item in self.rejected_grants if str(item.get("zone", "")).upper() == z)


def normalize_zone_name(zone: str, aliases: dict[str, str] | None = None) -> str:
    """Canonicalize a zone identifier or Chinese label to an upper-case zone code."""
    raw = str(zone or "*").strip()
    merged: dict[str, str] = dict(DEFAULT_ZONE_ALIASES)
    if aliases:
        merged.update({str(k): str(v) for k, v in aliases.items()})
    if raw in merged:
        return merged[raw].upper().strip()
    low_map = {k.lower(): v for k, v in merged.items()}
    if raw.lower() in low_map:
        return low_map[raw.lower()].upper().strip()
    return raw.upper().strip()


def _truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "yes", "y", "signed", "approved", "是", "已签批"}


def _extract_signoff(item: dict[str, Any]) -> dict[str, Any]:
    """Pull sign-off fields from flat or nested ``signoff``/``approval`` payloads."""
    nested = None
    for key in ("signoff", "sign_off", "approval", "authorization", "authz", "签批", "审批"):
        candidate = item.get(key)
        if isinstance(candidate, dict):
            nested = candidate
            break

    source = nested if nested is not None else item

    def pick(*keys: str) -> Any:
        for key in keys:
            if key in source and source[key] is not None:
                return source[key]
        if nested is not None:
            for key in keys:
                if key in item and item[key] is not None:
                    return item[key]
        return None

    signed_flag = pick(
        "signed", "is_signed", "signed_off", "signedoff", "approved", "is_approved",
        "signoff", "authorized", "is_authorized", "签批", "已签批",
    )
    approver = pick(
        "approved_by", "approver", "signer", "signed_by", "signer_name",
        "approved_by_name", "authorizer", "authorized_by", "签批人", "批准人", "审批人",
    )
    approval_id = pick(
        "approval_id", "authorization_id", "authz_id", "signoff_id", "sign_id",
        "permit_id", "ticket_id", "work_order", "auth_ref", "authorization_ref",
        "order_no", "批单号", "签批号", "审批单号", "id",
    )
    valid_until = pick(
        "valid_until",
        "valid_until_utc",
        "expires_utc",
        "expire_utc",
        "expiry_utc",
        "valid_to",
        "有效期至",
    )
    return {
        "signed_flag": _truthy_flag(signed_flag),
        "approver": str(approver).strip() if approver is not None and str(approver).strip() else "",
        "approval_id": str(approval_id).strip() if approval_id is not None and str(approval_id).strip() else "",
        "valid_until_raw": str(valid_until).strip() if valid_until is not None and str(valid_until).strip() else "",
    }


def _signoff_valid(signoff: dict[str, Any], as_of_sec: int | None) -> tuple[bool, str]:
    """Return whether a sign-off is present and, when a window is given, unexpired.

    Any credible 签批 artifact counts: an explicit signed/approved flag, a named
    approver, or an approval/authorization record id.  Payloads carrying none
    of these (the common ``{"directive": "GRANT", "zone": ...}`` temp grant)
    are rejected for the protected sensitive zones.
    """
    has_signoff = signoff["signed_flag"] or bool(signoff["approver"]) or bool(signoff["approval_id"])
    if not has_signoff:
        return False, CODE_UNSIGNED_PROTECTED
    if signoff["valid_until_raw"]:
        try:
            expire_sec = utc_iso_to_seconds(signoff["valid_until_raw"])
        except Exception:  # noqa: BLE001 - malformed window must not fake a denial
            expire_sec = None
        if expire_sec is not None and as_of_sec is not None and as_of_sec >= expire_sec:
            return False, CODE_EXPIRED_PROTECTED
    return True, CODE_SIGNED_GRANT


def build_operator_credential(
    role: str,
    badge_level: int,
    adhoc_acl: Sequence[dict[str, Any] | TerminalAclRule] = (),
    as_of_utc: str | None = None,
    zone_aliases: dict[str, str] | None = None,
    protected_zones: Sequence[str] = DEFAULT_PROTECTED_ZONES,
) -> CredentialBuild:
    """Normalize identity + per-request temporary rules behind the sign-off gate.

    The returned ``cred.adhoc_rules`` contains exactly the ad-hoc rules that may
    participate in the BLOCK-first decision.  Withheld protected-zone grants are
    reported in ``rejected_grants`` for audit and for the pre-check reply.
    """
    r_role = str(role or "GROUND-HANDLER").upper().strip()
    try:
        badge = int(badge_level)
    except (TypeError, ValueError):
        badge = 0

    protected = tuple(z.upper().strip() for z in protected_zones if str(z).strip())
    protected_set = set(protected)

    as_of_sec: int | None = None
    if as_of_utc:
        try:
            as_of_sec = utc_iso_to_seconds(as_of_utc)
        except Exception:  # noqa: BLE001 - callers pass validated dispatch timestamps
            as_of_sec = None

    effective: list[TerminalAclRule] = []
    accepted_rules: list[TerminalAclRule] = []
    rejected_rules: list[TerminalAclRule] = []
    rejected: list[dict[str, Any]] = []
    signoff_records: list[dict[str, Any]] = []

    for idx, item in enumerate(adhoc_acl or ()):
        if isinstance(item, TerminalAclRule):
            rule = item
            raw: dict[str, Any] = {
                "policy_id": rule.policy_id,
                "directive": rule.directive,
                "role": rule.role,
                "zone": rule.zone,
                "min_badge": rule.min_badge,
            }
        else:
            raw = dict(item)
            rule = TerminalAclRule(
                policy_id=str(raw.get("policy_id", f"ADHOC-{idx}")),
                directive=str(raw.get("directive", "BLOCK")).upper().strip(),
                role=str(raw.get("role", r_role)).upper().strip(),
                zone=normalize_zone_name(raw.get("zone", "*"), zone_aliases),
                min_badge=int(raw.get("min_badge", 1) or 1),
            )

        # BLOCK / unknown directives only tighten access and never need sign-off.
        if rule.directive != "GRANT":
            effective.append(rule)
            accepted_rules.append(rule)
            continue

        zone_canon = normalize_zone_name(rule.zone, zone_aliases)
        rule = TerminalAclRule(
            policy_id=rule.policy_id,
            directive=rule.directive,
            role=rule.role,
            zone=zone_canon,
            min_badge=rule.min_badge,
        )

        if zone_canon not in protected_set:
            effective.append(rule)
            accepted_rules.append(rule)
            signoff_records.append(
                {
                    "policy_id": rule.policy_id,
                    "zone": zone_canon,
                    "status": CODE_GRANT_ACCEPTED,
                    "signoff_required": False,
                }
            )
            continue

        signoff = _extract_signoff(raw)
        valid, code = _signoff_valid(signoff, as_of_sec)
        signoff_records.append(
            {
                "policy_id": rule.policy_id,
                "zone": zone_canon,
                "status": code,
                "signoff_required": True,
                "approver": signoff["approver"],
                "approval_id": signoff["approval_id"],
                "valid_until_utc": signoff["valid_until_raw"],
            }
        )
        if valid:
            # Stamp provenance so the decision core's defense-in-depth gate
            # recognizes this ad-hoc grant as duly signed.
            rule = TerminalAclRule(
                policy_id=rule.policy_id,
                directive=rule.directive,
                role=rule.role,
                zone=rule.zone,
                min_badge=rule.min_badge,
                signed=True,
                approver=signoff["approver"],
                approval_id=signoff["approval_id"],
            )
            effective.append(rule)
            accepted_rules.append(rule)
        else:
            rejected_rules.append(rule)
            rejected.append(
                {
                    "policy_id": rule.policy_id,
                    "directive": "GRANT",
                    "role": rule.role,
                    "zone": zone_canon,
                    "min_badge": rule.min_badge,
                    "reason": code,
                    "detail": (
                        f"临时授权对敏感分区 {zone_canon} 缺少有效签批，"
                        "不得放宽该分区的默认权限隔离"
                        if code == CODE_UNSIGNED_PROTECTED
                        else f"临时授权对敏感分区 {zone_canon} 的签批已超出有效期"
                    ),
                    "approver": signoff["approver"],
                    "approval_id": signoff["approval_id"],
                }
            )

    cred = ApronOperatorCred(
        role=r_role,
        badge_level=badge,
        adhoc_rules=tuple(effective),
        rejected_adhoc_rules=tuple(rejected_rules),
    )
    return CredentialBuild(
        cred=cred,
        accepted_rules=tuple(accepted_rules),
        rejected_grants=tuple(rejected),
        signoff_records=tuple(signoff_records),
        protected_zones=protected,
    )


__all__ = [
    "CODE_EXPIRED_PROTECTED",
    "CODE_GRANT_ACCEPTED",
    "CODE_SIGNED_GRANT",
    "CODE_UNSIGNED_PROTECTED",
    "DEFAULT_PROTECTED_ZONES",
    "DEFAULT_ZONE_ALIASES",
    "CredentialBuild",
    "build_operator_credential",
    "normalize_zone_name",
]
