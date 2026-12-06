"""Apron dispatch receipt builder and SQLite WAL archive persistence."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from ..airport_rule_registry.contracts import RegistrySnapshot
from ..apron_bm25_vec.contracts import ApronSearchOutput
from ..apron_intent_core.contracts import ResolvedApronIntent
from ..core.apron_journal import ApronSqliteStore, VerdictKind, compute_sha256_tree
from ..notam_ttl_engine.contracts import NotamTtlBatchResult
from ..ramp_scope_acl.contracts import RampIsolationOutput
from ..runway_span_verify.contracts import RunwaySpanVerdict
from .contracts import ApronDispatchReceipt, NotamClauseProof

RECEIPT_DDL = """
CREATE TABLE IF NOT EXISTS apron_dispatch_receipts (
    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT NOT NULL,
    dispatch_id TEXT NOT NULL,
    operator_role TEXT NOT NULL,
    as_of_utc TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    policy_hash TEXT NOT NULL,
    verdict_code TEXT NOT NULL,
    held INTEGER NOT NULL,
    confidence REAL NOT NULL,
    receipt_json TEXT NOT NULL,
    archived_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipt_hash ON apron_dispatch_receipts(policy_hash);
CREATE INDEX IF NOT EXISTS idx_receipt_disp ON apron_dispatch_receipts(dispatch_id);
"""


def build_disposition_text(
    intent: ResolvedApronIntent,
    acl_res: RampIsolationOutput,
    ttl_res: NotamTtlBatchResult,
    span_res: RunwaySpanVerdict,
) -> str:
    """Render factual apron disposition guidance or structured hold notice."""
    if not acl_res.permitted_notam_ids:
        return f"航站区隔离拦截：当前岗位无权调取目标分区航行通告（隔离 {len(acl_res.isolated_notams)} 条）。"
    if not ttl_res.active_notam_ids:
        return f"无生效通告：权限内通告在当前保障时点均已过期或取消（剔除 {len(ttl_res.dropped_notams)} 条）。"
    if span_res.held or not span_res.spans:
        return f"暂缓放行（{span_res.verdict_code}）：未匹配到足够有效的运行通告依据，禁止主观猜测。"
    fac_label = ",".join(intent.facilities) if intent.facilities else "全机坪"
    clauses = [f"[{s.notam_id}@{s.char_lo}:{s.char_hi}] {s.raw_clause}" for s in span_res.spans]
    return f"设施 {fac_label}（{','.join(intent.hazard_tags)}）当前生效保障依据：" + " | ".join(clauses)


def compile_dispatch_receipt(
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
    """Compile immutable ApronDispatchReceipt from all stage outputs."""
    verdict_code = span_res.verdict_code
    if not acl_res.permitted_notam_ids:
        verdict_code = VerdictKind.TERMINAL_ACL_BLOCKED.value
    elif not ttl_res.active_notam_ids:
        verdict_code = VerdictKind.NO_ACTIVE_NOTAM.value

    held = span_res.held or (not acl_res.permitted_notam_ids) or (not ttl_res.active_notam_ids)
    proofs = tuple(
        NotamClauseProof(
            notam_id=s.notam_id,
            char_lo=s.char_lo,
            char_hi=s.char_hi,
            raw_clause=s.raw_clause,
            calibrated_prob=s.calibrated_prob,
        )
        for s in span_res.spans
    )
    text = build_disposition_text(intent, acl_res, ttl_res, span_res)
    seed = {
        "dispatch_id": intent.dispatch_id,
        "role": role,
        "as_of_utc": as_of_utc,
        "epoch": snap.epoch,
        "policy_hash": snap.policy_hash,
        "standalone_query": intent.standalone_text,
        "verdict_code": verdict_code,
    }
    receipt_id = "RCP-" + compute_sha256_tree(seed)[:12].upper()

    return ApronDispatchReceipt(
        receipt_id=receipt_id,
        dispatch_id=intent.dispatch_id,
        operator_role=role,
        as_of_utc=as_of_utc,
        epoch=snap.epoch,
        policy_hash=snap.policy_hash,
        standalone_query=intent.standalone_text,
        facilities=intent.facilities,
        hazard_tags=intent.hazard_tags,
        permitted_notams=len(acl_res.permitted_notam_ids),
        isolated_notams=dict(acl_res.isolated_notams),
        acl_conflicts=acl_res.conflict_notes,
        active_notams=len(ttl_res.active_notam_ids),
        dropped_notams=dict(ttl_res.dropped_notams),
        verdict_code=verdict_code,
        held=held,
        confidence=span_res.top_calibrated_prob,
        disposition_text=text,
        proofs=proofs,
        cache_trace={
            "acl_cache": acl_res.cache_reused,
            "ttl_cache": ttl_res.cache_reused,
            "search_cache": search_res.cache_reused,
        },
        authorization_audit=dict(authorization_audit or acl_res.authorization_audit or {}),
        version_trace=dict(version_trace or {}),
    )


def receipt_as_dict(receipt: ApronDispatchReceipt) -> dict[str, Any]:
    """Serialize ApronDispatchReceipt to plain JSON-compatible dict."""
    return {
        "receipt_id": receipt.receipt_id,
        "dispatch_id": receipt.dispatch_id,
        "operator_role": receipt.operator_role,
        "as_of_utc": receipt.as_of_utc,
        "epoch": receipt.epoch,
        "policy_hash": receipt.policy_hash,
        "standalone_query": receipt.standalone_query,
        "facilities": list(receipt.facilities),
        "hazard_tags": list(receipt.hazard_tags),
        "permitted_notams": receipt.permitted_notams,
        "isolated_notams": receipt.isolated_notams,
        "acl_conflicts": list(receipt.acl_conflicts),
        "active_notams": receipt.active_notams,
        "dropped_notams": receipt.dropped_notams,
        "verdict_code": receipt.verdict_code,
        "held": receipt.held,
        "confidence": receipt.confidence,
        "disposition_text": receipt.disposition_text,
        "proofs": [
            {
                "notam_id": p.notam_id,
                "char_lo": p.char_lo,
                "char_hi": p.char_hi,
                "raw_clause": p.raw_clause,
                "calibrated_prob": p.calibrated_prob,
            }
            for p in receipt.proofs
        ],
        "cache_trace": receipt.cache_trace,
        "authorization_audit": receipt.authorization_audit,
        "version_trace": receipt.version_trace,
    }


def save_receipt_record(store: ApronSqliteStore, receipt: ApronDispatchReceipt) -> int:
    """Persist receipt inside WAL exclusive transaction and return seq_no."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    encoded = json.dumps(receipt_as_dict(receipt), ensure_ascii=False, sort_keys=True)
    with store.exclusive_tx() as conn:
        cur = conn.execute(
            """
            INSERT INTO apron_dispatch_receipts (
                receipt_id, dispatch_id, operator_role, as_of_utc, epoch,
                policy_hash, verdict_code, held, confidence, receipt_json, archived_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt.receipt_id,
                receipt.dispatch_id,
                receipt.operator_role,
                receipt.as_of_utc,
                receipt.epoch,
                receipt.policy_hash,
                receipt.verdict_code,
                1 if receipt.held else 0,
                receipt.confidence,
                encoded,
                now,
            ),
        )
        return int(cur.lastrowid or 0)


def fetch_receipt_archive(
    store: ApronSqliteStore,
    limit: int = 20,
    policy_hash: str | None = None,
) -> list[dict[str, Any]]:
    """Query archived apron receipts newest-first."""
    if policy_hash:
        rows = store.fetch_all(
            "SELECT seq_no, receipt_json, archived_utc FROM apron_dispatch_receipts WHERE policy_hash = ? ORDER BY seq_no DESC LIMIT ?",
            (policy_hash, limit),
        )
    else:
        rows = store.fetch_all(
            "SELECT seq_no, receipt_json, archived_utc FROM apron_dispatch_receipts ORDER BY seq_no DESC LIMIT ?",
            (limit,),
        )
    items: list[dict[str, Any]] = []
    for row in rows:
        obj = json.loads(row["receipt_json"])
        obj["seq_no"] = int(row["seq_no"])
        obj["archived_utc"] = str(row["archived_utc"])
        items.append(obj)
    return items
