"""Public facade for dispatch-order lifecycle state and rollback adjudication storage."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from ..core.apron_journal import ApronRuleError, ApronSqliteStore
from ..apron_rag_receipt.contracts import ApronDispatchReceipt
from .contracts import (
    OrderDisposition,
    OrderLifecycleRecord,
    OrderStage,
    STAGE_RANK,
    TERMINAL_STAGES,
)
from .order_archive import (
    ORDER_DDL,
    fetch_adjudication_log,
    fetch_order_by_ref,
    fetch_orders,
    insert_adjudication_log,
    insert_order,
    update_order_state,
)


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class OrderLifecycleService:
    """Tracks issued apron orders through disposition progress and rollback rulings."""

    def __init__(self, db_path: str | Path) -> None:
        self._store = ApronSqliteStore(db_path)
        self._store.execute_script(ORDER_DDL)

    def register_order(
        self,
        receipt: ApronDispatchReceipt,
        seq_no: int,
        *,
        badge_level: int,
        adhoc_items: Sequence[dict[str, Any]] = (),
        scope_zones: Sequence[str] = (),
        notam_ids: Sequence[str] = (),
    ) -> OrderLifecycleRecord:
        """Register a freshly issued receipt as an ``ISSUED`` order."""
        now = _now_utc_iso()
        order_id = f"ORD-{int(seq_no):08d}"
        events = (
            {
                "stage": OrderStage.ISSUED.value,
                "at_utc": now,
                "actor": receipt.operator_role,
                "note": f"处置答复单 {receipt.receipt_id} 已出单（epoch={receipt.epoch}）",
                "epoch": receipt.epoch,
            },
        )
        record = {
            "order_id": order_id,
            "receipt_id": receipt.receipt_id,
            "dispatch_id": receipt.dispatch_id,
            "seq_no": int(seq_no),
            "operator_role": receipt.operator_role,
            "badge_level": int(badge_level),
            "stage": OrderStage.ISSUED.value,
            "held": bool(receipt.held),
            "verdict_code": receipt.verdict_code,
            "pinned_epoch": receipt.epoch,
            "pinned_hash": receipt.policy_hash,
            "current_epoch": receipt.epoch,
            "as_of_utc": receipt.as_of_utc,
            "scope_zones": tuple(dict.fromkeys(z.upper().strip() for z in scope_zones if str(z).strip())),
            "notam_ids": tuple(dict.fromkeys(str(n) for n in notam_ids if str(n).strip())),
            "adhoc_items": tuple(dict(adhoc_items) if isinstance(adhoc_items, dict) else list(adhoc_items or ())),
            "disposition": OrderDisposition.ACTIVE.value,
            "block_reasons": (),
            "events": events,
            "created_utc": now,
            "updated_utc": now,
        }
        insert_order(self._store, record)
        return self.get_order(order_id)  # type: ignore[return-value]

    def get_order(self, ref: str | int) -> OrderLifecycleRecord | None:
        """Resolve an order by order_id / receipt_id / seq_no / dispatch_id."""
        row = fetch_order_by_ref(self._store, ref)
        return OrderLifecycleRecord(**row) if row is not None else None

    def require_order(self, ref: str | int) -> OrderLifecycleRecord:
        rec = self.get_order(ref)
        if rec is None:
            raise ApronRuleError("ORDER_NOT_FOUND", f"no dispatch order matches ref {ref!r}")
        return rec

    def list_orders(
        self,
        limit: int = 50,
        stage: str | None = None,
        dispatch_id: str | None = None,
        receipt_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List lifecycle records as JSON-safe dicts."""
        return fetch_orders(
            self._store,
            limit=limit,
            stage=stage,
            dispatch_id=dispatch_id,
            receipt_id=receipt_id,
        )

    def advance_stage(
        self,
        ref: str | int,
        stage: str,
        *,
        actor: str = "dispatcher",
        note: str = "",
        epoch: int | None = None,
    ) -> OrderLifecycleRecord:
        """Advance an order along ISSUED -> PRECHECKED -> RELEASED -> EXECUTED.

        Terminal stages (EXECUTED / HALTED) cannot be moved forward; a
        rollback-halted order can never be released again.
        """
        rec = self.require_order(ref)
        target = str(stage).upper().strip()
        if target not in STAGE_RANK:
            raise ValueError(f"unknown order stage '{stage}'")
        if rec.stage == OrderStage.HALTED.value:
            raise ApronRuleError(
                "ORDER_HALTED_AFTER_ROLLBACK",
                f"order {rec.order_id} was halted by policy rollback and cannot advance to {target}",
            )
        if rec.stage == OrderStage.EXECUTED.value:
            raise ApronRuleError(
                "ORDER_EXECUTED_HISTORICAL",
                f"order {rec.order_id} is already executed and preserved as history",
            )
        if STAGE_RANK[target] < STAGE_RANK[rec.stage]:
            raise ApronRuleError(
                "ORDER_STAGE_REGRESSION",
                f"order {rec.order_id} stage {rec.stage} cannot regress to {target}",
            )

        now = _now_utc_iso()
        events = list(rec.events)
        events.append(
            {
                "stage": target,
                "at_utc": now,
                "actor": actor,
                "note": note or f"处置进展推进至 {target}",
                "epoch": epoch,
            }
        )
        disposition = (
            OrderDisposition.HISTORICAL_PRESERVED.value
            if target == OrderStage.EXECUTED.value
            else rec.disposition
        )
        update_order_state(
            self._store,
            rec.order_id,
            stage=target,
            disposition=disposition,
            current_epoch=epoch if epoch is not None else rec.current_epoch,
            block_reasons=rec.block_reasons,
            events=events,
            updated_utc=now,
        )
        return self.require_order(rec.order_id)

    def apply_adjudication(
        self,
        rec: OrderLifecycleRecord,
        *,
        decision: str,
        reason_codes: Sequence[str],
        epoch: int,
        note: str,
        halt: bool,
    ) -> OrderLifecycleRecord:
        """Persist a rollback-adjudication decision onto one order."""
        now = _now_utc_iso()
        events = list(rec.events)
        events.append(
            {
                "stage": OrderStage.HALTED.value if halt else rec.stage,
                "at_utc": now,
                "actor": "rollback-adjudicator",
                "note": note,
                "epoch": epoch,
                "decision": decision,
                "reason_codes": list(reason_codes),
            }
        )
        stage = OrderStage.HALTED.value if halt else rec.stage
        block_reasons = tuple(dict.fromkeys([*rec.block_reasons, *reason_codes])) if halt else rec.block_reasons
        update_order_state(
            self._store,
            rec.order_id,
            stage=stage,
            disposition=decision,
            current_epoch=epoch,
            block_reasons=block_reasons,
            events=events,
            updated_utc=now,
        )
        return self.require_order(rec.order_id)

    def save_adjudication_log(self, payload: dict[str, Any]) -> int:
        """Persist an aggregate rollback adjudication batch."""
        return insert_adjudication_log(self._store, payload)

    def list_adjudications(self, limit: int = 20) -> list[dict[str, Any]]:
        """List persisted rollback adjudication batches."""
        return fetch_adjudication_log(self._store, limit=limit)

    def close(self) -> None:
        """Close the underlying SQLite store."""
        self._store.close()


# Re-exported for callers that want stage constants without importing contracts.
__all__ = [
    "OrderLifecycleService",
    "OrderLifecycleRecord",
    "OrderStage",
    "OrderDisposition",
    "TERMINAL_STAGES",
]
