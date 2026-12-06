"""Unit tests for apron_intent_core module."""

from __future__ import annotations

import unittest

from airport_atc_rag.apron_intent_core import (
    ApronIntentCoreService,
    ApronQueryBundle,
    CoordinatorMessage,
)


class TestApronIntentCore(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = ApronIntentCoreService()

    def test_stand_anaphora_resolves_across_turns(self) -> None:
        bundle = ApronQueryBundle(
            dispatch_id="A-1",
            messages=[
                CoordinatorMessage("coordinator", "国内航班准备推出STAND-312机位，机坪有阵风。"),
                CoordinatorMessage("coordinator", "该机位风速轮挡限制和FOD检查要求？"),
            ],
        )
        res = self.svc.resolve_bundle(bundle)
        self.assertIn("STAND-312", res.facilities)
        self.assertEqual(res.coref_bindings.get("该机位"), "STAND-312")
        self.assertIn("FOD_AND_PUSHBACK", res.hazard_tags)

    def test_alias_resolves_deicing_pad_and_runway(self) -> None:
        res = self.svc.resolve_messages(
            "A-2",
            ["宽体机进二号除冰坪准备除冰", "该除冰坪除冰液温度范围？"],
        )
        self.assertIn("DEICE-PAD-2", res.facilities)
        self.assertIn("DEICING_HOLD", res.hazard_tags)

    def test_cjk_adjacent_icao_runway_code_extracted(self) -> None:
        res = self.svc.resolve_messages(
            "A-3",
            ["西跑道RWY-18L/36R的二类低能见度运行RVR门槛是多少？"],
        )
        self.assertIn("RWY-18L/36R", res.facilities)
        self.assertIn("LOW_VIS_CAT_II", res.hazard_tags)

    def test_type_specific_anaphora_selects_taxiway_over_stand(self) -> None:
        res = self.svc.resolve_messages(
            "A-4",
            [
                "先经过TWY-B4滑行道。",
                "再停靠STAND-312机位。",
                "那条滑行道翼尖净距是多少？",
            ],
        )
        self.assertEqual(res.coref_bindings.get("那条滑行道"), "TWY-B4")

    def test_pinned_facility_fallback(self) -> None:
        res = self.svc.resolve_messages("A-5", ["航油溢洒应急警戒圈半径？"], pinned_facility="FUEL-FARM")
        self.assertIn("FUEL-FARM", res.facilities)
        self.assertIn("FUEL_SPILL", res.hazard_tags)

    def test_empty_messages_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.resolve_bundle(ApronQueryBundle("A-ERR", []))


if __name__ == "__main__":
    unittest.main()
