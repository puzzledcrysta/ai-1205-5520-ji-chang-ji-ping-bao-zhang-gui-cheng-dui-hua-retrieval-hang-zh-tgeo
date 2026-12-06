"""SQLite WAL rule registry persistence with optimistic epoch lock."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from ..core.apron_journal import (
    ApronRuleError,
    ApronSqliteStore,
    EpochLockConflict,
    StalePolicyVersion,
    compute_sha256_tree,
    persist_json_atomic,
)
from .contracts import RegistryLogRow, RegistrySnapshot

REGISTRY_DDL = """
CREATE TABLE IF NOT EXISTS rule_revisions (
    epoch INTEGER PRIMARY KEY,
    airfield_code TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    body_json TEXT NOT NULL,
    operator TEXT NOT NULL,
    committed_utc TEXT NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rule_active_ptr (
    slot_id INTEGER PRIMARY KEY CHECK (slot_id = 1),
    live_epoch INTEGER NOT NULL,
    live_hash TEXT NOT NULL,
    rotated_utc TEXT NOT NULL
);
"""


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hydrate_snapshot(row: Any) -> RegistrySnapshot:
    doc = json.loads(row["body_json"])
    return RegistrySnapshot(
        epoch=int(row["epoch"]),
        airfield_code=str(row["airfield_code"]),
        policy_hash=str(row["policy_hash"]),
        operator=str(row["operator"]),
        committed_utc=str(row["committed_utc"]),
        reason=str(row["reason"]),
        terminal_acl=tuple(doc.get("terminal_acl", ())),
        notam_patches=dict(doc.get("notam_patches", {})),
        scoring_cfg=dict(doc.get("scoring_cfg", {})),
    )


def _snapshot_json(snap: RegistrySnapshot) -> dict[str, Any]:
    return {
        "epoch": snap.epoch,
        "airfield_code": snap.airfield_code,
        "policy_hash": snap.policy_hash,
        "operator": snap.operator,
        "committed_utc": snap.committed_utc,
        "reason": snap.reason,
        "terminal_acl": list(snap.terminal_acl),
        "notam_patches": snap.notam_patches,
        "scoring_cfg": snap.scoring_cfg,
    }


def seed_registry_epoch(
    store: ApronSqliteStore,
    seed_cfg: dict[str, Any],
    manifest_file: Path | None = None,
) -> RegistrySnapshot:
    """Initialize registry tables and seed epoch 1 if empty."""
    store.execute_script(REGISTRY_DDL)
    with store.exclusive_tx() as conn:
        ptr = conn.execute("SELECT live_epoch FROM rule_active_ptr WHERE slot_id = 1").fetchone()
        if ptr is not None:
            ep = int(ptr["live_epoch"])
            row = conn.execute("SELECT * FROM rule_revisions WHERE epoch = ?", (ep,)).fetchone()
            if row is None:
                raise ApronRuleError("BROKEN_REGISTRY_PTR", f"missing epoch {ep}")
            return _hydrate_snapshot(row)

        airfield = str(seed_cfg.get("airfield_code", "ZBAA-BASE"))
        body = {
            "airfield_code": airfield,
            "terminal_acl": seed_cfg.get("terminal_acl", []),
            "notam_patches": seed_cfg.get("notam_patches", {}),
            "scoring_cfg": {
                k: v
                for k, v in seed_cfg.items()
                if k
                not in {
                    "airfield_code",
                    "terminal_acl",
                    "notam_patches",
                    "facility_aliases",
                    "protected_zones",
                    "zone_aliases",
                }
            },
        }
        p_hash = compute_sha256_tree(body)
        now = _now_utc_iso()
        conn.execute(
            """
            INSERT INTO rule_revisions
                (epoch, airfield_code, policy_hash, body_json, operator, committed_utc, reason)
            VALUES (1, ?, ?, ?, 'registry-init', ?, 'seed airfield policy')
            """,
            (airfield, p_hash, json.dumps(body, ensure_ascii=False, sort_keys=True), now),
        )
        conn.execute(
            """
            INSERT INTO rule_active_ptr (slot_id, live_epoch, live_hash, rotated_utc)
            VALUES (1, 1, ?, ?)
            """,
            (p_hash, now),
        )

    snap = fetch_live_snapshot(store)
    if manifest_file is not None:
        persist_json_atomic(manifest_file, _snapshot_json(snap))
    return snap


def fetch_live_snapshot(store: ApronSqliteStore) -> RegistrySnapshot:
    """Return currently active RegistrySnapshot from WAL database."""
    row = store.fetch_one(
        """
        SELECT r.*
        FROM rule_active_ptr p
        JOIN rule_revisions r ON r.epoch = p.live_epoch
        WHERE p.slot_id = 1
        """
    )
    if row is None:
        raise ApronRuleError("REGISTRY_UNSEEDED", "no active epoch found")
    return _hydrate_snapshot(row)


def fetch_revision_snapshot(store: ApronSqliteStore, epoch: int) -> RegistrySnapshot:
    """Hydrate a specific committed revision (used for old-order adjudication)."""
    row = store.fetch_one("SELECT * FROM rule_revisions WHERE epoch = ?", (int(epoch),))
    if row is None:
        raise ApronRuleError("EPOCH_UNKNOWN", f"epoch {epoch} not found")
    return _hydrate_snapshot(row)


def apply_registry_mutation(
    store: ApronSqliteStore,
    expected_epoch: int,
    new_body: dict[str, Any],
    operator: str,
    reason: str,
    manifest_file: Path | None = None,
    base_policy_hash: str | None = None,
) -> RegistrySnapshot:
    """Commit new policy revision with BEGIN IMMEDIATE optimistic lock."""
    with store.exclusive_tx() as conn:
        ptr = conn.execute("SELECT live_epoch, live_hash FROM rule_active_ptr WHERE slot_id = 1").fetchone()
        if ptr is None:
            raise ApronRuleError("REGISTRY_UNSEEDED", "registry not initialized")
        live_ep = int(ptr["live_epoch"])
        live_hash = str(ptr["live_hash"])
        if live_ep != expected_epoch:
            raise EpochLockConflict(expected_epoch=expected_epoch, live_epoch=live_ep)
        if base_policy_hash is not None and base_policy_hash != live_hash:
            raise StalePolicyVersion(expected_hash=base_policy_hash, live_hash=live_hash)

        mx_row = conn.execute("SELECT COALESCE(MAX(epoch), 0) AS mx FROM rule_revisions").fetchone()
        next_ep = int(mx_row["mx"]) + 1
        airfield = str(new_body.get("airfield_code", f"APRON-E{next_ep}"))
        p_hash = compute_sha256_tree(new_body)
        now = _now_utc_iso()

        conn.execute(
            """
            INSERT INTO rule_revisions
                (epoch, airfield_code, policy_hash, body_json, operator, committed_utc, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (next_ep, airfield, p_hash, json.dumps(new_body, ensure_ascii=False, sort_keys=True), operator, now, reason),
        )
        conn.execute(
            """
            UPDATE rule_active_ptr
            SET live_epoch = ?, live_hash = ?, rotated_utc = ?
            WHERE slot_id = 1
            """,
            (next_ep, p_hash, now),
        )

    snap = fetch_live_snapshot(store)
    if manifest_file is not None:
        persist_json_atomic(manifest_file, _snapshot_json(snap))
    return snap


def switch_registry_epoch(
    store: ApronSqliteStore,
    expected_epoch: int,
    target_epoch: int,
    manifest_file: Path | None = None,
) -> RegistrySnapshot:
    """Roll back live pointer to an earlier epoch with optimistic lock."""
    with store.exclusive_tx() as conn:
        ptr = conn.execute("SELECT live_epoch FROM rule_active_ptr WHERE slot_id = 1").fetchone()
        if ptr is None:
            raise ApronRuleError("REGISTRY_UNSEEDED", "registry not initialized")
        live_ep = int(ptr["live_epoch"])
        if live_ep != expected_epoch:
            raise EpochLockConflict(expected_epoch=expected_epoch, live_epoch=live_ep)

        target_row = conn.execute(
            "SELECT policy_hash FROM rule_revisions WHERE epoch = ?",
            (target_epoch,),
        ).fetchone()
        if target_row is None:
            raise ApronRuleError("EPOCH_UNKNOWN", f"epoch {target_epoch} not found")

        conn.execute(
            """
            UPDATE rule_active_ptr
            SET live_epoch = ?, live_hash = ?, rotated_utc = ?
            WHERE slot_id = 1
            """,
            (target_epoch, str(target_row["policy_hash"]), _now_utc_iso()),
        )

    snap = fetch_live_snapshot(store)
    if manifest_file is not None:
        persist_json_atomic(manifest_file, _snapshot_json(snap))
    return snap


def query_registry_log(store: ApronSqliteStore) -> list[RegistryLogRow]:
    """List all committed rule epochs newest-first."""
    ptr = store.fetch_one("SELECT live_epoch FROM rule_active_ptr WHERE slot_id = 1")
    live_ep = int(ptr["live_epoch"]) if ptr else -1
    rows = store.fetch_all(
        "SELECT epoch, airfield_code, policy_hash, operator, committed_utc, reason FROM rule_revisions ORDER BY epoch DESC"
    )
    return [
        RegistryLogRow(
            epoch=int(r["epoch"]),
            airfield_code=str(r["airfield_code"]),
            policy_hash=str(r["policy_hash"]),
            operator=str(r["operator"]),
            committed_utc=str(r["committed_utc"]),
            reason=str(r["reason"]),
            is_current=(int(r["epoch"]) == live_ep),
        )
        for r in rows
    ]
