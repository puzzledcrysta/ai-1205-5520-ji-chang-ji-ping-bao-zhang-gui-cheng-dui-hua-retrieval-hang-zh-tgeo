"""Unit tests for runway_span_verify module."""

from __future__ import annotations

import unittest

from airport_atc_rag.airport_rule_registry import RegistrySnapshot
from airport_atc_rag.runway_span_verify import RunwaySpanVerifyService, SpanVerifyCandidate


def _snap(temp: float = 1.3) -> RegistrySnapshot:
    return RegistrySnapshot(
        epoch=1,
        airfield_code="ZBAA-SPAN",
        policy_hash="ph-span",
        operator="test",
        committed_utc="2026-08-22T00:00:00Z",
        reason="span test",
        terminal_acl=(),
        scoring_cfg={
            "softmax_temp": temp,
            "ood_prob_floor": 0.22,
            "ood_overlap_floor": 0.14,
            "ood_entropy_cap": 0.96,
        },
    )


class TestRunwaySpanVerify(unittest.TestCase):
    def test_nfkc_cjk_icao_symbol_offset_fidelity(self) -> None:
        """Raw [lo:hi] slice matches exact clause despite ℃/㎡/fullwidth NFKC expansion."""
        raw = "①\u3000溢洒面积≥５㎡时划定30m防爆圈；②　DEICE-PAD-2除冰液温度须保持在６０—７５℃，并向塔台报告HOT时刻。"
        lo, hi, clause, matched = RunwaySpanVerifyService.ground_clause(
            raw, ["DEICE-PAD-2", "除冰", "60", "75", "hot"]
        )
        self.assertEqual(raw[lo:hi], clause)
        self.assertIn("６０—７５℃", clause)
        self.assertIn("②", clause)
        self.assertNotIn("①", clause)
        self.assertTrue(len(matched) >= 2)

    def test_bracket_and_emoji_preceding_runway_clause(self) -> None:
        """Preceding emoji and fullwidth brackets preserve exact RWY-18L/36R slice."""
        raw = "🛫优先保障；【塔台受控】当RVR<350m时启动RWY-18L/36R二类低能见度运行。"
        lo, hi, clause, _ = RunwaySpanVerifyService.ground_clause(raw, ["RVR", "RWY-18L/36R", "低能见度"])
        self.assertEqual(raw[lo:hi], clause)
        self.assertTrue(clause.startswith("【塔台受控】"))
        self.assertTrue(clause.endswith("低能见度运行。"))

    def test_temperature_calibration_reduces_ece(self) -> None:
        """Temperature scaling lowers Expected Calibration Error on sharp logits."""
        logits = [[4.6, 0.2], [4.2, 0.3], [3.9, 0.5], [4.4, 0.1], [3.8, 0.7]]
        outcomes = [1, 0, 1, 0, 1]
        raw_p = [RunwaySpanVerifyService.calibrate(l, 1.0)[0] for l in logits]
        cal_p = [RunwaySpanVerifyService.calibrate(l, 4.5)[0] for l in logits]
        self.assertLess(
            RunwaySpanVerifyService.expected_ece(cal_p, outcomes),
            RunwaySpanVerifyService.expected_ece(raw_p, outcomes),
        )

    def test_ood_query_holds_dispatch_with_zero_spans(self) -> None:
        """Unrelated OOD query yields HOLD_DISPATCH_OOD without fabricated proofs."""
        svc = RunwaySpanVerifyService(_snap())
        cands = [
            SpanVerifyCandidate("N-1", "① 翼尖净距≥7.5m。", 0.036, 0.54, 0.0),
            SpanVerifyCandidate("N-2", "② 除冰液60—75℃。", 0.031, 0.46, 0.01),
        ]
        verdict = svc.verify(cands, ["咖啡厅", "积分", "营业时间"], entropy_ratio=0.98)
        self.assertTrue(verdict.held)
        self.assertEqual(verdict.verdict_code, "HOLD_DISPATCH_OOD")
        self.assertEqual(verdict.spans, ())

    def test_high_support_verifies_dispatch(self) -> None:
        svc = RunwaySpanVerifyService(_snap())
        cands = [
            SpanVerifyCandidate("N-312", "① 确认无FOD；② 翼尖净距≥7.5m，风速≥35kt加装轮挡。", 0.045, 0.76, 0.65),
            SpanVerifyCandidate("N-FUEL", "① 航油溢洒警戒圈。", 0.02, 0.24, 0.04),
        ]
        verdict = svc.verify(cands, ["翼尖", "净距", "轮挡"], entropy_ratio=0.45)
        self.assertFalse(verdict.held)
        self.assertEqual(verdict.verdict_code, "VERIFIED_DISPATCH")
        self.assertEqual(len(verdict.spans), 1)

    def test_empty_candidates_hold(self) -> None:
        svc = RunwaySpanVerifyService(_snap())
        verdict = svc.verify([], ["STAND-312"], entropy_ratio=1.0)
        self.assertTrue(verdict.held)
        self.assertEqual(verdict.verdict_code, "HOLD_NO_NOTAMS")


if __name__ == "__main__":
    unittest.main()
