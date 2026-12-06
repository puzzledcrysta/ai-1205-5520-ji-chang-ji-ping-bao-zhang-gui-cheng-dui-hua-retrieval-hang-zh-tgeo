"""Unit tests for ramp_scope_acl module."""

from __future__ import annotations

import unittest

from airport_atc_rag.airport_rule_registry import RegistrySnapshot
from airport_atc_rag.ramp_scope_acl import (
    ApronOperatorCred,
    RampScopeAclService,
    TerminalAclRule,
)


def _snap(rules: list[dict], p_hash: str) -> RegistrySnapshot:
    return RegistrySnapshot(
        epoch=1,
        airfield_code="ZBAA-TEST",
        policy_hash=p_hash,
        operator="test",
        committed_utc="2026-08-22T00:00:00Z",
        reason="acl test",
        terminal_acl=tuple(rules),
    )


class TestRampScopeAcl(unittest.TestCase):
    def test_block_overrides_grant_regardless_of_rule_order(self) -> None:
        """Terminal BLOCK beats GRANT regardless of rule ordering."""
        grant_first = [
            {"policy_id": "G-1", "directive": "GRANT", "role": "GROUND-HANDLER", "zone": "T2-INTL", "min_badge": 1},
            {"policy_id": "B-1", "directive": "BLOCK", "role": "GROUND-HANDLER", "zone": "T2-INTL", "min_badge": 0},
        ]
        block_first = list(reversed(grant_first))

        svc_a = RampScopeAclService(_snap(grant_first, "h-a"))
        svc_b = RampScopeAclService(_snap(block_first, "h-b"))

        cred = ApronOperatorCred(role="GROUND-HANDLER", badge_level=3)
        va = svc_a.check_zone("T2-INTL", cred)
        vb = svc_b.check_zone("T2-INTL", cred)

        self.assertFalse(va.granted)
        self.assertFalse(vb.granted)
        self.assertEqual(va.reason, "BLOCK_OVERRIDES_GRANT")
        self.assertEqual(va.overridden_grants, vb.overridden_grants)
        self.assertEqual(va.blocking_policies, ("B-1",))

    def test_adhoc_grant_cannot_override_terminal_block(self) -> None:
        """Per-dispatch adhoc GRANT loses to registry BLOCK during NOTAM isolation."""
        rules = [
            {"policy_id": "REG-BLOCK", "directive": "BLOCK", "role": "GROUND-HANDLER", "zone": "T2-INTL", "min_badge": 0},
            {"policy_id": "REG-GRANT", "directive": "GRANT", "role": "GROUND-HANDLER", "zone": "T1-DOM", "min_badge": 1},
        ]
        svc = RampScopeAclService(_snap(rules, "h-1"))
        cred = ApronOperatorCred(
            role="GROUND-HANDLER",
            badge_level=1,
            adhoc_rules=(TerminalAclRule("ADHOC-G", "GRANT", "GROUND-HANDLER", "T2-INTL", 1),),
        )
        bulletins = [
            {"notam_id": "N-T2", "terminal_zone": "T2-INTL"},
            {"notam_id": "N-T1", "terminal_zone": "T1-DOM"},
        ]
        res = svc.isolate_notams(bulletins, cred)
        self.assertEqual(res.permitted_notam_ids, ("N-T1",))
        self.assertIn("N-T2", res.isolated_notams)
        self.assertTrue(any("ADHOC-G" in n for n in res.conflict_notes))

    def test_badge_level_insufficient_denied(self) -> None:
        rules = [{"policy_id": "G-TWR", "directive": "GRANT", "role": "TOWER-DISPATCH", "zone": "TOWER-OPS", "min_badge": 3}]
        svc = RampScopeAclService(_snap(rules, "h-b"))
        v_low = svc.check_zone("TOWER-OPS", ApronOperatorCred("TOWER-DISPATCH", 2))
        v_ok = svc.check_zone("TOWER-OPS", ApronOperatorCred("TOWER-DISPATCH", 3))
        self.assertFalse(v_low.granted)
        self.assertEqual(v_low.reason, "BADGE_LEVEL_INSUFFICIENT")
        self.assertTrue(v_ok.granted)

    def test_default_terminal_isolated_when_unmapped(self) -> None:
        svc = RampScopeAclService(_snap([], "h-emp"))
        v = svc.check_zone("CARGO-WEST", ApronOperatorCred("APRON-COORD", 2))
        self.assertFalse(v.granted)
        self.assertEqual(v.reason, "DEFAULT_TERMINAL_ISOLATED")

    def test_policy_hash_rotation_invalidates_acl_cache(self) -> None:
        """Rotating registry policy_hash invalidates cached terminal isolation."""
        s1 = _snap([{"policy_id": "G1", "directive": "GRANT", "role": "APRON-COORD", "zone": "T1-DOM", "min_badge": 1}], "ph-1")
        svc = RampScopeAclService(s1)
        cred = ApronOperatorCred("APRON-COORD", 2)
        docs = [{"notam_id": "N1", "terminal_zone": "T1-DOM"}, {"notam_id": "N2", "terminal_zone": "T2-INTL"}]

        r1 = svc.isolate_notams(docs, cred)
        r2 = svc.isolate_notams(docs, cred)
        self.assertFalse(r1.cache_reused)
        self.assertTrue(r2.cache_reused)
        self.assertEqual(r2.permitted_notam_ids, ("N1",))

        s2 = _snap(
            [
                {"policy_id": "G1", "directive": "GRANT", "role": "APRON-COORD", "zone": "T1-DOM", "min_badge": 1},
                {"policy_id": "G2", "directive": "GRANT", "role": "APRON-COORD", "zone": "T2-INTL", "min_badge": 2},
            ],
            "ph-2",
        )
        svc.on_registry_rotate(s2)
        self.assertEqual(svc.invalidations, 1)
        r3 = svc.isolate_notams(docs, cred)
        self.assertFalse(r3.cache_reused)
        self.assertEqual(r3.permitted_notam_ids, ("N1", "N2"))

    def test_invalid_directive_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            RampScopeAclService(_snap([{"policy_id": "BAD", "directive": "PASS", "role": "*", "zone": "*"}], "h"))


if __name__ == "__main__":
    unittest.main()
