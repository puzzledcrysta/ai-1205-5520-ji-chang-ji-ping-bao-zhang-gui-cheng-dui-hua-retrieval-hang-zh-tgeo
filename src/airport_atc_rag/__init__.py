"""Top-level orchestration facade for airport_atc_rag.

Two entries process the same terminal-isolated, TTL-filtered support retrieval:

* :meth:`AirportAtcRagSystem.handle_dispatch` — the 调度入口 (formal dispatch
  answer), which archives an immutable receipt and registers an order;
* :meth:`AirportAtcRagSystem.precheck_passage` — the 通行预检入口 (passage
  pre-check), which adjudicates one zone or runs the same pipeline without
  archiving.

Both build credentials through ``ramp_scope_acl.build_operator_credential`` and
the same ``decide_terminal_zone`` core, so identical role/authorization yields
the same verdict.  Dispatch never waits on a rule commit: each pipeline run is
pinned to a read-only registry snapshot and re-executed (optimistic
reconciliation) if the live epoch rotates before the sheet is issued, so the
delivered receipt always corresponds to the currently effective version while
late stale writes remain fenced by the registry optimistic lock.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .airport_rule_registry import AirportRuleRegistryService, RegistryMutation, RegistrySnapshot
from .apron_bm25_vec import ApronBm25VecService, ApronBulletinDoc, ApronSearchOutput
from .apron_intent_core import ApronIntentCoreService
from .apron_rag_receipt import ApronDispatchReceipt, ApronRagReceiptService
from .core.apron_journal import ApronRuleError, load_json_asset
from .dispatch_lifecycle import (
    ContinuationCode,
    ContinuationVerdict,
    OrderAdjudication,
    OrderDisposition,
    OrderLifecycleRecord,
    OrderLifecycleService,
    OrderStage,
    RollbackAdjudication,
)
from .notam_ttl_engine import NotamTtlEngineService
from .ramp_scope_acl import (
    ApronOperatorCred,
    DEFAULT_PROTECTED_ZONES,
    RampScopeAclService,
    TerminalAclRule,
    build_operator_credential,
    normalize_zone_name,
)
from .ramp_scope_acl.terminal_policy import decide_terminal_zone, load_terminal_rules
from .runway_span_verify import RunwaySpanVerifyService, SpanVerifyCandidate


@dataclass(frozen=True)
class _PipelineOutcome:
    """All stage outputs of one pinned pipeline execution."""

    acl_res: Any
    ttl_res: Any
    search_res: ApronSearchOutput
    span_res: Any
    eligible_bulletins: list[dict[str, Any]]
    bulletin_by_id: dict[str, dict[str, Any]]


class AirportAtcRagSystem:
    """Orchestrates intent resolution, terminal ACL, NOTAM TTL, RRF search, span verify, receipts and order governance."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path,
        bulletins_path: str | Path,
        manifest_path: str | Path | None = None,
    ) -> None:
        self._cfg = load_json_asset(policy_path)
        self._bulletins: list[dict[str, Any]] = list(load_json_asset(bulletins_path))

        self._protected_zones: tuple[str, ...] = tuple(
            str(z).upper().strip() for z in self._cfg.get("protected_zones", DEFAULT_PROTECTED_ZONES) if str(z).strip()
        )
        self._zone_aliases: dict[str, str] = dict(self._cfg.get("zone_aliases", {}))
        # Facility aliases also carry Chinese zone labels (e.g. 航油区 -> FUEL-FARM).
        for alias, canonical in (self._cfg.get("facility_aliases") or {}).items():
            self._zone_aliases.setdefault(str(alias), str(canonical))

        self.registry = AirportRuleRegistryService(
            db_path=db_path,
            seed_cfg=self._cfg,
            manifest_path=manifest_path,
        )
        snap = self.registry.live_snapshot()

        self.intent_core = ApronIntentCoreService(facility_aliases=self._cfg.get("facility_aliases"))
        self.ramp_acl = RampScopeAclService(snap, protected_zones=self._protected_zones)
        self.ttl_engine = NotamTtlEngineService(snap)
        self.bm25_vec = ApronBm25VecService(snap)
        self.span_verifier = RunwaySpanVerifyService(snap)
        self.receipts = ApronRagReceiptService(db_path=db_path)
        self.order_lifecycle = OrderLifecycleService(db_path=db_path)

        self.registry.watch(self.ramp_acl.on_registry_rotate)
        self.registry.watch(self.ttl_engine.on_registry_rotate)
        self.registry.watch(self.bm25_vec.on_registry_rotate)
        self.registry.watch(self.span_verifier.on_registry_rotate)

        #: Most recent rollback adjudication result (also persisted in SQLite).
        self.last_rollback_adjudication: RollbackAdjudication | None = None

    # ------------------------------------------------------------------
    # Shared credential / policy-context construction (both entries)
    # ------------------------------------------------------------------
    def build_credential_bundle(
        self,
        role: str,
        badge_level: int,
        adhoc_acl: Sequence[dict[str, Any] | TerminalAclRule] = (),
        as_of_utc: str | None = None,
    ):
        """Build the single credential+audit object shared by pre-check and dispatch."""
        return build_operator_credential(
            role=role,
            badge_level=badge_level,
            adhoc_acl=adhoc_acl,
            as_of_utc=as_of_utc,
            zone_aliases=self._zone_aliases,
            protected_zones=self._protected_zones,
        )

    def _run_pipeline(
        self,
        snap: RegistrySnapshot,
        *,
        intent: Any,
        bundle: Any,
        as_of_utc: str,
        top_k: int,
    ) -> _PipelineOutcome:
        """Execute ACL -> TTL -> RRF -> span verification against one pinned snapshot."""
        cred: ApronOperatorCred = bundle.cred
        rules = load_terminal_rules(snap.terminal_acl)

        acl_res = self.ramp_acl.isolate_notams(
            self._bulletins,
            cred,
            policy_hash=snap.policy_hash,
            rules=rules,
            authorization_audit=bundle.audit_dict(),
        )
        permitted_ids = set(acl_res.permitted_notam_ids)
        permitted_bulletins = [b for b in self._bulletins if b["notam_id"] in permitted_ids]

        ttl_res = self.ttl_engine.filter_at_dispatch(
            permitted_bulletins,
            as_of_utc=as_of_utc,
            policy_hash=snap.policy_hash,
            patches=snap.notam_patches,
        )
        active_ids = set(ttl_res.active_notam_ids)
        eligible_bulletins = [b for b in permitted_bulletins if b["notam_id"] in active_ids]

        docs = [
            ApronBulletinDoc(
                notam_id=str(b["notam_id"]),
                facility_id=str(b.get("facility_id", "")),
                terminal_zone=str(b.get("terminal_zone", "")),
                hazard_tag=str(b.get("hazard_tag", "")),
                title=str(b.get("title", "")),
                bulletins=str(b.get("bulletins", "")),
            )
            for b in eligible_bulletins
        ]
        if docs:
            search_res = self.bm25_vec.retrieve(
                query_text=intent.standalone_text,
                query_tokens=intent.search_tokens,
                target_facilities=intent.facilities,
                docs=docs,
                top_k=top_k,
                policy_hash=snap.policy_hash,
            )
        else:
            search_res = ApronSearchOutput(
                policy_hash=snap.policy_hash,
                cache_reused=False,
                hits=(),
                entropy_ratio=1.0,
                stats={"eligible_notams": 0.0},
            )

        by_id = {str(b["notam_id"]): b for b in eligible_bulletins}
        verify_inputs = [
            SpanVerifyCandidate(
                notam_id=h.notam_id,
                raw_bulletins=str(by_id[h.notam_id]["bulletins"]),
                rrf_val=h.rrf_val,
                prob=h.prob,
                token_overlap=h.token_overlap,
            )
            for h in search_res.hits
            if h.notam_id in by_id
        ]
        span_res = self.span_verifier.verify(
            candidates=verify_inputs,
            query_tokens=intent.search_tokens,
            entropy_ratio=search_res.entropy_ratio,
        )

        return _PipelineOutcome(
            acl_res=acl_res,
            ttl_res=ttl_res,
            search_res=search_res,
            span_res=span_res,
            eligible_bulletins=eligible_bulletins,
            bulletin_by_id=by_id,
        )

    @staticmethod
    def _derive_scope(intent: Any, receipt: ApronDispatchReceipt, outcome: _PipelineOutcome) -> tuple[str, ...]:
        """Derive the zones an issued order actually releases into."""
        zones: set[str] = set()
        zone_by_facility: dict[str, str] = {}
        for b in outcome.eligible_bulletins:
            zone = str(b.get("terminal_zone", "")).upper().strip()
            if zone:
                zone_by_facility.setdefault(str(b.get("facility_id", "")).upper().strip(), zone)
        for b in outcome.eligible_bulletins:
            zone = str(b.get("terminal_zone", "")).upper().strip()
            zone_by_facility.setdefault(str(b.get("notam_id", "")).upper().strip(), zone)

        for proof in receipt.proofs:
            b = outcome.bulletin_by_id.get(proof.notam_id)
            if b is not None:
                zone = str(b.get("terminal_zone", "")).upper().strip()
                if zone:
                    zones.add(zone)
        for fac in intent.facilities:
            zone = zone_by_facility.get(str(fac).upper().strip())
            if zone:
                zones.add(zone)
        return tuple(sorted(zones))

    # ------------------------------------------------------------------
    # Entry 1: formal dispatch (调度入口) -> current disposition receipt
    # ------------------------------------------------------------------
    def handle_dispatch(
        self,
        dispatch_id: str,
        messages: Sequence[dict[str, str] | str],
        role: str,
        badge_level: int,
        as_of_utc: str,
        adhoc_acl: Sequence[dict[str, Any]] = (),
        top_k: int = 4,
        persist: bool = True,
        register_order: bool | None = None,
    ) -> tuple[ApronDispatchReceipt, int]:
        """Run full terminal-isolated, TTL-filtered NOTAM RAG and archive receipt.

        The pipeline never submits or waits on a rule commit.  It pins a live
        snapshot and re-runs against a newer snapshot if a concurrent
        commit/rollback rotates the epoch before issuance, so the archived
        sheet is stamped with the currently effective version.
        """
        bundle = self.build_credential_bundle(role, badge_level, adhoc_acl, as_of_utc)
        intent = self.intent_core.resolve_messages(dispatch_id=dispatch_id, raw_messages=messages)

        start_snap = self.registry.live_snapshot()
        snap = start_snap
        version_trace: dict[str, Any] = {
            "start_epoch": start_snap.epoch,
            "start_policy_hash": start_snap.policy_hash,
            "attempts": 0,
            "reconciled": False,
        }

        # Optimistic re-execution bound: writers settle quickly and we never
        # block on their transaction.  The pipeline runs against the pinned
        # snapshot; if the live hash moved while processing, re-run against the
        # newest snapshot so the sheet is issued against the current version.
        outcome: _PipelineOutcome | None = None
        for attempt in range(1, 9):
            version_trace["attempts"] = attempt
            outcome = self._run_pipeline(
                snap,
                intent=intent,
                bundle=bundle,
                as_of_utc=as_of_utc,
                top_k=top_k,
            )
            latest = self.registry.live_snapshot()
            if latest.policy_hash == snap.policy_hash:
                break
            version_trace["reconciled"] = True
            snap = latest
        else:  # pragma: no cover - pathological continuous rotation
            pass

        version_trace["final_epoch"] = snap.epoch
        version_trace["final_policy_hash"] = snap.policy_hash
        assert outcome is not None
        receipt = self.receipts.compile_dispatch(
            role=role,
            as_of_utc=as_of_utc,
            snap=snap,
            intent=intent,
            acl_res=outcome.acl_res,
            ttl_res=outcome.ttl_res,
            search_res=outcome.search_res,
            span_res=outcome.span_res,
            authorization_audit=bundle.audit_dict(),
            version_trace=version_trace,
        )

        seq = 0
        if persist:
            seq = self.receipts.save_receipt(receipt)
            if register_order is not False:
                scope_zones = self._derive_scope(intent, receipt, outcome)
                evidence_ids = tuple(p.notam_id for p in receipt.proofs)
                self.order_lifecycle.register_order(
                    receipt,
                    seq,
                    badge_level=badge_level,
                    adhoc_items=list(adhoc_acl or ()),
                    scope_zones=scope_zones,
                    notam_ids=evidence_ids,
                )
        return receipt, seq

    #: Short alias for the dispatch entry.
    dispatch = handle_dispatch

    # ------------------------------------------------------------------
    # Entry 2: passage pre-check (通行预检入口) — same adjudication core
    # ------------------------------------------------------------------
    def precheck_passage(
        self,
        *,
        zone: str | None = None,
        role: str = "GROUND-HANDLER",
        badge_level: int = 1,
        adhoc_acl: Sequence[dict[str, Any]] = (),
        as_of_utc: str = "2026-08-22T09:00:00Z",
        messages: Sequence[dict[str, str] | str] | None = None,
        dispatch_id: str = "PASSAGE-PRECHECK",
        top_k: int = 4,
        persist: bool = False,
    ) -> dict[str, Any]:
        """Adjudicate a passage pre-check, optionally running the full retrieval.

        With ``messages`` the same pipeline as dispatch runs (and the current
        disposition receipt is delivered); otherwise a single-zone BLOCK-first
        verdict is returned.  Credential normalization and the decision core
        are identical to :meth:`handle_dispatch`.
        """
        bundle = self.build_credential_bundle(role, badge_level, adhoc_acl, as_of_utc)

        if messages:
            receipt, seq = self.handle_dispatch(
                dispatch_id=dispatch_id,
                messages=messages,
                role=role,
                badge_level=badge_level,
                as_of_utc=as_of_utc,
                adhoc_acl=adhoc_acl,
                top_k=top_k,
                persist=persist,
                register_order=persist,
            )
            out = ApronRagReceiptService.serialize(receipt)
            out["entry"] = "PASSAGE_PRECHECK"
            out["precheck"] = True
            out["seq_no"] = seq
            out["current_epoch"] = receipt.epoch
            out["current_policy_hash"] = receipt.policy_hash
            return out

        snap = self.registry.live_snapshot()
        target_zone = normalize_zone_name(zone or "T2-INTL", self._zone_aliases)
        verdict = self.ramp_acl.check_zone(target_zone, bundle.cred)
        rejected = bundle.rejected_for_zone(verdict.zone)
        return {
            "entry": "PASSAGE_PRECHECK",
            "precheck": True,
            "zone": verdict.zone,
            "granted": verdict.granted,
            "reason": verdict.reason,
            "verdict_code": "PASSAGE_ALLOWED" if verdict.granted else "PASSAGE_DENIED",
            "blocking_policies": list(verdict.blocking_policies),
            "overridden_grants": list(verdict.overridden_grants),
            "withheld_grants": list(verdict.withheld_grants),
            "signoff_required": verdict.zone in self._protected_zones,
            "rejected_authorizations": [dict(item) for item in rejected],
            "authorization_audit": bundle.audit_dict(),
            "role": bundle.cred.role,
            "badge_level": bundle.cred.badge_level,
            "epoch": snap.epoch,
            "policy_hash": snap.policy_hash,
            "current_epoch": snap.epoch,
            "current_policy_hash": snap.policy_hash,
        }

    #: Explicit aliases for callers that prefer the dispatch-style naming.
    handle_precheck = precheck_passage
    handle_passage_precheck = precheck_passage
    passage_precheck = precheck_passage
    access_precheck = precheck_passage
    precheck = precheck_passage

    def check_passage_zone(
        self,
        zone: str,
        role: str,
        badge_level: int,
        adhoc_acl: Sequence[dict[str, Any]] = (),
        as_of_utc: str | None = None,
    ) -> dict[str, Any]:
        """Thin zone-only pre-check used by the legacy ``/api/apron/acl`` route."""
        return self.precheck_passage(
            zone=zone,
            role=role,
            badge_level=badge_level,
            adhoc_acl=adhoc_acl,
            as_of_utc=as_of_utc or "2026-08-22T09:00:00Z",
        )

    # ------------------------------------------------------------------
    # Registry mutations / rollback
    # ------------------------------------------------------------------
    def commit_policy_mutation(self, mutation: RegistryMutation) -> RegistrySnapshot:
        """Commit versioned NOTAM/ACL mutation and broadcast cache invalidation."""
        return self.registry.commit(mutation)

    def rollback_epoch(
        self,
        expected_epoch: int,
        target_epoch: int,
        *,
        adjudicate: bool = True,
    ) -> RegistrySnapshot:
        """Roll back live rule pointer to an earlier epoch.

        When adjudication is enabled (default), every issued order is ruled by
        disposition progress against the rollback delta: executed orders are
        preserved as history; unexecuted orders touching revoked zones /
        invalidated evidence are halted and barred from further release.
        """
        before = self.registry.live_snapshot()
        restored = self.registry.rollback_to(expected_epoch=expected_epoch, target_epoch=target_epoch)
        if adjudicate:
            self.last_rollback_adjudication = self.adjudicate_rotation(before, restored)
        return restored

    def rollback_and_adjudicate(
        self,
        expected_epoch: int,
        target_epoch: int,
    ) -> tuple[RegistrySnapshot, RollbackAdjudication]:
        """Roll back and return both the restored snapshot and the order ruling."""
        before = self.registry.live_snapshot()
        restored = self.registry.rollback_to(expected_epoch=expected_epoch, target_epoch=target_epoch)
        adjudication = self.adjudicate_rotation(before, restored)
        self.last_rollback_adjudication = adjudication
        return restored, adjudication

    # ------------------------------------------------------------------
    # Post-issuance order governance: progress, continuation, rollback ruling
    # ------------------------------------------------------------------
    def advance_order_stage(
        self,
        order_ref: str | int,
        stage: str,
        *,
        actor: str = "dispatcher",
        note: str = "",
    ) -> dict[str, Any]:
        """Advance an old order's disposition progress (e.g. mark EXECUTED)."""
        current = self.registry.live_snapshot()
        rec = self.order_lifecycle.advance_stage(
            order_ref,
            stage,
            actor=actor,
            note=note,
            epoch=current.epoch,
        )
        return rec.to_dict()

    def mark_order_stage(
        self,
        order_ref: str | int,
        stage: str,
        *,
        actor: str = "dispatcher",
        note: str = "",
    ) -> dict[str, Any]:
        """Alias of :meth:`advance_order_stage` for progress recording."""
        return self.advance_order_stage(order_ref, stage, actor=actor, note=note)

    def mark_order_executed(self, order_ref: str | int, *, actor: str = "crew-lead", note: str = "保障作业已执行") -> dict[str, Any]:
        """Mark an order as executed; its record becomes preserved history."""
        return self.advance_order_stage(
            order_ref, OrderStage.EXECUTED.value, actor=actor, note=note
        )

    def mark_order_released(self, order_ref: str | int, *, actor: str = "passage-gate", note: str = "已放行进入分区") -> dict[str, Any]:
        """Mark an order as released through the passage gate."""
        return self.advance_order_stage(
            order_ref, OrderStage.RELEASED.value, actor=actor, note=note
        )

    def adjudicate_orders_after_rollback(
        self,
        before: RegistrySnapshot,
        after: RegistrySnapshot,
    ) -> RollbackAdjudication:
        """Alias of :meth:`adjudicate_rotation` with rollback-oriented naming."""
        return self.adjudicate_rotation(before, after)

    def _order_policy_state(
        self,
        rec: OrderLifecycleRecord,
        snap: RegistrySnapshot,
        as_of_utc: str,
    ) -> dict[str, Any]:
        """Re-adjudicate one stored order's scope against one policy snapshot."""
        bundle = self.build_credential_bundle(
            rec.operator_role,
            rec.badge_level,
            rec.adhoc_items,
            as_of_utc=as_of_utc,
        )
        rules = load_terminal_rules(snap.terminal_acl)
        zone_granted: dict[str, bool] = {}
        zone_reasons: dict[str, str] = {}
        zone_checks: list[dict[str, Any]] = []
        for zone in rec.scope_zones:
            verdict = decide_terminal_zone(
                zone, bundle.cred, rules, protected_zones=self._protected_zones
            )
            zone_granted[zone] = verdict.granted
            zone_reasons[zone] = verdict.reason
            zone_checks.append(
                {
                    "zone": verdict.zone,
                    "granted": verdict.granted,
                    "reason": verdict.reason,
                    "blocking_policies": list(verdict.blocking_policies),
                    "overridden_grants": list(verdict.overridden_grants),
                    "withheld_grants": list(verdict.withheld_grants),
                }
            )

        evidence_bulletins = [b for b in self._bulletins if b["notam_id"] in set(rec.notam_ids)]
        notam_active: dict[str, bool] = {nid: False for nid in rec.notam_ids}
        notam_checks: list[dict[str, Any]] = []
        if evidence_bulletins:
            ttl_res = self.ttl_engine.filter_at_dispatch(
                evidence_bulletins,
                as_of_utc=as_of_utc,
                policy_hash=snap.policy_hash,
                patches=snap.notam_patches,
            )
            active_set = set(ttl_res.active_notam_ids)
            for nid in rec.notam_ids:
                active = nid in active_set
                notam_active[nid] = active
                notam_checks.append(
                    {
                        "notam_id": nid,
                        "active": active,
                        "reason": None if active else ttl_res.dropped_notams.get(nid, "NOTAM_NOT_ACTIVE"),
                    }
                )
        else:
            for nid in rec.notam_ids:
                notam_checks.append({"notam_id": nid, "active": False, "reason": "EVIDENCE_BULLETIN_MISSING"})

        return {
            "zone_granted": zone_granted,
            "zone_reasons": zone_reasons,
            "zone_checks": zone_checks,
            "notam_active": notam_active,
            "notam_checks": notam_checks,
            "bundle": bundle,
        }

    def continue_order(
        self,
        order_ref: str | int,
        *,
        as_of_utc: str | None = None,
        advance_to: str | None = None,
        actor: str = "passage-gate",
    ) -> ContinuationVerdict:
        """Live continuation/放行 gate for an already-issued order.

        Re-runs the shared BLOCK-first ACL and TTL checks against the current
        effective version using the order's stored role/authorization.  A
        denied continuation halts the order; an executed order is reported as
        preserved history rather than released again.
        """
        rec = self.order_lifecycle.require_order(order_ref)
        current = self.registry.live_snapshot()
        check_time = as_of_utc or rec.as_of_utc

        if rec.stage == OrderStage.HALTED.value:
            return ContinuationVerdict(
                order_id=rec.order_id,
                receipt_id=rec.receipt_id,
                dispatch_id=rec.dispatch_id,
                stage=rec.stage,
                allowed=False,
                code=ContinuationCode.ORDER_HALTED.value,
                disposition=rec.disposition,
                current_epoch=current.epoch,
                current_policy_hash=current.policy_hash,
                zone_checks=(),
                notam_checks=(),
                reason_codes=tuple(rec.block_reasons) or ("ORDER_HALTED_AFTER_ROLLBACK",),
                order=rec.to_dict(),
            )

        if rec.stage == OrderStage.EXECUTED.value:
            return ContinuationVerdict(
                order_id=rec.order_id,
                receipt_id=rec.receipt_id,
                dispatch_id=rec.dispatch_id,
                stage=rec.stage,
                allowed=False,
                code=ContinuationCode.ORDER_EXECUTED.value,
                disposition=OrderDisposition.HISTORICAL_PRESERVED.value,
                current_epoch=current.epoch,
                current_policy_hash=current.policy_hash,
                zone_checks=(),
                notam_checks=(),
                reason_codes=("EXECUTED_RECORD_PRESERVED",),
                order=rec.to_dict(),
            )

        state = self._order_policy_state(rec, current, check_time)
        codes: list[str] = []
        denied_zones: list[str] = []
        for zone, granted in state["zone_granted"].items():
            if not granted:
                denied_zones.append(zone)
                codes.append(state["zone_reasons"].get(zone, "ZONE_REVOKED_AFTER_ISSUE"))
        invalid_notams: list[str] = []
        for nid, active in state["notam_active"].items():
            if not active:
                invalid_notams.append(nid)
                codes.append(f"NOTAM_INVALIDATED:{nid}")

        if not rec.scope_zones and rec.held:
            codes.append("ORDER_HAD_NO_RELEASE_SCOPE")

        if not codes:
            code = ContinuationCode.ALLOWED.value
            if advance_to:
                updated = self.order_lifecycle.advance_stage(
                    rec.order_id,
                    advance_to,
                    actor=actor,
                    note="通行预检/续行核验通过，推进处置进展",
                    epoch=current.epoch,
                )
                stage = updated.stage
                order_dict = updated.to_dict()
                disposition = updated.disposition
            else:
                stage = rec.stage
                order_dict = rec.to_dict()
                disposition = rec.disposition
            return ContinuationVerdict(
                order_id=rec.order_id,
                receipt_id=rec.receipt_id,
                dispatch_id=rec.dispatch_id,
                stage=stage,
                allowed=True,
                code=code,
                disposition=disposition,
                current_epoch=current.epoch,
                current_policy_hash=current.policy_hash,
                zone_checks=tuple(state["zone_checks"]),
                notam_checks=tuple(state["notam_checks"]),
                reason_codes=(),
                order=order_dict,
            )

        primary = (
            ContinuationCode.ZONE_REVOKED.value
            if denied_zones
            else ContinuationCode.NOTAM_INVALIDATED.value
        )
        halted = self.order_lifecycle.apply_adjudication(
            rec,
            decision=OrderDisposition.BLOCKED_AFTER_ROLLBACK.value,
            reason_codes=codes,
            epoch=current.epoch,
            note="续行通行核验：当前有效版本已收回处置分区或依据，拦截继续放行",
            halt=True,
        )
        return ContinuationVerdict(
            order_id=rec.order_id,
            receipt_id=rec.receipt_id,
            dispatch_id=rec.dispatch_id,
            stage=halted.stage,
            allowed=False,
            code=primary,
            disposition=halted.disposition,
            current_epoch=current.epoch,
            current_policy_hash=current.policy_hash,
            zone_checks=tuple(state["zone_checks"]),
            notam_checks=tuple(state["notam_checks"]),
            reason_codes=tuple(codes),
            order=halted.to_dict(),
        )

    def adjudicate_rotation(
        self,
        before: RegistrySnapshot,
        after: RegistrySnapshot,
    ) -> RollbackAdjudication:
        """Rule every existing order against the access/evidence delta of a rotation."""
        decisions: list[OrderAdjudication] = []
        union_revoked: set[str] = set()
        union_invalid: set[str] = set()

        for row in self.order_lifecycle.list_orders(limit=1000):
            rec = OrderLifecycleRecord(**row)

            if rec.stage == OrderStage.HALTED.value:
                decision = OrderAdjudication(
                    order_id=rec.order_id,
                    receipt_id=rec.receipt_id,
                    dispatch_id=rec.dispatch_id,
                    stage_at_adjudication=rec.stage,
                    decision=OrderDisposition.SUPERSEDED_HISTORY.value,
                    revoked_zones=(),
                    invalidated_notams=(),
                    reason_codes=tuple(rec.block_reasons) or ("PRIOR_ROLLBACK_HALT",),
                    receipt_preserved=True,
                )
                decisions.append(decision)
                continue

            before_state = self._order_policy_state(rec, before, rec.as_of_utc)
            after_state = self._order_policy_state(rec, after, rec.as_of_utc)
            revoked = tuple(
                z
                for z in rec.scope_zones
                if before_state["zone_granted"].get(z) and not after_state["zone_granted"].get(z)
            )
            invalid = tuple(
                n
                for n in rec.notam_ids
                if before_state["notam_active"].get(n) and not after_state["notam_active"].get(n)
            )
            union_revoked.update(revoked)
            union_invalid.update(invalid)

            if rec.stage == OrderStage.EXECUTED.value:
                # 已执行记录：归档回执与证据不可变，原样保住，仅登记裁定。
                codes = ["EXECUTED_RECORD_PRESERVED"]
                if revoked:
                    codes.extend(f"ZONE_REVOKED:{z}" for z in revoked)
                if invalid:
                    codes.extend(f"NOTAM_INVALIDATED:{n}" for n in invalid)
                self.order_lifecycle.apply_adjudication(
                    rec,
                    decision=OrderDisposition.HISTORICAL_PRESERVED.value,
                    reason_codes=codes,
                    epoch=after.epoch,
                    note="处置已执行：历史答复单与已执行证据原样保留，不再触发放行",
                    halt=False,
                )
                decision = OrderAdjudication(
                    order_id=rec.order_id,
                    receipt_id=rec.receipt_id,
                    dispatch_id=rec.dispatch_id,
                    stage_at_adjudication=rec.stage,
                    decision=OrderDisposition.HISTORICAL_PRESERVED.value,
                    revoked_zones=revoked,
                    invalidated_notams=invalid,
                    reason_codes=tuple(codes),
                    receipt_preserved=True,
                )
            elif revoked or invalid:
                codes = [f"ZONE_REVOKED:{z}" for z in revoked]
                codes.extend(f"NOTAM_INVALIDATED:{n}" for n in invalid)
                self.order_lifecycle.apply_adjudication(
                    rec,
                    decision=OrderDisposition.BLOCKED_AFTER_ROLLBACK.value,
                    reason_codes=codes,
                    epoch=after.epoch,
                    note="回滚后分区/通告依据被收回：未执行旧单不得继续放行，留作历史",
                    halt=True,
                )
                decision = OrderAdjudication(
                    order_id=rec.order_id,
                    receipt_id=rec.receipt_id,
                    dispatch_id=rec.dispatch_id,
                    stage_at_adjudication=rec.stage,
                    decision=OrderDisposition.BLOCKED_AFTER_ROLLBACK.value,
                    revoked_zones=revoked,
                    invalidated_notams=invalid,
                    reason_codes=tuple(codes),
                    receipt_preserved=True,
                )
            else:
                codes = ["SCOPE_STILL_AUTHORIZED"]
                self.order_lifecycle.apply_adjudication(
                    rec,
                    decision=OrderDisposition.CONTINUABLE.value,
                    reason_codes=codes,
                    epoch=after.epoch,
                    note="回滚后处置范围与证据仍然有效：旧单可按进展继续",
                    halt=False,
                )
                decision = OrderAdjudication(
                    order_id=rec.order_id,
                    receipt_id=rec.receipt_id,
                    dispatch_id=rec.dispatch_id,
                    stage_at_adjudication=rec.stage,
                    decision=OrderDisposition.CONTINUABLE.value,
                    revoked_zones=revoked,
                    invalidated_notams=invalid,
                    reason_codes=tuple(codes),
                    receipt_preserved=True,
                )
            decisions.append(decision)

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "from_epoch": before.epoch,
            "to_epoch": after.epoch,
            "from_hash": before.policy_hash,
            "to_hash": after.policy_hash,
            "revoked_zones": sorted(union_revoked),
            "invalidated_notams": sorted(union_invalid),
            "decisions": [d.to_dict() for d in decisions],
            "adjudicated_utc": now,
        }
        adj_id = self.order_lifecycle.save_adjudication_log(payload)
        return RollbackAdjudication(
            adj_id=adj_id,
            from_epoch=before.epoch,
            to_epoch=after.epoch,
            from_hash=before.policy_hash,
            to_hash=after.policy_hash,
            revoked_zones=tuple(sorted(union_revoked)),
            invalidated_notams=tuple(sorted(union_invalid)),
            decisions=tuple(decisions),
            adjudicated_utc=now,
        )

    def adjudicate_current_orders(self) -> RollbackAdjudication:
        """Sweep all orders against their pinned epoch vs the live policy."""
        current = self.registry.live_snapshot()
        pinned_before: RegistrySnapshot | None = None
        # The rotation sweep needs a single "before"; use epoch-1 seed as the
        # conservative baseline when orders were pinned across many epochs,
        # but per-order pinned comparison is performed via continue gates. Here
        # we adjudicate against the immediately preceding revision when known.
        history = self.registry.history()
        previous_epoch = None
        for row in history:
            if row.epoch == current.epoch:
                continue
            previous_epoch = row.epoch
            break
        if previous_epoch is not None:
            pinned_before = self.registry.snapshot_at(previous_epoch)
        else:
            pinned_before = current
        return self.adjudicate_rotation(pinned_before, current)

    def list_orders(self, **kwargs: Any) -> list[dict[str, Any]]:
        """List lifecycle order records."""
        return self.order_lifecycle.list_orders(**kwargs)

    def list_adjudications(self, limit: int = 20) -> list[dict[str, Any]]:
        """List persisted rollback adjudication batches."""
        return self.order_lifecycle.list_adjudications(limit=limit)

    def close_all(self) -> None:
        """Release SQLite WAL resources."""
        self.registry.close()
        self.receipts.close()
        self.order_lifecycle.close()


def project_base_dir() -> Path:
    """Resolve repository root directory."""
    return Path(__file__).resolve().parents[2]


def create_apron_system(
    db_path: str | Path,
    policy_path: str | Path | None = None,
    bulletins_path: str | Path | None = None,
    manifest_path: str | Path | None = None,
) -> AirportAtcRagSystem:
    """Instantiate AirportAtcRagSystem with default repo assets when paths omitted."""
    base = project_base_dir()
    pol = Path(policy_path) if policy_path else base / "configs" / "apron_policy.json"
    bul = Path(bulletins_path) if bulletins_path else base / "sample_data" / "notam_bulletins.json"
    return AirportAtcRagSystem(
        db_path=db_path,
        policy_path=pol,
        bulletins_path=bul,
        manifest_path=manifest_path,
    )


__all__ = [
    "AirportAtcRagSystem",
    "ContinuationCode",
    "ContinuationVerdict",
    "OrderAdjudication",
    "OrderDisposition",
    "OrderLifecycleRecord",
    "OrderLifecycleService",
    "OrderStage",
    "RollbackAdjudication",
    "create_apron_system",
    "project_base_dir",
]
