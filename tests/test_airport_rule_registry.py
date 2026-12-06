"""Unit tests for airport_rule_registry module."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from airport_atc_rag.airport_rule_registry import AirportRuleRegistryService, RegistryMutation
from airport_atc_rag.core.apron_journal import ApronRuleError, EpochLockConflict


class TestAirportRuleRegistry(unittest.TestCase):
    def _seed(self) -> dict:
        return {
            "airfield_code": "ZBAA-REG-TEST",
            "rrf_k_param": 52,
            "terminal_acl": [
                {"policy_id": "T1", "directive": "GRANT", "role": "APRON-COORD", "zone": "T1-DOM", "min_badge": 1}
            ],
        }

    def test_optimistic_lock_blocks_stale_epoch_commit(self) -> None:
        """Committing with stale expected_epoch raises EpochLockConflict."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reg.db"
            manifest = Path(tmp) / "manifest.json"
            svc = AirportRuleRegistryService(db, self._seed(), manifest_path=manifest)
            try:
                ep2 = svc.commit(
                    RegistryMutation(expected_epoch=1, operator="atc-chief", reason="ep2", scoring_cfg={"rrf_k_param": 25})
                )
                self.assertEqual(ep2.epoch, 2)
                with self.assertRaises(EpochLockConflict) as ctx:
                    svc.commit(RegistryMutation(expected_epoch=1, operator="stale-op", reason="stale"))
                self.assertEqual(ctx.exception.expected_epoch, 1)
                self.assertEqual(ctx.exception.live_epoch, 2)
            finally:
                svc.close()

    def test_wal_enabled_and_atomic_manifest_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "wal.db"
            manifest = Path(tmp) / "manifest.json"
            svc = AirportRuleRegistryService(db, self._seed(), manifest_path=manifest)
            try:
                mode = svc._store.fetch_one("PRAGMA journal_mode")[0]
                self.assertEqual(mode.lower(), "wal")
                self.assertTrue(manifest.is_file())
                data = json.loads(manifest.read_text(encoding="utf-8"))
                self.assertEqual(data["policy_hash"], svc.live_snapshot().policy_hash)
            finally:
                svc.close()

    def test_watcher_receives_new_policy_hash_on_commit(self) -> None:
        """Registry commit notifies downstream watchers with distinct policy_hash."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = AirportRuleRegistryService(Path(tmp) / "watch.db", self._seed())
            try:
                seen: list[str] = []
                svc.watch(lambda snap: seen.append(snap.policy_hash))
                h1 = svc.live_snapshot().policy_hash
                s2 = svc.commit(
                    RegistryMutation(
                        expected_epoch=1,
                        operator="ops",
                        reason="cancel NOTAM",
                        notam_patches={"A1188/26-ACT": {"status": "CANCELLED"}},
                    )
                )
                self.assertEqual(len(seen), 1)
                self.assertNotEqual(h1, s2.policy_hash)
                self.assertEqual(seen[0], s2.policy_hash)
            finally:
                svc.close()

    def test_rollback_restores_previous_policy_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = AirportRuleRegistryService(Path(tmp) / "rb.db", self._seed())
            try:
                h1 = svc.live_snapshot().policy_hash
                svc.commit(RegistryMutation(expected_epoch=1, operator="ops", reason="e2", scoring_cfg={"rrf_k_param": 15}))
                restored = svc.rollback_to(expected_epoch=2, target_epoch=1)
                self.assertEqual(restored.epoch, 1)
                self.assertEqual(restored.policy_hash, h1)
            finally:
                svc.close()

    def test_rollback_missing_epoch_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = AirportRuleRegistryService(Path(tmp) / "miss.db", self._seed())
            try:
                with self.assertRaises(ApronRuleError):
                    svc.rollback_to(expected_epoch=1, target_epoch=999)
            finally:
                svc.close()

    def test_history_persists_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reopen.db"
            s1 = AirportRuleRegistryService(db, self._seed())
            s1.commit(RegistryMutation(expected_epoch=1, operator="ops", reason="e2", scoring_cfg={"rrf_k_param": 19}))
            h2 = s1.live_snapshot().policy_hash
            s1.close()

            s2 = AirportRuleRegistryService(db, self._seed())
            try:
                self.assertEqual(s2.live_snapshot().epoch, 2)
                self.assertEqual(s2.live_snapshot().policy_hash, h2)
                self.assertEqual(len(s2.history()), 2)
            finally:
                s2.close()


if __name__ == "__main__":
    unittest.main()
