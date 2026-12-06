"""SQLite WAL persistence for dispatch-order lifecycle and rollback adjudication."""

from __future__ import annotations

import json
from typing import Any

from ..core.apron_journal import ApronSqliteStore

ORDER_DDL = """
CREATE TABLE IF NOT EXISTS dispatch_order_lifecycle (
    order_id TEXT PRIMARY KEY,
    receipt_id TEXT NOT NULL,
    dispatch_id TEXT NOT NULL,
    seq_no INTEGER NOT NULL,
    operator_role TEXT NOT NULL,
    badge_level INTEGER NOT NULL,
    stage TEXT NOT NULL,
    held INTEGER NOT NULL,
    verdict_code TEXT NOT NULL,
    pinned_epoch INTEGER NOT NULL,
    pinned_hash TEXT NOT NULL,
    current_epoch INTEGER,
    as_of_utc TEXT NOT NULL,
    scope_zones_json TEXT NOT NULL,
    notam_ids_json TEXT NOT NULL,
    adhoc_items_json TEXT NOT NULL,
    disposition TEXT NOT NULL,
    block_reasons_json TEXT NOT NULL,
    events_json TEXT NOT NULL,
    created_utc TEXT NOT NULL,
    updated_utc TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_order_receipt_seq ON dispatch_order_lifecycle(receipt_id, seq_no);
CREATE INDEX IF NOT EXISTS idx_order_dispatch ON dispatch_order_lifecycle(dispatch_id);
CREATE INDEX IF NOT EXISTS idx_order_receipt ON dispatch_order_lifecycle(receipt_id);
CREATE INDEX IF NOT EXISTS idx_order_stage ON dispatch_order_lifecycle(stage);

CREATE TABLE IF NOT EXISTS rollback_adjudication_log (
    adj_id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_epoch INTEGER,
    to_epoch INTEGER NOT NULL,
    from_hash TEXT NOT NULL,
    to_hash TEXT NOT NULL,
    revoked_zones_json TEXT NOT NULL,
    invalidated_notams_json TEXT NOT NULL,
    decisions_json TEXT NOT NULL,
    adjudicated_utc TEXT NOT NULL
);
"""


def _dumps(value: Any) -> str:
    return json.dumps(value if value is not None else [], ensure_ascii=False, sort_keys=True)


def insert_order(store: ApronSqliteStore, rec: dict[str, Any]) -> None:
    """Insert a newly issued order lifecycle row."""
    with store.exclusive_tx() as conn:
        conn.execute(
            """
            INSERT INTO dispatch_order_lifecycle (
                order_id, receipt_id, dispatch_id, seq_no, operator_role, badge_level,
                stage, held, verdict_code, pinned_epoch, pinned_hash, current_epoch,
                as_of_utc, scope_zones_json, notam_ids_json, adhoc_items_json,
                disposition, block_reasons_json, events_json, created_utc, updated_utc
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                rec["order_id"],
                rec["receipt_id"],
                rec["dispatch_id"],
                int(rec["seq_no"]),
                rec["operator_role"],
                int(rec["badge_level"]),
                rec["stage"],
                1 if rec["held"] else 0,
                rec["verdict_code"],
                int(rec["pinned_epoch"]),
                rec["pinned_hash"],
                rec.get("current_epoch"),
                rec["as_of_utc"],
                _dumps(rec.get("scope_zones", [])),
                _dumps(rec.get("notam_ids", [])),
                _dumps(rec.get("adhoc_items", [])),
                rec["disposition"],
                _dumps(rec.get("block_reasons", [])),
                _dumps(rec.get("events", [])),
                rec["created_utc"],
                rec["updated_utc"],
            ),
        )


def update_order_state(
    store: ApronSqliteStore,
    order_id: str,
    *,
    stage: str,
    disposition: str,
    current_epoch: int | None,
    block_reasons: tuple[str, ...] | list[str],
    events: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    updated_utc: str,
) -> None:
    """Apply a stage/disposition transition to an existing order."""
    with store.exclusive_tx() as conn:
        conn.execute(
            """
            UPDATE dispatch_order_lifecycle
            SET stage = ?, disposition = ?, current_epoch = ?, block_reasons_json = ?,
                events_json = ?, updated_utc = ?
            WHERE order_id = ?
            """,
            (
                stage,
                disposition,
                current_epoch,
                _dumps(list(block_reasons)),
                _dumps(list(events)),
                updated_utc,
                order_id,
            ),
        )


def row_to_record(row: Any) -> dict[str, Any]:
    """Decode a lifecycle row into the record dict shape."""
    return {
        "order_id": str(row["order_id"]),
        "receipt_id": str(row["receipt_id"]),
        "dispatch_id": str(row["dispatch_id"]),
        "seq_no": int(row["seq_no"]),
        "operator_role": str(row["operator_role"]),
        "badge_level": int(row["badge_level"]),
        "stage": str(row["stage"]),
        "held": bool(int(row["held"])),
        "verdict_code": str(row["verdict_code"]),
        "pinned_epoch": int(row["pinned_epoch"]),
        "pinned_hash": str(row["pinned_hash"]),
        "current_epoch": None if row["current_epoch"] is None else int(row["current_epoch"]),
        "as_of_utc": str(row["as_of_utc"]),
        "scope_zones": tuple(json.loads(row["scope_zones_json"])),
        "notam_ids": tuple(json.loads(row["notam_ids_json"])),
        "adhoc_items": tuple(json.loads(row["adhoc_items_json"])),
        "disposition": str(row["disposition"]),
        "block_reasons": tuple(json.loads(row["block_reasons_json"])),
        "events": tuple(json.loads(row["events_json"])),
        "created_utc": str(row["created_utc"]),
        "updated_utc": str(row["updated_utc"]),
    }


def fetch_order_by_ref(store: ApronSqliteStore, ref: str | int) -> dict[str, Any] | None:
    """Resolve an order by order_id, receipt_id, seq_no or dispatch_id (latest)."""
    ref_s = str(ref)
    row = store.fetch_one(
        "SELECT * FROM dispatch_order_lifecycle WHERE order_id = ? OR receipt_id = ? ORDER BY seq_no DESC LIMIT 1",
        (ref_s, ref_s),
    )
    if row is not None:
        return row_to_record(row)
    if ref_s.isdigit():
        row = store.fetch_one(
            "SELECT * FROM dispatch_order_lifecycle WHERE seq_no = ? ORDER BY seq_no DESC LIMIT 1",
            (int(ref_s),),
        )
        if row is not None:
            return row_to_record(row)
    row = store.fetch_one(
        "SELECT * FROM dispatch_order_lifecycle WHERE dispatch_id = ? ORDER BY seq_no DESC LIMIT 1",
        (ref_s,),
    )
    return row_to_record(row) if row is not None else None


def fetch_orders(
    store: ApronSqliteStore,
    *,
    limit: int = 50,
    stage: str | None = None,
    dispatch_id: str | None = None,
    receipt_id: str | None = None,
) -> list[dict[str, Any]]:
    """List lifecycle records newest-first with optional filters."""
    sql = "SELECT * FROM dispatch_order_lifecycle WHERE 1=1"
    params: list[Any] = []
    if stage:
        sql += " AND stage = ?"
        params.append(stage.upper())
    if dispatch_id:
        sql += " AND dispatch_id = ?"
        params.append(dispatch_id)
    if receipt_id:
        sql += " AND receipt_id = ?"
        params.append(receipt_id)
    sql += " ORDER BY seq_no DESC LIMIT ?"
    params.append(int(limit))
    return [row_to_record(r) for r in store.fetch_all(sql, tuple(params))]


def insert_adjudication_log(store: ApronSqliteStore, payload: dict[str, Any]) -> int:
    """Persist a rollback adjudication batch and return adj_id."""
    with store.exclusive_tx() as conn:
        cur = conn.execute(
            """
            INSERT INTO rollback_adjudication_log (
                from_epoch, to_epoch, from_hash, to_hash,
                revoked_zones_json, invalidated_notams_json, decisions_json, adjudicated_utc
            ) VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                payload.get("from_epoch"),
                int(payload["to_epoch"]),
                str(payload["from_hash"]),
                str(payload["to_hash"]),
                _dumps(payload.get("revoked_zones", [])),
                _dumps(payload.get("invalidated_notams", [])),
                json.dumps(payload.get("decisions", []), ensure_ascii=False, sort_keys=True),
                payload["adjudicated_utc"],
            ),
        )
        return int(cur.lastrowid or 0)


def fetch_adjudication_log(store: ApronSqliteStore, limit: int = 20) -> list[dict[str, Any]]:
    """List rollback adjudication batches newest-first."""
    rows = store.fetch_all(
        "SELECT * FROM rollback_adjudication_log ORDER BY adj_id DESC LIMIT ?",
        (int(limit),),
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        decisions = json.loads(row["decisions_json"])
        items.append(
            {
                "adj_id": int(row["adj_id"]),
                "from_epoch": None if row["from_epoch"] is None else int(row["from_epoch"]),
                "to_epoch": int(row["to_epoch"]),
                "from_policy_hash": str(row["from_hash"]),
                "to_policy_hash": str(row["to_hash"]),
                "revoked_zones": json.loads(row["revoked_zones_json"]),
                "invalidated_notams": json.loads(row["invalidated_notams_json"]),
                "decisions": decisions,
                "adjudicated_utc": str(row["adjudicated_utc"]),
                "counts": {
                    "continuable": sum(1 for d in decisions if d.get("decision") == "CONTINUABLE"),
                    "historical_preserved": sum(
                        1 for d in decisions if d.get("decision") == "HISTORICAL_PRESERVED"
                    ),
                    "blocked_after_rollback": sum(
                        1
                        for d in decisions
                        if d.get("decision") in {"BLOCKED_AFTER_ROLLBACK", "SUPERSEDED_HISTORY"}
                    ),
                },
            }
        )
    return items
