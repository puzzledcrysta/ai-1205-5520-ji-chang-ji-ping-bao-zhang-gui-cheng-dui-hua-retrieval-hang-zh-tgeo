"""CLI entrypoints for airport_atc_rag."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import tempfile
from typing import Sequence

from . import create_apron_system, project_base_dir
from .airport_rule_registry import RegistryMutation
from .apron_rag_receipt import ApronRagReceiptService
from .core.apron_journal import ApronRuleError, load_json_asset


def run_demo_cli(args: argparse.Namespace) -> int:
    threads = load_json_asset(project_base_dir() / "sample_data" / "coordinator_threads.json")
    with tempfile.TemporaryDirectory() as tmp:
        db = args.db or str(Path(tmp) / "apron_demo.db")
        manifest = str(Path(tmp) / "apron_manifest.json")
        sys_app = create_apron_system(db_path=db, policy_path=args.config, manifest_path=manifest)
        try:
            items = []
            for th in threads:
                rcp, seq = sys_app.handle_dispatch(
                    dispatch_id=str(th["dispatch_id"]),
                    messages=th["messages"],
                    role=str(th["role"]),
                    badge_level=int(th["badge_level"]),
                    as_of_utc=str(th["as_of_utc"]),
                )
                row = ApronRagReceiptService.serialize(rcp)
                row["seq_no"] = seq
                items.append(row)
            snap = sys_app.registry.live_snapshot()
            print(
                json.dumps(
                    {
                        "mode": "demo",
                        "epoch": snap.epoch,
                        "policy_hash": snap.policy_hash,
                        "receipts": items,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        finally:
            sys_app.close_all()
    return 0


def run_degraded_cli(args: argparse.Namespace) -> int:
    cases = load_json_asset(project_base_dir() / "sample_data" / "degraded_apron_cases.json")
    with tempfile.TemporaryDirectory() as tmp:
        db = args.db or str(Path(tmp) / "apron_degraded.db")
        sys_app = create_apron_system(db_path=db, policy_path=args.config)
        try:
            outputs = []
            for case in cases:
                rcp, seq = sys_app.handle_dispatch(
                    dispatch_id=str(case["case_id"]),
                    messages=case["messages"],
                    role=str(case["role"]),
                    badge_level=int(case["badge_level"]),
                    as_of_utc=str(case["as_of_utc"]),
                    adhoc_acl=case.get("adhoc_acl", ()),
                )
                row = ApronRagReceiptService.serialize(rcp)
                row["seq_no"] = seq
                row["expected"] = case.get("expected", "")
                outputs.append(row)
            print(json.dumps({"mode": "degraded", "cases": outputs}, ensure_ascii=False, indent=2))
        finally:
            sys_app.close_all()
    return 0


def run_dispatch_cli(args: argparse.Namespace) -> int:
    msgs = [{"speaker": "coordinator", "text": m} for m in args.message]
    with tempfile.TemporaryDirectory() as tmp:
        db = args.db or str(Path(tmp) / "apron_dispatch.db")
        sys_app = create_apron_system(db_path=db, policy_path=args.config)
        try:
            rcp, seq = sys_app.handle_dispatch(
                dispatch_id=args.dispatch_id,
                messages=msgs,
                role=args.role,
                badge_level=args.badge,
                as_of_utc=args.as_of_utc,
            )
            payload = ApronRagReceiptService.serialize(rcp)
            payload["seq_no"] = seq
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        finally:
            sys_app.close_all()
    return 0


def run_commit_notam_cli(args: argparse.Namespace) -> int:
    db = args.db or os.environ.get("AIRPORT_RAG_DB", "/tmp/airport_atc_rag.db")
    sys_app = create_apron_system(db_path=db, policy_path=args.config)
    try:
        patches = json.loads(args.patches_json) if args.patches_json else None
        snap = sys_app.commit_policy_mutation(
            RegistryMutation(
                expected_epoch=args.expected_epoch,
                operator=args.operator,
                reason=args.reason,
                notam_patches=patches,
            )
        )
        print(
            json.dumps(
                {
                    "status": "COMMITTED",
                    "epoch": snap.epoch,
                    "policy_hash": snap.policy_hash,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except ApronRuleError as exc:
        print(json.dumps({"status": "CONFLICT", "err_code": exc.err_code, "detail": exc.detail}, ensure_ascii=False, indent=2))
        return 2
    finally:
        sys_app.close_all()


def run_receipts_cli(args: argparse.Namespace) -> int:
    db = args.db or os.environ.get("AIRPORT_RAG_DB", "/tmp/airport_atc_rag.db")
    svc = ApronRagReceiptService(db_path=db)
    try:
        rows = svc.list_receipts(limit=args.limit, policy_hash=args.policy_hash)
        print(json.dumps({"count": len(rows), "receipts": rows}, ensure_ascii=False, indent=2))
    finally:
        svc.close()
    return 0


def run_precheck_cli(args: argparse.Namespace) -> int:
    """Run the passage pre-check entry (zone verdict or full retrieval)."""
    db = args.db or os.environ.get("AIRPORT_RAG_DB", "/tmp/airport_atc_rag.db")
    with tempfile.TemporaryDirectory() as tmp:
        sys_app = create_apron_system(db_path=db if args.persist_db else str(Path(tmp) / "precheck.db"), policy_path=args.config)
        try:
            adhoc = json.loads(args.adhoc_json) if args.adhoc_json else ()
            messages = [{"speaker": "coordinator", "text": m} for m in args.message] if args.message else None
            result = sys_app.precheck_passage(
                zone=args.zone,
                role=args.role,
                badge_level=args.badge,
                adhoc_acl=adhoc,
                as_of_utc=args.as_of_utc,
                messages=messages,
                dispatch_id=args.dispatch_id,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        except ApronRuleError as exc:
            print(json.dumps({"status": "ERROR", "err_code": exc.err_code, "detail": exc.detail}, ensure_ascii=False, indent=2))
            return 2
        finally:
            sys_app.close_all()


def run_rollback_cli(args: argparse.Namespace) -> int:
    """Roll back the live rule epoch and adjudicate existing orders."""
    db = args.db or os.environ.get("AIRPORT_RAG_DB", "/tmp/airport_atc_rag.db")
    sys_app = create_apron_system(db_path=db, policy_path=args.config)
    try:
        snap, adjudication = sys_app.rollback_and_adjudicate(
            expected_epoch=args.expected_epoch,
            target_epoch=args.target_epoch,
        )
        print(
            json.dumps(
                {
                    "status": "ROLLED_BACK",
                    "epoch": snap.epoch,
                    "policy_hash": snap.policy_hash,
                    "adjudication": adjudication.to_dict(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except ApronRuleError as exc:
        print(json.dumps({"status": "CONFLICT", "err_code": exc.err_code, "detail": exc.detail}, ensure_ascii=False, indent=2))
        return 2
    finally:
        sys_app.close_all()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="airport-atc-rag", description="Airport Apron Dispatch RAG CLI")
    parser.add_argument("--db", default=None)
    parser.add_argument("--config", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_demo = sub.add_parser("demo", help="Run baseline apron dispatch threads")
    p_demo.set_defaults(fn=run_demo_cli)

    p_deg = sub.add_parser("degraded", help="Run terminal isolation, expired NOTAM, and OOD cases")
    p_deg.set_defaults(fn=run_degraded_cli)

    p_disp = sub.add_parser("dispatch", help="Run single multi-turn apron dispatch query")
    p_disp.add_argument("--dispatch-id", default="CLI-D1")
    p_disp.add_argument("--role", default="APRON-COORD")
    p_disp.add_argument("--badge", type=int, default=2)
    p_disp.add_argument("--as-of-utc", default="2026-08-22T09:00:00Z")
    p_disp.add_argument("--message", action="append", required=True)
    p_disp.set_defaults(fn=run_dispatch_cli)

    p_com = sub.add_parser("commit-notam", help="Commit NOTAM patch or terminal ACL epoch")
    p_com.add_argument("--expected-epoch", type=int, required=True)
    p_com.add_argument("--operator", default="apron-ops-lead")
    p_com.add_argument("--reason", default="cli notam update")
    p_com.add_argument("--patches-json", default=None)
    p_com.set_defaults(fn=run_commit_notam_cli)

    p_rec = sub.add_parser("receipts", help="Query archived apron dispatch receipts")
    p_rec.add_argument("--limit", type=int, default=10)
    p_rec.add_argument("--policy-hash", default=None)
    p_rec.set_defaults(fn=run_receipts_cli)

    p_pre = sub.add_parser("precheck", help="Passage pre-check (zone verdict or full retrieval)")
    p_pre.add_argument("--db", default=None)
    p_pre.add_argument("--config", default=None)
    p_pre.add_argument("--dispatch-id", default="CLI-PRECHECK")
    p_pre.add_argument("--zone", default="T2-INTL")
    p_pre.add_argument("--role", default="GROUND-HANDLER")
    p_pre.add_argument("--badge", type=int, default=1)
    p_pre.add_argument("--as-of-utc", default="2026-08-22T09:00:00Z")
    p_pre.add_argument("--adhoc-json", default=None, help="JSON list of ad-hoc ACL rules with sign-off fields")
    p_pre.add_argument("--message", action="append", default=None, help="Optional retrieval query; repeat for turns")
    p_pre.add_argument("--persist-db", action="store_true", help="Use --db instead of a temp database")
    p_pre.set_defaults(fn=run_precheck_cli)

    p_rb = sub.add_parser("rollback", help="Roll back live rule epoch and adjudicate old orders")
    p_rb.add_argument("--db", default=None)
    p_rb.add_argument("--config", default=None)
    p_rb.add_argument("--expected-epoch", type=int, required=True)
    p_rb.add_argument("--target-epoch", type=int, required=True)
    p_rb.set_defaults(fn=run_rollback_cli)

    ns = parser.parse_args(argv)
    return int(ns.fn(ns))


if __name__ == "__main__":
    raise SystemExit(main())
