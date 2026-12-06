"""Standard-library ThreadingHTTPServer JSON API for airport_atc_rag."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from . import AirportAtcRagSystem, create_apron_system
from .airport_rule_registry import RegistryMutation
from .apron_rag_receipt import ApronRagReceiptService
from .core.apron_journal import ApronRuleError, EpochLockConflict, StalePolicyVersion

ROUTES_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "desc": "Liveness and active policy hash"},
    {"method": "GET", "path": "/routes", "desc": "Registered JSON API endpoints"},
    {"method": "GET", "path": "/api/apron/registry/log", "desc": "List committed NOTAM/ACL epochs"},
    {"method": "POST", "path": "/api/apron/registry/commit", "desc": "Commit NOTAM/ACL update with epoch lock"},
    {"method": "POST", "path": "/api/apron/registry/rollback", "desc": "Roll back live epoch and adjudicate old orders"},
    {"method": "GET", "path": "/api/apron/receipts", "desc": "List archived dispatch receipts"},
    {"method": "GET", "path": "/api/apron/orders", "desc": "List dispatch-order lifecycle states"},
    {"method": "POST", "path": "/api/apron/orders/advance", "desc": "Advance order disposition progress (e.g. EXECUTED)"},
    {"method": "POST", "path": "/api/apron/orders/continue", "desc": "Live continuation/放行 gate against current policy"},
    {"method": "POST", "path": "/api/apron/orders/adjudicate", "desc": "Sweep-adjudicate old orders against current policy"},
    {"method": "POST", "path": "/api/apron/intent", "desc": "Resolve multi-turn apron coordinator query"},
    {"method": "POST", "path": "/api/apron/acl", "desc": "Passage pre-check BLOCK-first isolation (same verdict as dispatch)"},
    {"method": "POST", "path": "/api/apron/precheck", "desc": "Passage pre-check entry with optional full retrieval"},
    {"method": "POST", "path": "/api/apron/notams/active", "desc": "Filter active NOTAMs by UTC TTL"},
    {"method": "POST", "path": "/api/apron/dispatch", "desc": "Run full apron dispatch RAG pipeline"},
]


def start_apron_server(host: str, port: int, app: AirportAtcRagSystem) -> ThreadingHTTPServer:
    """Bind AirportAtcRagSystem routes onto a ThreadingHTTPServer."""

    def on_health(_qs: dict[str, list[str]], _body: dict[str, Any]) -> tuple[int, Any]:
        snap = app.registry.live_snapshot()
        return HTTPStatus.OK, {
            "status": "UP",
            "service": "airport_atc_rag",
            "epoch": snap.epoch,
            "policy_hash": snap.policy_hash,
        }

    def on_routes(_qs: dict[str, list[str]], _body: dict[str, Any]) -> tuple[int, Any]:
        return HTTPStatus.OK, {"routes": ROUTES_MANIFEST}

    def on_reg_log(_qs: dict[str, list[str]], _body: dict[str, Any]) -> tuple[int, Any]:
        rows = app.registry.history()
        return HTTPStatus.OK, {
            "history": [
                {
                    "epoch": r.epoch,
                    "airfield_code": r.airfield_code,
                    "policy_hash": r.policy_hash,
                    "operator": r.operator,
                    "committed_utc": r.committed_utc,
                    "reason": r.reason,
                    "is_current": r.is_current,
                }
                for r in rows
            ]
        }

    def on_receipts(qs: dict[str, list[str]], _body: dict[str, Any]) -> tuple[int, Any]:
        limit = int((qs.get("limit") or ["20"])[0])
        p_hash = (qs.get("policy_hash") or [None])[0]
        items = app.receipts.list_receipts(limit=limit, policy_hash=p_hash)
        return HTTPStatus.OK, {"count": len(items), "receipts": items}

    def on_intent(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        res = app.intent_core.resolve_messages(
            dispatch_id=str(body.get("dispatch_id", "HTTP-INTENT")),
            raw_messages=body.get("messages", []),
            pinned_facility=body.get("pinned_facility"),
        )
        return HTTPStatus.OK, {
            "dispatch_id": res.dispatch_id,
            "standalone_text": res.standalone_text,
            "facilities": list(res.facilities),
            "hazard_tags": list(res.hazard_tags),
            "coref_bindings": res.coref_bindings,
        }

    def _precheck_kwargs(body: dict[str, Any]) -> dict[str, Any]:
        return {
            "role": str(body.get("role", "GROUND-HANDLER")),
            "badge_level": int(body.get("badge_level", 1)),
            "adhoc_acl": body.get("adhoc_acl", ()),
            "as_of_utc": str(body.get("as_of_utc", "2026-08-22T09:00:00Z")),
        }

    def on_acl(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        # The passage pre-check shares the exact credential gate and decision
        # core with the formal dispatch answer.  When the payload carries
        # messages it also runs the full support retrieval and returns the
        # current disposition receipt.
        messages = body.get("messages")
        if messages:
            result = app.precheck_passage(
                zone=body.get("zone"),
                messages=messages,
                dispatch_id=str(body.get("dispatch_id", "HTTP-PRECHECK")),
                top_k=int(body.get("top_k", 4)),
                persist=bool(body.get("persist", False)),
                **_precheck_kwargs(body),
            )
            return HTTPStatus.OK, result

        result = app.check_passage_zone(
            str(body.get("zone", "T2-INTL")),
            role=str(body.get("role", "GROUND-HANDLER")),
            badge_level=int(body.get("badge_level", 1)),
            adhoc_acl=body.get("adhoc_acl", ()),
            as_of_utc=body.get("as_of_utc"),
        )
        return HTTPStatus.OK, result

    def on_precheck(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        result = app.precheck_passage(
            zone=body.get("zone"),
            messages=body.get("messages"),
            dispatch_id=str(body.get("dispatch_id", "HTTP-PRECHECK")),
            top_k=int(body.get("top_k", 4)),
            persist=bool(body.get("persist", False)),
            **_precheck_kwargs(body),
        )
        return HTTPStatus.OK, result

    def on_registry_rollback(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        snap, adjudication = app.rollback_and_adjudicate(
            expected_epoch=int(body["expected_epoch"]),
            target_epoch=int(body["target_epoch"]),
        )
        return HTTPStatus.OK, {
            "epoch": snap.epoch,
            "policy_hash": snap.policy_hash,
            "committed_utc": snap.committed_utc,
            "rollback": True,
            "adjudication": adjudication.to_dict(),
        }

    def on_orders_list(qs: dict[str, list[str]], _body: dict[str, Any]) -> tuple[int, Any]:
        limit = int((qs.get("limit") or ["50"])[0])
        stage = (qs.get("stage") or [None])[0]
        dispatch_id = (qs.get("dispatch_id") or [None])[0]
        receipt_id = (qs.get("receipt_id") or [None])[0]
        items = app.list_orders(limit=limit, stage=stage, dispatch_id=dispatch_id, receipt_id=receipt_id)
        return HTTPStatus.OK, {"count": len(items), "orders": items}

    def on_order_advance(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        ref = body.get("order_id") or body.get("receipt_id") or body.get("dispatch_id") or body.get("seq_no")
        if ref is None:
            raise ApronRuleError("ORDER_REF_REQUIRED", "provide order_id, receipt_id, dispatch_id or seq_no")
        order = app.advance_order_stage(
            ref,
            str(body.get("stage", "ISSUED")),
            actor=str(body.get("actor", "http-dispatcher")),
            note=str(body.get("note", "")),
        )
        return HTTPStatus.OK, {"order": order}

    def on_order_continue(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        ref = body.get("order_id") or body.get("receipt_id") or body.get("dispatch_id") or body.get("seq_no")
        if ref is None:
            raise ApronRuleError("ORDER_REF_REQUIRED", "provide order_id, receipt_id, dispatch_id or seq_no")
        verdict = app.continue_order(
            ref,
            as_of_utc=body.get("as_of_utc"),
            advance_to=body.get("advance_to"),
            actor=str(body.get("actor", "http-passage-gate")),
        )
        # Policy denials are structured business verdicts (200 + allowed=false),
        # not transport errors; unknown refs still surface as ApronRuleError.
        return HTTPStatus.OK, verdict.to_dict()

    def on_orders_adjudicate(_qs: dict[str, list[str]], _body: dict[str, Any]) -> tuple[int, Any]:
        adjudication = app.adjudicate_current_orders()
        return HTTPStatus.OK, {"adjudication": adjudication.to_dict()}

    def on_active_notams(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        as_of = str(body.get("as_of_utc", "2026-08-22T09:00:00Z"))
        snap = app.registry.live_snapshot()
        ttl = app.ttl_engine.filter_at_dispatch(
            app._bulletins,
            as_of_utc=as_of,
            policy_hash=snap.policy_hash,
        )
        return HTTPStatus.OK, {
            "dispatch_sec": ttl.dispatch_sec,
            "policy_hash": ttl.policy_hash,
            "active_notam_ids": list(ttl.active_notam_ids),
            "dropped_notams": ttl.dropped_notams,
        }

    def on_dispatch(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        rcp, seq = app.handle_dispatch(
            dispatch_id=str(body.get("dispatch_id", "HTTP-DISP")),
            messages=body.get("messages", []),
            role=str(body.get("role", "APRON-COORD")),
            badge_level=int(body.get("badge_level", 2)),
            as_of_utc=str(body.get("as_of_utc", "2026-08-22T09:00:00Z")),
            adhoc_acl=body.get("adhoc_acl", ()),
            top_k=int(body.get("top_k", 4)),
        )
        out = ApronRagReceiptService.serialize(rcp)
        out["seq_no"] = seq
        return HTTPStatus.OK, out

    def on_registry_commit(_qs: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, Any]:
        mut = RegistryMutation(
            expected_epoch=int(body["expected_epoch"]),
            operator=str(body.get("operator", "http-atc")),
            reason=str(body.get("reason", "http registry commit")),
            terminal_acl=body.get("terminal_acl"),
            notam_patches=body.get("notam_patches"),
            scoring_cfg=body.get("scoring_cfg"),
        )
        snap = app.commit_policy_mutation(mut)
        return HTTPStatus.OK, {
            "epoch": snap.epoch,
            "policy_hash": snap.policy_hash,
            "committed_utc": snap.committed_utc,
        }

    route_table: dict[tuple[str, str], Callable[[dict[str, list[str]], dict[str, Any]], tuple[int, Any]]] = {
        ("GET", "/healthz"): on_health,
        ("GET", "/routes"): on_routes,
        ("GET", "/api/apron/registry/log"): on_reg_log,
        ("GET", "/api/apron/receipts"): on_receipts,
        ("GET", "/api/apron/orders"): on_orders_list,
        ("POST", "/api/apron/intent"): on_intent,
        ("POST", "/api/apron/acl"): on_acl,
        ("POST", "/api/apron/precheck"): on_precheck,
        ("POST", "/api/apron/passage/precheck"): on_precheck,
        ("POST", "/api/apron/access/precheck"): on_precheck,
        ("POST", "/api/apron/notams/active"): on_active_notams,
        ("POST", "/api/apron/dispatch"): on_dispatch,
        ("POST", "/api/apron/registry/commit"): on_registry_commit,
        ("POST", "/api/apron/registry/rollback"): on_registry_rollback,
        ("POST", "/api/apron/orders/advance"): on_order_advance,
        ("POST", "/api/apron/orders/continue"): on_order_continue,
        ("POST", "/api/apron/orders/adjudicate"): on_orders_adjudicate,
    }

    class ApronHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _reply(self, status: int, data: Any) -> None:
            blob = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def _handle(self, method: str) -> None:
            parsed = urlparse(self.path)
            fn = route_table.get((method, parsed.path))
            if fn is None:
                self._reply(HTTPStatus.NOT_FOUND, {"error": "UNKNOWN_ENDPOINT", "path": parsed.path})
                return
            try:
                body: dict[str, Any] = {}
                if method == "POST":
                    size = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(size) if size > 0 else b"{}"
                    decoded = json.loads(raw.decode("utf-8"))
                    if not isinstance(decoded, dict):
                        raise ValueError("JSON payload must be an object")
                    body = decoded
                status, data = fn(parse_qs(parsed.query), body)
                self._reply(status, data)
            except EpochLockConflict as exc:
                self._reply(
                    HTTPStatus.CONFLICT,
                    {"error": exc.err_code, "expected_epoch": exc.expected_epoch, "live_epoch": exc.live_epoch},
                )
            except StalePolicyVersion as exc:
                self._reply(
                    HTTPStatus.CONFLICT,
                    {"error": exc.err_code, "expected_policy_hash": exc.expected_hash, "live_policy_hash": exc.live_hash},
                )
            except (ApronRuleError, ValueError, KeyError, json.JSONDecodeError) as exc:
                self._reply(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    return ThreadingHTTPServer((host, port), ApronHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Airport Apron RAG HTTP Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("AIRPORT_RAG_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("AIRPORT_RAG_DB", "/tmp/airport_atc_rag.db"))
    parser.add_argument("--config", default=os.environ.get("AIRPORT_RAG_CONFIG"))
    args = parser.parse_args(argv)

    app = create_apron_system(db_path=args.db, policy_path=args.config)
    srv = start_apron_server(args.host, args.port, app)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        app.close_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
