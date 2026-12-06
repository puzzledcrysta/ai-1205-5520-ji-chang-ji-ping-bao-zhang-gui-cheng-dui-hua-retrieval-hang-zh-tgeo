"""Contracts for dispatch-order lifecycle, rollback adjudication and continuation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class OrderStage(StrEnum):
    """Disposition progress of an issued apron dispatch order."""

    ISSUED = "ISSUED"          # 答复单已出（调度入口正式交付）
    PRECHECKED = "PRECHECKED"  # 通行预检已通过
    RELEASED = "RELEASED"      # 已放行/已通知进入分区
    EXECUTED = "EXECUTED"      # 保障作业已执行（记录固化为历史）
    HALTED = "HALTED"          # 回滚收回分区后被裁定停止继续放行


class OrderDisposition(StrEnum):
    """Adjudication outcome applied to an old order after a policy rotation."""

    ACTIVE = "ACTIVE"
    CONTINUABLE = "CONTINUABLE"                       # 处置进展未到执行且范围仍有效，可继续
    HISTORICAL_PRESERVED = "HISTORICAL_PRESERVED"     # 已执行：记录原样保住，留作历史
    BLOCKED_AFTER_ROLLBACK = "BLOCKED_AFTER_ROLLBACK"  # 未执行但分区/依据被收回：拦截并留档
    SUPERSEDED_HISTORY = "SUPERSEDED_HISTORY"         # 此前已被回滚裁定终止的旧单


class ContinuationCode(StrEnum):
    """Machine-readable continuation gate result codes."""

    ALLOWED = "CONTINUE_RELEASE_ALLOWED"
    ORDER_NOT_FOUND = "ORDER_NOT_FOUND"
    ORDER_HALTED = "ORDER_HALTED_AFTER_ROLLBACK"
    ORDER_EXECUTED = "ORDER_EXECUTED_RECORD_PRESERVED"
    ZONE_REVOKED = "ZONE_REVOKED_AFTER_ISSUE"
    NOTAM_INVALIDATED = "NOTAM_INVALIDATED_AFTER_ISSUE"
    BADGE_LEVEL_INSUFFICIENT = "BADGE_LEVEL_INSUFFICIENT"
    SIGN_OFF_REQUIRED = "UNSIGNED_TEMP_GRANT_PROTECTED_ZONE"


#: Forward stage rank; HALTED/EXECUTED are terminal for progression.
STAGE_RANK: dict[str, int] = {
    OrderStage.ISSUED.value: 0,
    OrderStage.PRECHECKED.value: 1,
    OrderStage.RELEASED.value: 2,
    OrderStage.EXECUTED.value: 3,
    OrderStage.HALTED.value: 99,
}

TERMINAL_STAGES = frozenset({OrderStage.EXECUTED.value, OrderStage.HALTED.value})


@dataclass(frozen=True)
class OrderLifecycleRecord:
    """Persistent lifecycle state of one archived dispatch receipt/order."""

    order_id: str
    receipt_id: str
    dispatch_id: str
    seq_no: int
    operator_role: str
    badge_level: int
    stage: str
    held: bool
    verdict_code: str
    pinned_epoch: int
    pinned_hash: str
    as_of_utc: str
    scope_zones: tuple[str, ...]
    notam_ids: tuple[str, ...]
    adhoc_items: tuple[dict[str, Any], ...]
    disposition: str = OrderDisposition.ACTIVE.value
    current_epoch: int | None = None
    block_reasons: tuple[str, ...] = ()
    events: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    created_utc: str = ""
    updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "receipt_id": self.receipt_id,
            "dispatch_id": self.dispatch_id,
            "seq_no": self.seq_no,
            "operator_role": self.operator_role,
            "badge_level": self.badge_level,
            "stage": self.stage,
            "held": self.held,
            "verdict_code": self.verdict_code,
            "pinned_epoch": self.pinned_epoch,
            "pinned_hash": self.pinned_hash,
            "current_epoch": self.current_epoch,
            "as_of_utc": self.as_of_utc,
            "scope_zones": list(self.scope_zones),
            "notam_ids": list(self.notam_ids),
            "adhoc_acl": list(self.adhoc_items),
            "disposition": self.disposition,
            "block_reasons": list(self.block_reasons),
            "events": list(self.events),
            "created_utc": self.created_utc,
            "updated_utc": self.updated_utc,
        }


@dataclass(frozen=True)
class OrderAdjudication:
    """Per-order verdict emitted by a rollback / policy-rotation sweep."""

    order_id: str
    receipt_id: str
    dispatch_id: str
    stage_at_adjudication: str
    decision: str
    revoked_zones: tuple[str, ...]
    invalidated_notams: tuple[str, ...]
    reason_codes: tuple[str, ...]
    receipt_preserved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "receipt_id": self.receipt_id,
            "dispatch_id": self.dispatch_id,
            "stage_at_adjudication": self.stage_at_adjudication,
            "decision": self.decision,
            "revoked_zones": list(self.revoked_zones),
            "invalidated_notams": list(self.invalidated_notams),
            "reason_codes": list(self.reason_codes),
            "receipt_preserved": self.receipt_preserved,
        }


@dataclass(frozen=True)
class RollbackAdjudication:
    """Aggregate result of adjudicating all old orders after a rollback."""

    from_epoch: int | None
    to_epoch: int
    from_hash: str
    to_hash: str
    revoked_zones: tuple[str, ...]
    invalidated_notams: tuple[str, ...]
    decisions: tuple[OrderAdjudication, ...]
    adjudicated_utc: str
    adj_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "adj_id": self.adj_id,
            "from_epoch": self.from_epoch,
            "to_epoch": self.to_epoch,
            "from_policy_hash": self.from_hash,
            "to_policy_hash": self.to_hash,
            "revoked_zones": list(self.revoked_zones),
            "invalidated_notams": list(self.invalidated_notams),
            "adjudicated_utc": self.adjudicated_utc,
            "decisions": [d.to_dict() for d in self.decisions],
            "counts": {
                "continuable": sum(
                    1 for d in self.decisions if d.decision == OrderDisposition.CONTINUABLE.value
                ),
                "historical_preserved": sum(
                    1 for d in self.decisions if d.decision == OrderDisposition.HISTORICAL_PRESERVED.value
                ),
                "blocked_after_rollback": sum(
                    1
                    for d in self.decisions
                    if d.decision in {OrderDisposition.BLOCKED_AFTER_ROLLBACK.value, OrderDisposition.SUPERSEDED_HISTORY.value}
                ),
            },
        }


@dataclass(frozen=True)
class ContinuationVerdict:
    """Live gate verdict for continuing an already-issued order."""

    order_id: str
    receipt_id: str
    dispatch_id: str
    stage: str
    allowed: bool
    code: str
    disposition: str
    current_epoch: int
    current_policy_hash: str
    zone_checks: tuple[dict[str, Any], ...]
    notam_checks: tuple[dict[str, Any], ...]
    reason_codes: tuple[str, ...]
    order: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "receipt_id": self.receipt_id,
            "dispatch_id": self.dispatch_id,
            "stage": self.stage,
            "allowed": self.allowed,
            "code": self.code,
            "disposition": self.disposition,
            "current_epoch": self.current_epoch,
            "current_policy_hash": self.current_policy_hash,
            "zone_checks": list(self.zone_checks),
            "notam_checks": list(self.notam_checks),
            "reason_codes": list(self.reason_codes),
            "order": self.order,
        }
