"""Public service facade for NOTAM TTL filtering and registry cache invalidation."""

from __future__ import annotations

from typing import Any, Sequence

from ..airport_rule_registry.contracts import RegistrySnapshot
from ..core.apron_journal import compute_sha256_tree, utc_iso_to_seconds
from .contracts import NotamTtlBatchResult
from .ttl_evaluator import evaluate_notam_ttl, merge_notam_patches


class NotamTtlEngineService:
    """Evaluates NOTAM effective windows and invalidates cache on registry rotation."""

    def __init__(self, initial_snap: RegistrySnapshot) -> None:
        self._policy_hash: str = initial_snap.policy_hash
        self._patches: dict[str, dict[str, Any]] = dict(initial_snap.notam_patches)
        self._cache: dict[tuple[str, int, str, bool], NotamTtlBatchResult] = {}
        self.invalidations: int = 0

    def on_registry_rotate(self, snap: RegistrySnapshot) -> None:
        """Invalidate TTL cache whenever registry policy_hash rotates."""
        if snap.policy_hash != self._policy_hash:
            self._policy_hash = snap.policy_hash
            self._patches = dict(snap.notam_patches)
            self._cache.clear()
            self.invalidations += 1

    def filter_at_dispatch(
        self,
        bulletins: Sequence[dict[str, Any]],
        as_of_utc: str,
        strict_overlap: bool = False,
        policy_hash: str | None = None,
        patches: dict[str, dict[str, Any]] | None = None,
    ) -> NotamTtlBatchResult:
        """Select ACTIVE NOTAMs covering as_of_utc inside [activate, expire).

        ``policy_hash`` / ``patches`` pin the exact registry snapshot of the
        calling dispatch; the watcher-maintained current patches are used only
        when no explicit snapshot is supplied.
        """
        active_hash = policy_hash or self._policy_hash
        active_patches = dict(patches) if patches is not None else dict(self._patches)

        sec = utc_iso_to_seconds(as_of_utc)
        sig = compute_sha256_tree(
            [
                (
                    str(b.get("notam_id", "")),
                    str(b.get("status", "")),
                    int(b.get("serial", 1)),
                    str(b.get("activate_utc", "")),
                    str(b.get("expire_utc", "")),
                )
                for b in bulletins
            ]
        )
        patches_sig = compute_sha256_tree(active_patches)
        key = (active_hash, sec, sig, strict_overlap, patches_sig)
        cached = self._cache.get(key)
        if cached is not None:
            return NotamTtlBatchResult(
                policy_hash=cached.policy_hash,
                dispatch_sec=cached.dispatch_sec,
                cache_reused=True,
                active_notam_ids=cached.active_notam_ids,
                dropped_notams=cached.dropped_notams,
                overlap_alerts=cached.overlap_alerts,
            )

        descriptors = [merge_notam_patches(b, active_patches) for b in bulletins]
        disp_sec, active_ids, dropped, alerts = evaluate_notam_ttl(
            descriptors, as_of_utc=as_of_utc, strict_overlap=strict_overlap
        )
        res = NotamTtlBatchResult(
            policy_hash=active_hash,
            dispatch_sec=disp_sec,
            cache_reused=False,
            active_notam_ids=tuple(active_ids),
            dropped_notams=dropped,
            overlap_alerts=tuple(alerts),
        )
        self._cache[key] = res
        return res
