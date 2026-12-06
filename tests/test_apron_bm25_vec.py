"""Unit tests for apron_bm25_vec module."""

from __future__ import annotations

from decimal import Decimal, getcontext
import math
import unittest

from airport_atc_rag.airport_rule_registry import RegistrySnapshot
from airport_atc_rag.apron_bm25_vec import ApronBm25VecService, ApronBulletinDoc


def _snap(p_hash: str, rrf_k: int = 52) -> RegistrySnapshot:
    return RegistrySnapshot(
        epoch=1,
        airfield_code="ZBAA-SRCH",
        policy_hash=p_hash,
        operator="test",
        committed_utc="2026-08-22T00:00:00Z",
        reason="search test",
        terminal_acl=(),
        scoring_cfg={"rrf_k_param": rrf_k, "bm25p_k1": 1.5, "bm25p_b": 0.75, "bm25p_delta": 1.0},
    )


class TestApronBm25Vec(unittest.TestCase):
    def setUp(self) -> None:
        self.docs = [
            ApronBulletinDoc("N-312", "STAND-312", "T1-DOM", "FOD", "STAND-312推出与翼尖净距", "确认无FOD外来物，TWY-B4翼尖净距≥7.5m，风速≥35kt加装轮挡。"),
            ApronBulletinDoc("N-DEICE", "DEICE-PAD-2", "T2-INTL", "DEICE", "DEICE-PAD-2慢车除冰规程", "Ⅱ型除冰液喷洒温度保持60—75℃，报告HOT保持时间。"),
            ApronBulletinDoc("N-FUEL", "FUEL-FARM", "FUEL-FARM", "FUEL", "机坪航油溢洒应急处置", "溢洒面积≥5㎡划定30m防爆警戒圈。"),
        ]

    def test_online_softmax_stability_against_decimal_reference(self) -> None:
        """Two-pass online softmax stays finite on ±550 logits and matches Decimal."""
        logits = [-550.0, 545.0, 550.0, -12.0]
        probs = ApronBm25VecService.online_softmax(logits)
        self.assertFalse(any(math.isnan(p) or math.isinf(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

        getcontext().prec = 60
        m = Decimal(max(logits))
        exps = [(Decimal(str(v)) - m).exp() for v in logits]
        denom = sum(exps)
        for p, ref in zip(probs, [float(e / denom) for e in exps]):
            self.assertLess(abs(p - ref), 1e-9)

    def test_rrf_rank_fusion_invariant_to_score_scaling(self) -> None:
        """Scaling BM25+ or CRC32 vector channel by 2000x leaves RRF order unchanged."""
        svc = ApronBm25VecService(_snap("s-1"))
        q_toks = ["STAND-312", "翼尖", "净距", "风速", "轮挡"]
        base = svc.retrieve("STAND-312 翼尖净距 风速轮挡", q_toks, ["STAND-312"], self.docs)
        scaled_lex = svc.retrieve("STAND-312 翼尖净距 风速轮挡", q_toks, ["STAND-312"], self.docs, lex_mult=2000.0)
        scaled_vec = svc.retrieve("STAND-312 翼尖净距 风速轮挡", q_toks, ["STAND-312"], self.docs, vec_mult=400.0)

        self.assertEqual([h.notam_id for h in base.hits], [h.notam_id for h in scaled_lex.hits])
        self.assertEqual([h.notam_id for h in base.hits], [h.notam_id for h in scaled_vec.hits])
        self.assertEqual(base.hits[0].notam_id, "N-312")

    def test_ips_propensity_discount_applied(self) -> None:
        svc = ApronBm25VecService(_snap("s-ips"))
        res = svc.retrieve("除冰液 温度 HOT", ["除冰", "温度", "HOT"], ["DEICE-PAD-2"], self.docs)
        self.assertEqual(res.hits[0].notam_id, "N-DEICE")
        for hit in res.hits:
            self.assertGreaterEqual(hit.ips_rrf, hit.rrf_val)

    def test_nonfinite_logits_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ApronBm25VecService.online_softmax([0.0, float("inf")])

    def test_registry_rotation_clears_search_cache(self) -> None:
        """Rotating policy_hash and rrf_k_param invalidates cached search scores."""
        svc = ApronBm25VecService(_snap("sr-1", rrf_k=52))
        r1 = svc.retrieve("STAND-312 轮挡", ["STAND-312", "轮挡"], ["STAND-312"], self.docs)
        r2 = svc.retrieve("STAND-312 轮挡", ["STAND-312", "轮挡"], ["STAND-312"], self.docs)
        self.assertFalse(r1.cache_reused)
        self.assertTrue(r2.cache_reused)

        svc.on_registry_rotate(_snap("sr-2", rrf_k=12))
        self.assertEqual(svc.invalidations, 1)
        r3 = svc.retrieve("STAND-312 轮挡", ["STAND-312", "轮挡"], ["STAND-312"], self.docs)
        self.assertFalse(r3.cache_reused)
        self.assertNotEqual(r3.hits[0].rrf_val, r1.hits[0].rrf_val)

    def test_empty_docs_returns_empty_hits(self) -> None:
        svc = ApronBm25VecService(_snap("s-empty"))
        res = svc.retrieve("STAND-312", ["STAND-312"], [], [])
        self.assertEqual(res.hits, ())


if __name__ == "__main__":
    unittest.main()
