"""Public service facade for airport rule registry and cache invalidation broadcast."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..core.apron_journal import ApronSqliteStore
from .contracts import RegistryLogRow, RegistryMutation, RegistrySnapshot
from .registry_db import (
    apply_registry_mutation,
    fetch_live_snapshot,
    fetch_revision_snapshot,
    query_registry_log,
    seed_registry_epoch,
    switch_registry_epoch,
)


class AirportRuleRegistryService:
    """Manages SQLite WAL NOTAM/ACL policy epochs and notifies downstream caches."""

    def __init__(
        self,
        db_path: str | Path,
        seed_cfg: dict[str, Any],
        manifest_path: str | Path | None = None,
    ) -> None:
        self._store = ApronSqliteStore(db_path)
        self._manifest = Path(manifest_path) if manifest_path else None
        self._watchers: list[Callable[[RegistrySnapshot], None]] = []
        seed_registry_epoch(self._store, seed_cfg, self._manifest)

    def watch(self, callback: Callable[[RegistrySnapshot], None]) -> None:
        """Register cache invalidation callback invoked on epoch change."""
        self._watchers.append(callback)

    def live_snapshot(self) -> RegistrySnapshot:
        """Return currently active RegistrySnapshot."""
        return fetch_live_snapshot(self._store)

    def commit(self, mutation: RegistryMutation) -> RegistrySnapshot:
        """Apply delta mutation with optimistic lock and broadcast new policy_hash."""
        base = self.live_snapshot()
        merged_patches = dict(base.notam_patches)
        if mutation.notam_patches:
            for nid, patch in mutation.notam_patches.items():
                curr = dict(merged_patches.get(nid, {}))
                curr.update(patch)
                merged_patches[nid] = curr

        merged_scoring = dict(base.scoring_cfg)
        if mutation.scoring_cfg:
            merged_scoring.update(mutation.scoring_cfg)

        new_body = {
            "airfield_code": base.airfield_code,
            "terminal_acl": mutation.terminal_acl if mutation.terminal_acl is not None else list(base.terminal_acl),
            "notam_patches": merged_patches,
            "scoring_cfg": merged_scoring,
        }
        updated = apply_registry_mutation(
            self._store,
            expected_epoch=mutation.expected_epoch,
            new_body=new_body,
            operator=mutation.operator,
            reason=mutation.reason,
            manifest_file=self._manifest,
            base_policy_hash=mutation.base_policy_hash,
        )
        for watcher in self._watchers:
            watcher(updated)
        return updated

    def snapshot_at(self, epoch: int) -> RegistrySnapshot:
        """Return the immutable policy revision stored at ``epoch``."""
        return fetch_revision_snapshot(self._store, epoch)

    def rollback_to(self, expected_epoch: int, target_epoch: int) -> RegistrySnapshot:
        """Switch active epoch back to target_epoch and notify watchers."""
        restored = switch_registry_epoch(
            self._store,
            expected_epoch=expected_epoch,
            target_epoch=target_epoch,
            manifest_file=self._manifest,
        )
        for watcher in self._watchers:
            watcher(restored)
        return restored

    def history(self) -> list[RegistryLogRow]:
        """List committed policy epochs newest-first."""
        return query_registry_log(self._store)

    def close(self) -> None:
        """Close underlying ApronSqliteStore."""
        self._store.close()
