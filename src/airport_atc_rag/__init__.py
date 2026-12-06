"""Top-level orchestration facade for airport_atc_rag."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from .airport_rule_registry import AirportRuleRegistryService, RegistryMutation, RegistrySnapshot
from .apron_bm25_vec import ApronBm25VecService, ApronBulletinDoc, ApronSearchOutput
from .apron_intent_core import ApronIntentCoreService
from .apron_rag_receipt import ApronDispatchReceipt, ApronRagReceiptService
from .core.apron_journal import load_json_asset
from .notam_ttl_engine import NotamTtlEngineService
from .ramp_scope_acl import ApronOperatorCred, RampScopeAclService, TerminalAclRule
from .runway_span_verify import RunwaySpanVerifyService, SpanVerifyCandidate


class AirportAtcRagSystem:
    """Orchestrates intent resolution, terminal ACL, NOTAM TTL, RRF search, span verify, and receipts."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path,
        bulletins_path: str | Path,
        manifest_path: str | Path | None = None,
    ) -> None:
        self._cfg = load_json_asset(policy_path)
        self._bulletins: list[dict[str, Any]] = list(load_json_asset(bulletins_path))

        self.registry = AirportRuleRegistryService(
            db_path=db_path,
            seed_cfg=self._cfg,
            manifest_path=manifest_path,
        )
        snap = self.registry.live_snapshot()

        self.intent_core = ApronIntentCoreService(facility_aliases=self._cfg.get("facility_aliases"))
        self.ramp_acl = RampScopeAclService(snap)
        self.ttl_engine = NotamTtlEngineService(snap)
        self.bm25_vec = ApronBm25VecService(snap)
        self.span_verifier = RunwaySpanVerifyService(snap)
        self.receipts = ApronRagReceiptService(db_path=db_path)

        self.registry.watch(self.ramp_acl.on_registry_rotate)
        self.registry.watch(self.ttl_engine.on_registry_rotate)
        self.registry.watch(self.bm25_vec.on_registry_rotate)
        self.registry.watch(self.span_verifier.on_registry_rotate)

    def handle_dispatch(
        self,
        dispatch_id: str,
        messages: Sequence[dict[str, str] | str],
        role: str,
        badge_level: int,
        as_of_utc: str,
        adhoc_acl: Sequence[dict[str, Any]] = (),
        top_k: int = 4,
    ) -> tuple[ApronDispatchReceipt, int]:
        """Run full terminal-isolated, TTL-filtered NOTAM RAG and archive receipt."""
        snap = self.registry.live_snapshot()
        intent = self.intent_core.resolve_messages(dispatch_id=dispatch_id, raw_messages=messages)

        extra_rules = tuple(
            TerminalAclRule(
                policy_id=str(item.get("policy_id", f"ADHOC-{i}")),
                directive=str(item.get("directive", "BLOCK")).upper(),
                role=str(item.get("role", role)).upper(),
                zone=str(item.get("zone", "*")).upper(),
                min_badge=int(item.get("min_badge", 1)),
            )
            for i, item in enumerate(adhoc_acl)
        )
        cred = ApronOperatorCred(role=role, badge_level=badge_level, adhoc_rules=extra_rules)

        acl_res = self.ramp_acl.isolate_notams(self._bulletins, cred, policy_hash=snap.policy_hash)
        permitted_ids = set(acl_res.permitted_notam_ids)
        permitted_bulletins = [b for b in self._bulletins if b["notam_id"] in permitted_ids]

        ttl_res = self.ttl_engine.filter_at_dispatch(
            permitted_bulletins,
            as_of_utc=as_of_utc,
            policy_hash=snap.policy_hash,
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

        return self.receipts.archive_dispatch(
            role=role,
            as_of_utc=as_of_utc,
            snap=snap,
            intent=intent,
            acl_res=acl_res,
            ttl_res=ttl_res,
            search_res=search_res,
            span_res=span_res,
        )

    def commit_policy_mutation(self, mutation: RegistryMutation) -> RegistrySnapshot:
        """Commit versioned NOTAM/ACL mutation and broadcast cache invalidation."""
        return self.registry.commit(mutation)

    def rollback_epoch(self, expected_epoch: int, target_epoch: int) -> RegistrySnapshot:
        """Roll back live rule pointer to an earlier epoch."""
        return self.registry.rollback_to(expected_epoch=expected_epoch, target_epoch=target_epoch)

    def close_all(self) -> None:
        """Release SQLite WAL resources."""
        self.registry.close()
        self.receipts.close()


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


__all__ = ["AirportAtcRagSystem", "create_apron_system", "project_base_dir"]
