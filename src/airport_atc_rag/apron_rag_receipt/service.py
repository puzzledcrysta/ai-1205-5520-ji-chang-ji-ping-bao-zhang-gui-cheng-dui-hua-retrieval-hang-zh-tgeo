"""Public service facade for apron dispatch receipt compilation and archiving."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..airport_rule_registry.contracts import RegistrySnapshot
from ..apron_bm25_vec.contracts import ApronSearchOutput
from ..apron_intent_core.contracts import ResolvedApronIntent
from ..core.apron_journal import ApronSqliteStore
from ..notam_ttl_engine.contracts import NotamTtlBatchResult
from ..ramp_scope_acl.contracts import RampIsolationOutput
from ..runway_span_verify.contracts import RunwaySpanVerdict
from .contracts import ApronDispatchReceipt
from .receipt_archive import (
    RECEIPT_DDL,
    compile_dispatch_receipt,
    fetch_receipt_archive,
    receipt_as_dict,
    save_receipt_record,
)


class ApronRagReceiptService:
    """Compiles and persists traceable apron dispatch disposition receipts."""

    def __init__(self, db_path: str | Path) -> None:
        self._store = ApronSqliteStore(db_path)
        self._store.execute_script(RECEIPT_DDL)

    def compile_dispatch(
        self,
        role: str,
        as_of_utc: str,
        snap: RegistrySnapshot,
        intent: ResolvedApronIntent,
        acl_res: RampIsolationOutput,
        ttl_res: NotamTtlBatchResult,
        search_res: ApronSearchOutput,
        span_res: RunwaySpanVerdict,
        authorization_audit: dict[str, Any] | None = None,
        version_trace: dict[str, Any] | None = None,
    ) -> ApronDispatchReceipt:
        """Compile a receipt without persisting it (used by version reconciliation)."""
        return compile_dispatch_receipt(
            role=role,
            as_of_utc=as_of_utc,
            snap=snap,
            intent=intent,
            acl_res=acl_res,
            ttl_res=ttl_res,
            search_res=search_res,
            span_res=span_res,
            authorization_audit=authorization_audit,
            version_trace=version_trace,
        )

    def save_receipt(self, receipt: ApronDispatchReceipt) -> int:
        """Persist a compiled receipt and return its archive sequence number."""
        return save_receipt_record(self._store, receipt)

    def archive_dispatch(
        self,
        role: str,
        as_of_utc: str,
        snap: RegistrySnapshot,
        intent: ResolvedApronIntent,
        acl_res: RampIsolationOutput,
        ttl_res: NotamTtlBatchResult,
        search_res: ApronSearchOutput,
        span_res: RunwaySpanVerdict,
        authorization_audit: dict[str, Any] | None = None,
        version_trace: dict[str, Any] | None = None,
    ) -> tuple[ApronDispatchReceipt, int]:
        """Compile receipt and store in SQLite WAL archive."""
        receipt = self.compile_dispatch(
            role=role,
            as_of_utc=as_of_utc,
            snap=snap,
            intent=intent,
            acl_res=acl_res,
            ttl_res=ttl_res,
            search_res=search_res,
            span_res=span_res,
            authorization_audit=authorization_audit,
            version_trace=version_trace,
        )
        seq = self.save_receipt(receipt)
        return receipt, seq

    def list_receipts(self, limit: int = 20, policy_hash: str | None = None) -> list[dict[str, Any]]:
        """Query archived receipts ordered newest-first."""
        return fetch_receipt_archive(self._store, limit=limit, policy_hash=policy_hash)

    @staticmethod
    def serialize(receipt: ApronDispatchReceipt) -> dict[str, Any]:
        """Serialize receipt dataclass to dict."""
        return receipt_as_dict(receipt)

    def close(self) -> None:
        """Close underlying SQLite store."""
        self._store.close()
