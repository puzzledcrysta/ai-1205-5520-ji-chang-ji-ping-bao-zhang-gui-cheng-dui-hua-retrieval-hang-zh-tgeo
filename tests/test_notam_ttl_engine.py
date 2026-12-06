"""Unit tests for notam_ttl_engine module."""

from __future__ import annotations

import unittest

from airport_atc_rag.airport_rule_registry import RegistrySnapshot
from airport_atc_rag.core.apron_journal import NotamWindowOverlapError, TimezoneMissingError
from airport_atc_rag.notam_ttl_engine import NotamTtlEngineService


def _snap(p_hash: str, patches: dict | None = None) -> RegistrySnapshot:
    return RegistrySnapshot(
        epoch=1,
        airfield_code="ZBAA-TTL",
        policy_hash=p_hash,
        operator="test",
        committed_utc="2026-08-22T00:00:00Z",
        reason="ttl test",
        terminal_acl=(),
        notam_patches=patches or {},
    )


class TestNotamTtlEngine(unittest.TestCase):
    def test_half_open_utc_ttl_boundary_and_timezone_normalization(self) -> None:
        """Half-open [activate_utc, expire_utc) treats exact expire instant as expired."""
        svc = NotamTtlEngineService(_snap("p1"))
        bulletins = [
            {
                "notam_id": "N-100",
                "facility_id": "STAND-312",
                "serial": 1,
                "status": "ACTIVE",
                "activate_utc": "2026-08-22T08:00:00+08:00",  # == 00:00:00Z
                "expire_utc": "2026-08-23T00:00:00Z",
            }
        ]
        at_start = svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-22T00:00:00Z")
        self.assertEqual(at_start.active_notam_ids, ("N-100",))

        at_end = svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-23T00:00:00Z")
        self.assertEqual(at_end.active_notam_ids, ())
        self.assertEqual(at_end.dropped_notams["N-100"], "TTL_EXPIRED")

    def test_overlapping_active_notams_detected_and_latest_serial_selected(self) -> None:
        """Overlapping ACTIVE NOTAMs emit overlap alert and keep highest serial."""
        svc = NotamTtlEngineService(_snap("p2"))
        bulletins = [
            {
                "notam_id": "N-S1",
                "facility_id": "TWY-B4",
                "serial": 1,
                "status": "ACTIVE",
                "activate_utc": "2026-01-01T00:00:00Z",
                "expire_utc": "2026-12-01T00:00:00Z",
            },
            {
                "notam_id": "N-S2",
                "facility_id": "TWY-B4",
                "serial": 2,
                "status": "ACTIVE",
                "activate_utc": "2026-06-01T00:00:00Z",
                "expire_utc": "2027-01-01T00:00:00Z",
            },
        ]
        res = svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-22T00:00:00Z", strict_overlap=False)
        self.assertEqual(len(res.overlap_alerts), 1)
        self.assertEqual(res.active_notam_ids, ("N-S2",))
        self.assertEqual(res.dropped_notams["N-S1"], "OVERRIDDEN_BY_SERIAL_2")

        with self.assertRaises(NotamWindowOverlapError):
            svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-22T00:00:00Z", strict_overlap=True)

    def test_cancelled_and_expired_notams_dropped(self) -> None:
        svc = NotamTtlEngineService(_snap("p3"))
        bulletins = [
            {
                "notam_id": "N-CNL",
                "facility_id": "F1",
                "serial": 1,
                "status": "CANCELLED",
                "activate_utc": "2026-01-01T00:00:00Z",
                "expire_utc": "2027-01-01T00:00:00Z",
            },
            {
                "notam_id": "N-EXP",
                "facility_id": "F2",
                "serial": 1,
                "status": "EXPIRED",
                "activate_utc": "2026-01-01T00:00:00Z",
                "expire_utc": "2027-01-01T00:00:00Z",
            },
        ]
        res = svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-22T00:00:00Z")
        self.assertEqual(res.active_notam_ids, ())
        self.assertEqual(res.dropped_notams["N-CNL"], "NOTAM_CANCELLED")
        self.assertEqual(res.dropped_notams["N-EXP"], "NOTAM_EXPIRED")

    def test_not_yet_active_notam_dropped(self) -> None:
        svc = NotamTtlEngineService(_snap("p4"))
        bulletins = [
            {
                "notam_id": "N-FUT",
                "facility_id": "F3",
                "serial": 1,
                "status": "ACTIVE",
                "activate_utc": "2026-10-01T00:00:00Z",
                "expire_utc": "2027-01-01T00:00:00Z",
            }
        ]
        res = svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-22T00:00:00Z")
        self.assertEqual(res.dropped_notams["N-FUT"], "TTL_NOT_YET_ACTIVE")

    def test_registry_rotation_invalidates_ttl_cache(self) -> None:
        """Registry policy_hash rotation invalidates cached NOTAM TTL state."""
        svc = NotamTtlEngineService(_snap("ph-1"))
        bulletins = [
            {
                "notam_id": "N-77",
                "facility_id": "STAND-312",
                "serial": 1,
                "status": "ACTIVE",
                "activate_utc": "2026-01-01T00:00:00Z",
                "expire_utc": "2027-01-01T00:00:00Z",
            }
        ]
        r1 = svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-22T00:00:00Z")
        r2 = svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-22T00:00:00Z")
        self.assertFalse(r1.cache_reused)
        self.assertTrue(r2.cache_reused)

        svc.on_registry_rotate(_snap("ph-2", patches={"N-77": {"status": "CANCELLED"}}))
        self.assertEqual(svc.invalidations, 1)
        r3 = svc.filter_at_dispatch(bulletins, as_of_utc="2026-08-22T00:00:00Z")
        self.assertFalse(r3.cache_reused)
        self.assertEqual(r3.active_notam_ids, ())
        self.assertEqual(r3.dropped_notams["N-77"], "NOTAM_CANCELLED")

    def test_naive_timestamp_without_tz_raises(self) -> None:
        svc = NotamTtlEngineService(_snap("p6"))
        with self.assertRaises(TimezoneMissingError):
            svc.filter_at_dispatch([], as_of_utc="2026-08-22T00:00:00")


if __name__ == "__main__":
    unittest.main()
