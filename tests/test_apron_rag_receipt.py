"""Unit tests for apron_rag_receipt module."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from airport_atc_rag.airport_rule_registry.contracts import RegistrySnapshot
from airport_atc_rag.apron_bm25_vec.contracts import ApronSearchOutput
from airport_atc_rag.apron_intent_core.contracts import ResolvedApronIntent
from airport_atc_rag.apron_rag_receipt import ApronRagReceiptService
from airport_atc_rag.notam_ttl_engine.contracts import NotamTtlBatchResult
from airport_atc_rag.ramp_scope_acl.contracts import RampIsolationOutput
from airport_atc_rag.runway_span_verify.contracts import RunwaySpanVerdict, VerifiedNotamSpan


class TestApronRagReceipt(unittest.TestCase):
    def _snap(self, ep: int = 1, p_hash: str = "ph-rcp") -> RegistrySnapshot:
        return RegistrySnapshot(ep, "ZBAA-R", p_hash, "ops", "2026-08-22T00:00:00Z", "r", ())

    def _intent(self) -> ResolvedApronIntent:
        return ResolvedApronIntent(
            dispatch_id="R-1",
            last_utterance="翼尖净距多少？",
            standalone_text="STAND-312 翼尖净距多少？",
            facilities=("STAND-312",),
            coref_bindings={"该机位": "STAND-312"},
            hazard_tags=("FOD_AND_PUSHBACK",),
            search_tokens=("STAND-312", "翼尖"),
        )

    def test_verified_receipt_persisted_and_queried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = ApronRagReceiptService(Path(tmp) / "rcp1.db")
            try:
                snap = self._snap(2, "ph-ok")
                acl = RampIsolationOutput("ph-ok", False, ("A1188/26-ACT",), {}, {}, ())
                ttl = NotamTtlBatchResult("ph-ok", 1, False, ("A1188/26-ACT",), {}, ())
                srch = ApronSearchOutput("ph-ok", False, (), 0.4)
                span = RunwaySpanVerdict(
                    False,
                    "VERIFIED_DISPATCH",
                    0.88,
                    0.4,
                    spans=(VerifiedNotamSpan("A1188/26-ACT", 0, 12, "翼尖净距≥7.5m", ("翼尖",), 0.88),),
                )
                rcp, seq = svc.archive_dispatch("APRON-COORD", "2026-08-22T09:00:00Z", snap, self._intent(), acl, ttl, srch, span)
                self.assertEqual(seq, 1)
                self.assertFalse(rcp.held)
                self.assertIn("A1188/26-ACT@0:12", rcp.disposition_text)
                rows = svc.list_receipts(10, policy_hash="ph-ok")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["receipt_id"], rcp.receipt_id)
            finally:
                svc.close()

    def test_terminal_acl_blocked_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = ApronRagReceiptService(Path(tmp) / "rcp2.db")
            try:
                acl = RampIsolationOutput("ph-rcp", False, (), {"N-T2": "BLOCK_OVERRIDES_GRANT:T2-INTL"}, {}, ("blk",))
                ttl = NotamTtlBatchResult("ph-rcp", 1, False, (), {}, ())
                srch = ApronSearchOutput("ph-rcp", False, (), 1.0)
                span = RunwaySpanVerdict(True, "HOLD_NO_NOTAMS", 0.0, 1.0)
                rcp, _ = svc.archive_dispatch("GROUND-HANDLER", "2026-08-22T09:00:00Z", self._snap(), self._intent(), acl, ttl, srch, span)
                self.assertTrue(rcp.held)
                self.assertEqual(rcp.verdict_code, "TERMINAL_ACL_BLOCKED")
            finally:
                svc.close()

    def test_no_active_notam_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = ApronRagReceiptService(Path(tmp) / "rcp3.db")
            try:
                acl = RampIsolationOutput("ph-rcp", False, ("N-EXP",), {}, {}, ())
                ttl = NotamTtlBatchResult("ph-rcp", 1, False, (), {"N-EXP": "NOTAM_EXPIRED"}, ())
                srch = ApronSearchOutput("ph-rcp", False, (), 1.0)
                span = RunwaySpanVerdict(True, "HOLD_NO_NOTAMS", 0.0, 1.0)
                rcp, _ = svc.archive_dispatch("APRON-COORD", "2026-08-22T09:00:00Z", self._snap(), self._intent(), acl, ttl, srch, span)
                self.assertTrue(rcp.held)
                self.assertEqual(rcp.verdict_code, "NO_ACTIVE_NOTAM")
            finally:
                svc.close()

    def test_ood_hold_verdict_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = ApronRagReceiptService(Path(tmp) / "rcp4.db")
            try:
                acl = RampIsolationOutput("ph-rcp", False, ("N-1",), {}, {}, ())
                ttl = NotamTtlBatchResult("ph-rcp", 1, False, ("N-1",), {}, ())
                srch = ApronSearchOutput("ph-rcp", False, (), 0.99)
                span = RunwaySpanVerdict(True, "HOLD_DISPATCH_OOD", 0.11, 0.99)
                rcp, _ = svc.archive_dispatch("APRON-COORD", "2026-08-22T09:00:00Z", self._snap(), self._intent(), acl, ttl, srch, span)
                self.assertEqual(rcp.verdict_code, "HOLD_DISPATCH_OOD")
                self.assertIn("暂缓放行", rcp.disposition_text)
            finally:
                svc.close()

    def test_policy_hash_filtering_separates_epochs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = ApronRagReceiptService(Path(tmp) / "rcp5.db")
            try:
                acl = RampIsolationOutput("p", False, (), {}, {}, ())
                ttl = NotamTtlBatchResult("p", 1, False, (), {}, ())
                srch = ApronSearchOutput("p", False, (), 1.0)
                span = RunwaySpanVerdict(True, "HOLD_NO_NOTAMS", 0.0, 1.0)
                svc.archive_dispatch("APRON-COORD", "2026-08-22T09:00:00Z", self._snap(1, "ph-A"), self._intent(), acl, ttl, srch, span)
                svc.archive_dispatch("APRON-COORD", "2026-08-22T09:00:00Z", self._snap(2, "ph-B"), self._intent(), acl, ttl, srch, span)
                self.assertEqual(len(svc.list_receipts(10, policy_hash="ph-A")), 1)
                self.assertEqual(len(svc.list_receipts(10)), 2)
            finally:
                svc.close()

    def test_serialize_preserves_cache_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = ApronRagReceiptService(Path(tmp) / "rcp6.db")
            try:
                acl = RampIsolationOutput("ph-rcp", True, ("N-1",), {}, {}, ())
                ttl = NotamTtlBatchResult("ph-rcp", 1, True, ("N-1",), {}, ())
                srch = ApronSearchOutput("ph-rcp", True, (), 0.5)
                span = RunwaySpanVerdict(True, "HOLD_DISPATCH_LOW_EVIDENCE", 0.14, 0.5)
                rcp, _ = svc.archive_dispatch("APRON-COORD", "2026-08-22T09:00:00Z", self._snap(), self._intent(), acl, ttl, srch, span)
                d = ApronRagReceiptService.serialize(rcp)
                self.assertTrue(d["cache_trace"]["acl_cache"])
                self.assertEqual(d["facilities"], ["STAND-312"])
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
