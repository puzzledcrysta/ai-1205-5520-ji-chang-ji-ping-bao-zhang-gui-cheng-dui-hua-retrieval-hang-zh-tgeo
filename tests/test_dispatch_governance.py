"""Governance tests: dual entries, signed temp-auth gate, version pinning under
commit/rollback concurrency, and progress-aware old-order adjudication after
rollback.

These tests encode the four delivery requirements:

1. Dispatch entry and passage pre-check entry share one adjudication core and
   deliver the current disposition result.
2. Dispatch never blocks on rule commit; the issued sheet pins the live version;
   late old-version writes are fenced by the optimistic lock.
3. Same role+authorization gives the same verdict in pre-check and formal
   reply; unsigned temporary grants never relax TOWER-OPS / FUEL-FARM isolation.
4. After a rollback, old orders are ruled by disposition progress: executed
   records are preserved as history, unexecuted orders touching revoked zones
   are halted and barred from further release.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from airport_atc_rag import create_apron_system
from airport_atc_rag.airport_rule_registry import RegistryMutation
from airport_atc_rag.core.apron_journal import EpochLockConflict
from airport_atc_rag.dispatch_lifecycle import OrderDisposition, OrderStage
from airport_atc_rag.server import start_apron_server


FUEL_QUERY = "请查航油区FUEL-FARM航油溢洒应急隔离与消洗处置规程？"
TOWER_QUERY = "RWY-18L/36R二类低能见度运行规程和引导车要求？"
STAND_QUERY = "STAND-312机位翼尖净距和风速轮挡限制是多少？"

UNSIGNED_FUEL_GRANT = [
    {"policy_id": "TMP-UNSIGNED-FUEL", "directive": "GRANT", "role": "MAINT-INSPECTOR", "zone": "FUEL-FARM"}
]
UNSIGNED_TOWER_GRANT = [
    {"policy_id": "TMP-UNSIGNED-TWR", "directive": "GRANT", "role": "MAINT-INSPECTOR", "zone": "TOWER-OPS"}
]
SIGNED_TOWER_GRANT = [
    {
        "policy_id": "TMP-SIGNED-TWR",
        "directive": "GRANT",
        "role": "MAINT-INSPECTOR",
        "zone": "TOWER-OPS",
        "min_badge": 1,
        "signed": True,
        "approved_by": "ATC-SUPV",
        "approval_id": "SIGN-TWR-001",
    }
]
EXPIRED_FUEL_GRANT = [
    {
        "policy_id": "TMP-EXPIRED-FUEL",
        "directive": "GRANT",
        "role": "MAINT-INSPECTOR",
        "zone": "FUEL-FARM",
        "approved_by": "FUEL-LEAD",
        "approval_id": "SIGN-FUEL-OLD",
        "valid_until_utc": "2026-08-01T00:00:00Z",
    }
]


class TestSignedTemporaryAuthorizationGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = create_apron_system(Path(self._tmp.name) / "gate.db")

    def tearDown(self) -> None:
        self.app.close_all()
        self._tmp.cleanup()

    def test_unsigned_grant_cannot_relax_tower_and_fuel_default_isolation(self) -> None:
        for zone, grant in (("TOWER-OPS", UNSIGNED_TOWER_GRANT), ("FUEL-FARM", UNSIGNED_FUEL_GRANT)):
            with self.subTest(zone=zone):
                res = self.app.precheck_passage(
                    zone=zone,
                    role="MAINT-INSPECTOR",
                    badge_level=1,
                    adhoc_acl=grant,
                    as_of_utc="2026-08-22T09:00:00Z",
                )
                self.assertFalse(res["granted"])
                self.assertEqual(res["reason"], "DEFAULT_TERMINAL_ISOLATED")
                self.assertTrue(res["signoff_required"])
                self.assertEqual(len(res["rejected_authorizations"]), 1)
                self.assertEqual(
                    res["rejected_authorizations"][0]["reason"],
                    "UNSIGNED_TEMP_GRANT_PROTECTED_ZONE",
                )

    def test_chinese_zone_labels_canonicalize_and_are_gated(self) -> None:
        res = self.app.precheck_passage(
            zone="塔台运行区",
            role="MAINT-INSPECTOR",
            badge_level=1,
            adhoc_acl=[{"policy_id": "TMP-CN", "directive": "GRANT", "role": "MAINT-INSPECTOR", "zone": "塔台运行区"}],
            as_of_utc="2026-08-22T09:00:00Z",
        )
        self.assertEqual(res["zone"], "TOWER-OPS")
        self.assertFalse(res["granted"])
        self.assertEqual(res["rejected_authorizations"][0]["zone"], "TOWER-OPS")

    def test_dispatch_with_unsigned_sensitive_grant_keeps_notams_isolated(self) -> None:
        rcp_fuel, _ = self.app.handle_dispatch(
            "GATE-FUEL", [FUEL_QUERY], "MAINT-INSPECTOR", 1, "2026-08-22T09:00:00Z",
            adhoc_acl=UNSIGNED_FUEL_GRANT,
        )
        self.assertTrue(rcp_fuel.held)
        self.assertEqual(rcp_fuel.verdict_code, "TERMINAL_ACL_BLOCKED")
        self.assertIn("A1340/26-ACT", rcp_fuel.isolated_notams)
        self.assertEqual([p.notam_id for p in rcp_fuel.proofs], [])
        self.assertEqual(
            rcp_fuel.authorization_audit["rejected"][0]["reason"],
            "UNSIGNED_TEMP_GRANT_PROTECTED_ZONE",
        )

        rcp_twr, _ = self.app.handle_dispatch(
            "GATE-TWR", [TOWER_QUERY], "MAINT-INSPECTOR", 1, "2026-08-22T09:00:00Z",
            adhoc_acl=UNSIGNED_TOWER_GRANT,
        )
        self.assertTrue(rcp_twr.held)
        self.assertIn("A1290/26-ACT", rcp_twr.isolated_notams)
        self.assertEqual([p.notam_id for p in rcp_twr.proofs], [])

    def test_signed_temp_grant_is_honored_for_sensitive_zone(self) -> None:
        pre = self.app.precheck_passage(
            zone="TOWER-OPS",
            role="MAINT-INSPECTOR",
            badge_level=1,
            adhoc_acl=SIGNED_TOWER_GRANT,
            as_of_utc="2026-08-22T09:00:00Z",
        )
        self.assertTrue(pre["granted"])
        self.assertEqual(pre["reason"], "TERMINAL_GRANTED")
        self.assertEqual(pre["rejected_authorizations"], [])

        rcp, _ = self.app.handle_dispatch(
            "GATE-SIGNED-TWR", [TOWER_QUERY], "MAINT-INSPECTOR", 1, "2026-08-22T09:00:00Z",
            adhoc_acl=SIGNED_TOWER_GRANT,
        )
        self.assertFalse(rcp.held)
        self.assertEqual(rcp.verdict_code, "VERIFIED_DISPATCH")
        self.assertIn("A1290/26-ACT", [p.notam_id for p in rcp.proofs])
        accepted = {item["policy_id"] for item in rcp.authorization_audit["accepted"]}
        self.assertIn("TMP-SIGNED-TWR", accepted)

    def test_expired_signoff_grant_is_rejected(self) -> None:
        res = self.app.precheck_passage(
            zone="FUEL-FARM",
            role="MAINT-INSPECTOR",
            badge_level=1,
            adhoc_acl=EXPIRED_FUEL_GRANT,
            as_of_utc="2026-08-22T09:00:00Z",
        )
        self.assertFalse(res["granted"])
        self.assertEqual(res["rejected_authorizations"][0]["reason"], "TEMP_AUTHORIZATION_EXPIRED")

    def test_signed_grant_still_loses_to_registry_block(self) -> None:
        signed_for_handler = [
            {
                "policy_id": "TMP-SIGNED-H",
                "directive": "GRANT",
                "role": "GROUND-HANDLER",
                "zone": "TOWER-OPS",
                "min_badge": 1,
                "approved_by": "ATC-SUPV",
                "approval_id": "SIGN-H-1",
            }
        ]
        res = self.app.precheck_passage(
            zone="TOWER-OPS",
            role="GROUND-HANDLER",
            badge_level=1,
            adhoc_acl=signed_for_handler,
            as_of_utc="2026-08-22T09:00:00Z",
        )
        self.assertFalse(res["granted"])
        self.assertEqual(res["reason"], "BLOCK_OVERRIDES_GRANT")
        self.assertIn("T-10", res["blocking_policies"])
        self.assertIn("TMP-SIGNED-H", res["overridden_grants"])

    def test_decision_core_itself_withholds_unsigned_protected_adhoc_grant(self) -> None:
        # Callers that bypass the payload builder and construct credentials
        # directly must still be unable to open the sensitive zones.
        from airport_atc_rag.ramp_scope_acl import ApronOperatorCred, TerminalAclRule
        from airport_atc_rag.ramp_scope_acl.terminal_policy import decide_terminal_zone

        cred = ApronOperatorCred(
            role="MAINT-INSPECTOR",
            badge_level=1,
            adhoc_rules=(TerminalAclRule("RAW-UNSIGNED", "GRANT", "MAINT-INSPECTOR", "FUEL-FARM", 1),),
        )
        verdict = decide_terminal_zone("FUEL-FARM", cred, ())
        self.assertFalse(verdict.granted)
        self.assertIn("RAW-UNSIGNED", verdict.withheld_grants)

        signed_cred = ApronOperatorCred(
            role="MAINT-INSPECTOR",
            badge_level=1,
            adhoc_rules=(
                TerminalAclRule(
                    "RAW-SIGNED", "GRANT", "MAINT-INSPECTOR", "TOWER-OPS", 1,
                    signed=True, approver="SUP", approval_id="S-1",
                ),
            ),
        )
        signed_verdict = decide_terminal_zone("TOWER-OPS", signed_cred, ())
        self.assertTrue(signed_verdict.granted)


class TestPrecheckAndDispatchSameCaliber(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = create_apron_system(Path(self._tmp.name) / "caliber.db")

    def tearDown(self) -> None:
        self.app.close_all()
        self._tmp.cleanup()

    def test_zone_precheck_matches_shared_decision_core(self) -> None:
        cases = [
            ("GROUND-HANDLER", 1, (), "T2-INTL"),
            ("GROUND-HANDLER", 1, UNSIGNED_FUEL_GRANT, "FUEL-FARM"),
            ("MAINT-INSPECTOR", 1, UNSIGNED_TOWER_GRANT, "TOWER-OPS"),
            ("MAINT-INSPECTOR", 1, SIGNED_TOWER_GRANT, "TOWER-OPS"),
            ("TOWER-DISPATCH", 2, (), "TOWER-OPS"),
            ("TOWER-DISPATCH", 3, (), "TOWER-OPS"),
            ("FUEL-CREW", 2, (), "FUEL-FARM"),
        ]
        for role, badge, adhoc, zone in cases:
            with self.subTest(role=role, zone=zone):
                pre = self.app.precheck_passage(
                    zone=zone, role=role, badge_level=badge, adhoc_acl=list(adhoc),
                    as_of_utc="2026-08-22T09:00:00Z",
                )
                bundle = self.app.build_credential_bundle(role, badge, list(adhoc), "2026-08-22T09:00:00Z")
                core = self.app.ramp_acl.check_zone(zone, bundle.cred)
                self.assertEqual(pre["granted"], core.granted)
                self.assertEqual(pre["reason"], core.reason)
                self.assertEqual(set(pre["blocking_policies"]), set(core.blocking_policies))
                self.assertEqual(set(pre["overridden_grants"]), set(core.overridden_grants))
                self.assertEqual(set(pre["withheld_grants"]), set(core.withheld_grants))

    def test_precheck_with_messages_delivers_same_disposition_as_dispatch(self) -> None:
        kwargs = dict(
            role="GROUND-HANDLER",
            badge_level=1,
            as_of_utc="2026-08-22T10:00:00Z",
            adhoc_acl=[{"policy_id": "TMP-G", "directive": "GRANT", "role": "GROUND-HANDLER", "zone": "T2-INTL"}],
        )
        pre = self.app.precheck_passage(
            dispatch_id="CALIBER-PRE", messages=["请查T2国际区DEICE-PAD-2和RWY-18L/36R规程。"], **kwargs
        )
        rcp, _ = self.app.handle_dispatch(
            "CALIBER-DISP", ["请查T2国际区DEICE-PAD-2和RWY-18L/36R规程。"], **kwargs
        )
        self.assertEqual(pre["verdict_code"], rcp.verdict_code)
        self.assertEqual(pre["held"], rcp.held)
        self.assertEqual(pre["isolated_notams"], rcp.isolated_notams)
        self.assertEqual(
            sorted(p["notam_id"] for p in pre["proofs"]),
            sorted(p.notam_id for p in rcp.proofs),
        )


class TestVersionPinningAndLateOldWrites(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "version.db"
        self.app = create_apron_system(self.db)

    def tearDown(self) -> None:
        self.app.close_all()
        self._tmp.cleanup()

    def test_dispatch_never_submits_or_waits_on_registry_commit(self) -> None:
        with mock.patch.object(self.app.registry, "commit", side_effect=AssertionError("dispatch must not commit")):
            with mock.patch.object(self.app.registry, "rollback_to", side_effect=AssertionError("dispatch must rollback")):
                rcp, _ = self.app.handle_dispatch("NO-COMMIT", [STAND_QUERY], "APRON-COORD", 2, "2026-08-22T09:00:00Z")
        self.assertFalse(rcp.held)
        self.assertEqual(rcp.version_trace["attempts"], 1)
        self.assertFalse(rcp.version_trace["reconciled"])

    def test_issued_sheet_corresponds_to_current_epoch(self) -> None:
        r1, _ = self.app.handle_dispatch("PIN-1", [STAND_QUERY], "APRON-COORD", 2, "2026-08-22T09:00:00Z")
        self.assertEqual(r1.epoch, 1)

        snap2 = self.app.commit_policy_mutation(
            RegistryMutation(
                expected_epoch=1,
                operator="atc-supv",
                reason="cancel A1188",
                notam_patches={"A1188/26-ACT": {"status": "CANCELLED"}},
            )
        )
        self.assertEqual(snap2.epoch, 2)
        r2, _ = self.app.handle_dispatch("PIN-2", [STAND_QUERY], "APRON-COORD", 2, "2026-08-22T09:00:00Z")
        self.assertEqual(r2.epoch, 2)
        self.assertEqual(r2.policy_hash, snap2.policy_hash)
        self.assertEqual(r2.version_trace["final_epoch"], 2)
        self.assertIn("A1188/26-ACT", r2.dropped_notams)

    def test_late_old_commit_and_rollback_cannot_regress_records(self) -> None:
        self.app.commit_policy_mutation(
            RegistryMutation(expected_epoch=1, operator="ops", reason="e2", scoring_cfg={"rrf_k_param": 33})
        )
        history_len = len(self.app.registry.history())

        with self.assertRaises(EpochLockConflict) as ctx:
            self.app.commit_policy_mutation(RegistryMutation(expected_epoch=1, operator="late", reason="old commit"))
        self.assertEqual(ctx.exception.live_epoch, 2)

        with self.assertRaises(EpochLockConflict) as ctx_rb:
            self.app.rollback_epoch(expected_epoch=1, target_epoch=1)
        self.assertEqual(ctx_rb.exception.expected_epoch, 1)
        self.assertEqual(ctx_rb.exception.live_epoch, 2)

        # Failed late writes leave the live pointer and revision ledger intact.
        live = self.app.registry.live_snapshot()
        self.assertEqual(live.epoch, 2)
        self.assertEqual(len(self.app.registry.history()), history_len)

        # A current-caller rollback is accepted and recorded.
        restored = self.app.rollback_epoch(expected_epoch=2, target_epoch=1)
        self.assertEqual(restored.epoch, 1)
        self.assertEqual(self.app.registry.live_snapshot().epoch, 1)

    def test_concurrent_dispatch_commit_rollback_stays_consistent(self) -> None:
        errors: list[BaseException] = []
        dispatch_count = 40
        ready = threading.Barrier(6)

        def dispatch_worker(worker_id: int) -> None:
            try:
                ready.wait(timeout=5)
                for i in range(10):
                    self.app.handle_dispatch(
                        f"RACE-D{worker_id}-{i}",
                        [STAND_QUERY if i % 2 == 0 else FUEL_QUERY],
                        "APRON-COORD" if i % 2 == 0 else "FUEL-CREW",
                        2,
                        "2026-08-22T09:00:00Z",
                    )
            except BaseException as exc:  # noqa: BLE001 - surfaced to assertions
                errors.append(exc)

        def commit_worker() -> None:
            try:
                ready.wait(timeout=5)
                for _ in range(12):
                    try:
                        live = self.app.registry.live_snapshot()
                        self.app.commit_policy_mutation(
                            RegistryMutation(
                                expected_epoch=live.epoch,
                                operator="race-commit",
                                reason="concurrent commit",
                                scoring_cfg={"rrf_k_param": 52},
                            )
                        )
                    except EpochLockConflict:
                        pass
                    time.sleep(0.001)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def rollback_worker() -> None:
            try:
                ready.wait(timeout=5)
                for _ in range(8):
                    try:
                        live = self.app.registry.live_snapshot()
                        if live.epoch > 1:
                            self.app.rollback_epoch(expected_epoch=live.epoch, target_epoch=1)
                    except EpochLockConflict:
                        pass
                    time.sleep(0.002)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=dispatch_worker, args=(i,)) for i in range(4)]
        threads += [threading.Thread(target=commit_worker), threading.Thread(target=rollback_worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
            self.assertFalse(t.is_alive(), "concurrent workload deadlocked")

        self.assertEqual(errors, [])

        # Final dispatch after writers settle must carry the live version.
        final, _ = self.app.handle_dispatch("RACE-FINAL", [STAND_QUERY], "APRON-COORD", 2, "2026-08-22T09:00:00Z")
        live = self.app.registry.live_snapshot()
        self.assertEqual(final.epoch, live.epoch)
        self.assertEqual(final.policy_hash, live.policy_hash)

        valid_epochs = {row.epoch for row in self.app.registry.history()}
        for row in self.app.receipts.list_receipts(limit=200):
            self.assertIn(row["epoch"], valid_epochs)

        # Every persisted dispatch registered exactly one lifecycle order.
        orders = self.app.list_orders(limit=500)
        self.assertEqual(len(orders), dispatch_count + 1)


class TestRollbackAdjudicatesOrdersByProgress(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = create_apron_system(Path(self._tmp.name) / "order-rb.db")
        self.base_acl = list(self.app.registry.live_snapshot().terminal_acl)
        # Epoch 2 temporarily opens TOWER-OPS to PASS-LEAD (a submitted grant).
        self.app.commit_policy_mutation(
            RegistryMutation(
                expected_epoch=1,
                operator="atc-supv",
                reason="临时开放塔台运行区通行",
                terminal_acl=self.base_acl
                + [{"policy_id": "T-12", "directive": "GRANT", "role": "PASS-LEAD", "zone": "TOWER-OPS", "min_badge": 1}],
            )
        )
        # O1: issued under epoch 2, still in progress when rollback lands.
        self.rcp_inflight, self.seq_inflight = self.app.handle_dispatch(
            "ORDER-INFLIGHT", [TOWER_QUERY], "PASS-LEAD", 1, "2026-08-22T09:00:00Z"
        )
        # O2: issued under epoch 2 and already executed.
        self.rcp_executed, _ = self.app.handle_dispatch(
            "ORDER-EXECUTED", [TOWER_QUERY], "PASS-LEAD", 1, "2026-08-22T09:05:00Z"
        )
        self.app.advance_order_stage(self.rcp_executed.receipt_id, OrderStage.EXECUTED.value, actor="crew-lead")
        # O3: unaffected zone/role order, still open.
        self.rcp_open, _ = self.app.handle_dispatch(
            "ORDER-OPEN", [STAND_QUERY], "APRON-COORD", 2, "2026-08-22T09:00:00Z"
        )

    def tearDown(self) -> None:
        self.app.close_all()
        self._tmp.cleanup()

    def test_rollback_ruling_preserves_executed_and_blocks_revoked_continuation(self) -> None:
        snap, adjudication = self.app.rollback_and_adjudicate(expected_epoch=2, target_epoch=1)
        self.assertEqual(snap.epoch, 1)
        self.assertEqual(adjudication.revoked_zones, ("TOWER-OPS",))

        by_dispatch = {d.dispatch_id: d for d in adjudication.decisions}
        self.assertEqual(
            by_dispatch["ORDER-INFLIGHT"].decision,
            OrderDisposition.BLOCKED_AFTER_ROLLBACK.value,
        )
        self.assertEqual(by_dispatch["ORDER-INFLIGHT"].revoked_zones, ("TOWER-OPS",))
        self.assertEqual(
            by_dispatch["ORDER-EXECUTED"].decision,
            OrderDisposition.HISTORICAL_PRESERVED.value,
        )
        self.assertEqual(by_dispatch["ORDER-EXECUTED"].revoked_zones, ("TOWER-OPS",))
        self.assertTrue(by_dispatch["ORDER-EXECUTED"].receipt_preserved)
        self.assertEqual(by_dispatch["ORDER-OPEN"].decision, OrderDisposition.CONTINUABLE.value)
        self.assertEqual(by_dispatch["ORDER-OPEN"].revoked_zones, ())

        # Lifecycle stages applied.
        o1 = self.app.order_lifecycle.get_order(self.rcp_inflight.receipt_id)
        o2 = self.app.order_lifecycle.get_order(self.rcp_executed.receipt_id)
        o3 = self.app.order_lifecycle.get_order(self.rcp_open.receipt_id)
        self.assertEqual(o1.stage, OrderStage.HALTED.value)
        self.assertEqual(o1.disposition, OrderDisposition.BLOCKED_AFTER_ROLLBACK.value)
        self.assertEqual(o2.stage, OrderStage.EXECUTED.value)
        self.assertEqual(o2.disposition, OrderDisposition.HISTORICAL_PRESERVED.value)
        self.assertEqual(o3.stage, OrderStage.ISSUED.value)
        self.assertEqual(o3.disposition, OrderDisposition.CONTINUABLE.value)

        # Executed receipt archive is untouched: same epoch and proofs.
        archived = {r["receipt_id"]: r for r in self.app.receipts.list_receipts(limit=20)}
        saved_executed = archived[self.rcp_executed.receipt_id]
        self.assertEqual(saved_executed["epoch"], 2)
        self.assertEqual([p["notam_id"] for p in saved_executed["proofs"]], ["A1290/26-ACT"])
        self.assertEqual(saved_executed["verdict_code"], "VERIFIED_DISPATCH")
        saved_inflight = archived[self.rcp_inflight.receipt_id]
        self.assertEqual(saved_inflight["epoch"], 2)
        self.assertIn("A1290/26-ACT", [p["notam_id"] for p in saved_inflight["proofs"]])

        # Continuation gates enforce the ruling on every later passage attempt.
        c1 = self.app.continue_order(self.rcp_inflight.receipt_id)
        self.assertFalse(c1.allowed)
        self.assertEqual(c1.code, "ORDER_HALTED_AFTER_ROLLBACK")

        c2 = self.app.continue_order(self.rcp_executed.receipt_id)
        self.assertFalse(c2.allowed)
        self.assertEqual(c2.code, "ORDER_EXECUTED_RECORD_PRESERVED")

        c3 = self.app.continue_order(self.rcp_open.receipt_id, advance_to=OrderStage.RELEASED.value)
        self.assertTrue(c3.allowed)
        self.assertEqual(c3.code, "CONTINUE_RELEASE_ALLOWED")
        self.assertEqual(c3.stage, OrderStage.RELEASED.value)

        # The adjudication batch is persisted for audit.
        log = self.app.list_adjudications(limit=5)
        self.assertGreaterEqual(len(log), 1)
        self.assertEqual(log[0]["to_epoch"], 1)
        self.assertEqual(log[0]["counts"]["historical_preserved"], 1)
        self.assertEqual(log[0]["counts"]["blocked_after_rollback"], 1)

    def test_commit_revoking_zone_then_sweep_blocks_open_orders(self) -> None:
        # Instead of a pointer rollback, commit a stricter ACL that removes the
        # PASS-LEAD TOWER-OPS grant (zone收回 via policy submission).
        strict_acl = [r for r in self.base_acl if r["policy_id"] != "T-12"]
        strict_acl.append({"policy_id": "T-13", "directive": "BLOCK", "role": "PASS-LEAD", "zone": "TOWER-OPS"})
        self.app.commit_policy_mutation(
            RegistryMutation(expected_epoch=2, operator="atc-supv", reason="revoke tower zone", terminal_acl=strict_acl)
        )
        adj = self.app.adjudicate_current_orders()
        by_dispatch = {d.dispatch_id: d for d in adj.decisions}
        inflight = by_dispatch["ORDER-INFLIGHT"]
        self.assertEqual(
            inflight.decision,
            OrderDisposition.BLOCKED_AFTER_ROLLBACK.value,
        )
        self.assertTrue(any(code.startswith("ZONE_REVOKED:") for code in inflight.reason_codes))
        self.assertEqual(
            by_dispatch["ORDER-EXECUTED"].decision,
            OrderDisposition.HISTORICAL_PRESERVED.value,
        )
        # The sweep itself already halted the inflight order; the later gate
        # must refuse any further release rather than re-evaluating permissively.
        verdict = self.app.continue_order(self.rcp_inflight.receipt_id)
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.code, "ORDER_HALTED_AFTER_ROLLBACK")

    def test_lifecycle_persists_across_restart(self) -> None:
        db = Path(self._tmp.name) / "restart-order.db"
        app1 = create_apron_system(db)
        try:
            rcp, _ = app1.handle_dispatch("RESTART-O", [STAND_QUERY], "APRON-COORD", 2, "2026-08-22T09:00:00Z")
            app1.advance_order_stage(rcp.receipt_id, OrderStage.EXECUTED.value)
            rid = rcp.receipt_id
        finally:
            app1.close_all()

        app2 = create_apron_system(db)
        try:
            rec = app2.order_lifecycle.get_order(rid)
            self.assertIsNotNone(rec)
            self.assertEqual(rec.stage, OrderStage.EXECUTED.value)
            rows = app2.receipts.list_receipts(5)
            self.assertEqual(len(rows), 1)
        finally:
            app2.close_all()


class TestGovernanceHttpRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.app = create_apron_system(Path(self._tmp.name) / "http-gov.db")
        self.srv = start_apron_server("127.0.0.1", 0, self.app)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.app.close_all()
        self._tmp.cleanup()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _get(self, path: str) -> tuple[int, dict]:
        with urllib.request.urlopen(f"{self.base}{path}", timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_acl_precheck_route_enforces_signoff_and_matches_dispatch(self) -> None:
        status, pre = self._post(
            "/api/apron/acl",
            {
                "zone": "FUEL-FARM",
                "role": "MAINT-INSPECTOR",
                "badge_level": 1,
                "as_of_utc": "2026-08-22T09:00:00Z",
                "adhoc_acl": UNSIGNED_FUEL_GRANT,
            },
        )
        self.assertEqual(status, 200)
        self.assertFalse(pre["granted"])
        self.assertEqual(pre["rejected_authorizations"][0]["reason"], "UNSIGNED_TEMP_GRANT_PROTECTED_ZONE")

        status, full_pre = self._post(
            "/api/apron/precheck",
            {
                "dispatch_id": "HTTP-PRE-FUEL",
                "messages": [FUEL_QUERY],
                "role": "MAINT-INSPECTOR",
                "badge_level": 1,
                "as_of_utc": "2026-08-22T09:00:00Z",
                "adhoc_acl": UNSIGNED_FUEL_GRANT,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(full_pre["held"])
        self.assertEqual(full_pre["verdict_code"], "TERMINAL_ACL_BLOCKED")

        status, disp = self._post(
            "/api/apron/dispatch",
            {
                "dispatch_id": "HTTP-DISP-FUEL",
                "messages": [FUEL_QUERY],
                "role": "MAINT-INSPECTOR",
                "badge_level": 1,
                "as_of_utc": "2026-08-22T09:00:00Z",
                "adhoc_acl": UNSIGNED_FUEL_GRANT,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(disp["verdict_code"], full_pre["verdict_code"])
        self.assertEqual(disp["isolated_notams"], full_pre["isolated_notams"])

        # Alias entry path delivers the same zone verdict.
        status, alias_pre = self._post(
            "/api/apron/passage/precheck",
            {
                "zone": "TOWER-OPS",
                "role": "MAINT-INSPECTOR",
                "badge_level": 1,
                "adhoc_acl": UNSIGNED_TOWER_GRANT,
            },
        )
        self.assertEqual(status, 200)
        self.assertFalse(alias_pre["granted"])
        self.assertEqual(alias_pre["rejected_authorizations"][0]["reason"], "UNSIGNED_TEMP_GRANT_PROTECTED_ZONE")

    def test_http_order_progress_continue_and_rollback_ruling(self) -> None:
        # Submit epoch 2 opening TOWER-OPS to PASS-LEAD via the commit route.
        _, health = self._get("/healthz")
        base_acl = list(self.app.registry.live_snapshot().terminal_acl)
        status, committed = self._post(
            "/api/apron/registry/commit",
            {
                "expected_epoch": health["epoch"],
                "operator": "http-supv",
                "reason": "open tower for pass-lead",
                "terminal_acl": base_acl
                + [{"policy_id": "T-12", "directive": "GRANT", "role": "PASS-LEAD", "zone": "TOWER-OPS", "min_badge": 1}],
            },
        )
        self.assertEqual(status, 200)
        epoch2 = committed["epoch"]

        status, r1 = self._post(
            "/api/apron/dispatch",
            {"dispatch_id": "HTTP-O1", "messages": [TOWER_QUERY], "role": "PASS-LEAD", "badge_level": 1,
             "as_of_utc": "2026-08-22T09:00:00Z"},
        )
        self.assertEqual(status, 200)
        self.assertFalse(r1["held"])
        rid1 = r1["receipt_id"]

        status, r2 = self._post(
            "/api/apron/dispatch",
            {"dispatch_id": "HTTP-O2", "messages": [TOWER_QUERY], "role": "PASS-LEAD", "badge_level": 1,
             "as_of_utc": "2026-08-22T09:05:00Z"},
        )
        rid2 = r2["receipt_id"]
        status, advanced = self._post(
            "/api/apron/orders/advance", {"receipt_id": rid2, "stage": "EXECUTED", "actor": "http-crew"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(advanced["order"]["stage"], "EXECUTED")

        status, orders = self._get("/api/apron/orders?limit=20")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(orders["count"], 2)

        # Roll back epoch2 -> epoch1 through the HTTP route; adjudication rides along.
        status, rb = self._post(
            "/api/apron/registry/rollback", {"expected_epoch": epoch2, "target_epoch": 1}
        )
        self.assertEqual(status, 200)
        self.assertEqual(rb["epoch"], 1)
        decisions = {d["dispatch_id"]: d["decision"] for d in rb["adjudication"]["decisions"]}
        self.assertEqual(decisions["HTTP-O1"], "BLOCKED_AFTER_ROLLBACK")
        self.assertEqual(decisions["HTTP-O2"], "HISTORICAL_PRESERVED")

        status, cont = self._post("/api/apron/orders/continue", {"receipt_id": rid1})
        self.assertEqual(status, 200)
        self.assertFalse(cont["allowed"])
        self.assertEqual(cont["code"], "ORDER_HALTED_AFTER_ROLLBACK")

        # Stale rollback over HTTP maps to 409.
        status, conflict = self._post(
            "/api/apron/registry/rollback", {"expected_epoch": 99, "target_epoch": 1}
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"], "EPOCH_LOCK_CONFLICT")

        # Routes manifest now includes the governance endpoints.
        _, routes = self._get("/routes")
        paths = {r["path"] for r in routes["routes"]}
        for path in (
            "/api/apron/precheck",
            "/api/apron/registry/rollback",
            "/api/apron/orders",
            "/api/apron/orders/advance",
            "/api/apron/orders/continue",
            "/api/apron/orders/adjudicate",
        ):
            self.assertIn(path, paths)


if __name__ == "__main__":
    unittest.main()
