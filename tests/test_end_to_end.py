"""End-to-end tests for airport_atc_rag pipeline, cross-module invalidation, CLI, and HTTP server."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from airport_atc_rag import create_apron_system
from airport_atc_rag.airport_rule_registry import RegistryMutation
from airport_atc_rag.cli import main as cli_main
from airport_atc_rag.server import start_apron_server


class TestEndToEndAirportAtcRag(unittest.TestCase):
    def test_full_pipeline_drops_expired_cancelled_and_grounds_active_notam(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_apron_system(Path(tmp) / "e2e.db")
            try:
                rcp, seq = app.handle_dispatch(
                    dispatch_id="E2E-A1",
                    messages=[
                        "国内航班推出STAND-312机位。",
                        "该机位翼尖净距和风速轮挡限制是什么，还关闭吗？",
                    ],
                    role="APRON-COORD",
                    badge_level=2,
                    as_of_utc="2026-08-22T09:00:00Z",
                )
                self.assertGreaterEqual(seq, 1)
                self.assertFalse(rcp.held)
                self.assertIn("A1042/26-EXP", rcp.dropped_notams)
                self.assertIn("A1205/26-CNL", rcp.dropped_notams)
                proof_ids = [p.notam_id for p in rcp.proofs]
                self.assertIn("A1188/26-ACT", proof_ids)
                self.assertNotIn("A1042/26-EXP", proof_ids)
            finally:
                app.close_all()

    def test_cross_module_policy_hash_rotation_invalidates_three_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "rot.db"
            manifest = Path(tmp) / "manifest.json"
            app = create_apron_system(db, manifest_path=manifest)
            try:
                r1, _ = app.handle_dispatch(
                    dispatch_id="ROT-1",
                    messages=["T2国际区DEICE-PAD-2除冰液温度范围？"],
                    role="APRON-COORD",
                    badge_level=2,
                    as_of_utc="2026-08-22T09:00:00Z",
                )
                self.assertFalse(r1.held)
                r2, _ = app.handle_dispatch(
                    dispatch_id="ROT-1",
                    messages=["T2国际区DEICE-PAD-2除冰液温度范围？"],
                    role="APRON-COORD",
                    badge_level=2,
                    as_of_utc="2026-08-22T09:00:00Z",
                )
                self.assertTrue(r2.cache_trace["acl_cache"])
                self.assertTrue(r2.cache_trace["ttl_cache"])
                self.assertTrue(r2.cache_trace["search_cache"])

                new_snap = app.commit_policy_mutation(
                    RegistryMutation(
                        expected_epoch=1,
                        operator="atc-supv",
                        reason="cancel DEICE-PAD-2 NOTAM",
                        notam_patches={"A1315/26-ACT": {"status": "CANCELLED"}},
                    )
                )
                self.assertEqual(new_snap.epoch, 2)
                self.assertEqual(app.ramp_acl.invalidations, 1)
                self.assertEqual(app.ttl_engine.invalidations, 1)
                self.assertEqual(app.bm25_vec.invalidations, 1)

                r3, _ = app.handle_dispatch(
                    dispatch_id="ROT-1",
                    messages=["T2国际区DEICE-PAD-2除冰液温度范围？"],
                    role="APRON-COORD",
                    badge_level=2,
                    as_of_utc="2026-08-22T09:00:00Z",
                )
                self.assertFalse(r3.cache_trace["ttl_cache"])
                self.assertEqual(r3.epoch, 2)
                self.assertIn("A1315/26-ACT", r3.dropped_notams)
            finally:
                app.close_all()

    def test_ground_handler_isolated_from_t2_and_tower(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_apron_system(Path(tmp) / "iso.db")
            try:
                rcp, _ = app.handle_dispatch(
                    dispatch_id="ISO-1",
                    messages=["请查T2国际区DEICE-PAD-2和RWY-18L/36R低能见度运行规程。"],
                    role="GROUND-HANDLER",
                    badge_level=1,
                    as_of_utc="2026-08-22T10:00:00Z",
                    adhoc_acl=[{"policy_id": "TMP-G", "directive": "GRANT", "role": "GROUND-HANDLER", "zone": "T2-INTL"}],
                )
                self.assertIn("A1315/26-ACT", rcp.isolated_notams)
                self.assertIn("A1290/26-ACT", rcp.isolated_notams)
                proof_ids = [p.notam_id for p in rcp.proofs]
                self.assertNotIn("A1315/26-ACT", proof_ids)
                self.assertNotIn("A1290/26-ACT", proof_ids)
            finally:
                app.close_all()

    def test_cli_demo_and_degraded_commands(self) -> None:
        out_demo = io.StringIO()
        with redirect_stdout(out_demo):
            rc1 = cli_main(["demo"])
        self.assertEqual(rc1, 0)
        d1 = json.loads(out_demo.getvalue())
        self.assertEqual(d1["mode"], "demo")
        self.assertEqual(len(d1["receipts"]), 2)

        out_deg = io.StringIO()
        with redirect_stdout(out_deg):
            rc2 = cli_main(["degraded"])
        self.assertEqual(rc2, 0)
        d2 = json.loads(out_deg.getvalue())
        self.assertEqual(d2["mode"], "degraded")
        self.assertEqual(len(d2["cases"]), 3)
        self.assertTrue(d2["cases"][2]["held"])

    def test_http_server_routes_dispatch_and_epoch_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_apron_system(Path(tmp) / "http.db")
            srv = start_apron_server("127.0.0.1", 0, app)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                    h = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(h["status"], "UP")

                with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                    rt = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(rt["routes"]), 8)

                req = urllib.request.Request(
                    f"{base}/api/apron/dispatch",
                    data=json.dumps({
                        "dispatch_id": "HTTP-A1",
                        "messages": ["STAND-312翼尖净距和风速轮挡限制？"],
                        "role": "APRON-COORD",
                        "badge_level": 2,
                        "as_of_utc": "2026-08-22T09:00:00Z",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(res["held"])
                self.assertEqual(res["verdict_code"], "VERIFIED_DISPATCH")

                bad = urllib.request.Request(
                    f"{base}/api/apron/registry/commit",
                    data=json.dumps({"expected_epoch": 88, "operator": "stale", "reason": "fail"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                    urllib.request.urlopen(bad, timeout=3)
                self.assertEqual(err_ctx.exception.code, 409)
            finally:
                srv.shutdown()
                srv.server_close()
                app.close_all()

    def test_wal_persists_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "persist.db"
            a1 = create_apron_system(db)
            a1.commit_policy_mutation(RegistryMutation(expected_epoch=1, operator="atc", reason="e2"))
            _, seq = a1.handle_dispatch("P-1", ["STAND-312轮挡要求？"], "APRON-COORD", 2, "2026-08-22T09:00:00Z")
            self.assertEqual(seq, 1)
            a1.close_all()

            a2 = create_apron_system(db)
            try:
                self.assertEqual(a2.registry.live_snapshot().epoch, 2)
                rows = a2.receipts.list_receipts(5)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["epoch"], 2)
            finally:
                a2.close_all()


if __name__ == "__main__":
    unittest.main()
