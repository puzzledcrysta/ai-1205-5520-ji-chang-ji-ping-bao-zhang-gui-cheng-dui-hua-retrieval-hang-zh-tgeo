"""Public service facade for apron hybrid BM25+ and CRC32 vector retrieval."""

from __future__ import annotations

from typing import Any, Sequence

from ..airport_rule_registry.contracts import RegistrySnapshot
from ..core.apron_journal import compute_sha256_tree
from .contracts import ApronBulletinDoc, ApronSearchOutput
from .fusion_scorer import online_softmax_pass, score_and_fuse_notams


class ApronBm25VecService:
    """Executes RRF hybrid search over active NOTAMs with policy_hash caching."""

    def __init__(self, initial_snap: RegistrySnapshot) -> None:
        self._policy_hash: str = initial_snap.policy_hash
        self._cfg: dict[str, Any] = dict(initial_snap.scoring_cfg)
        self._cache: dict[tuple[str, str, str, int], ApronSearchOutput] = {}
        self.invalidations: int = 0

    def on_registry_rotate(self, snap: RegistrySnapshot) -> None:
        """Flush retrieval cache when registry policy_hash changes."""
        if snap.policy_hash != self._policy_hash:
            self._policy_hash = snap.policy_hash
            self._cfg = dict(snap.scoring_cfg)
            self._cache.clear()
            self.invalidations += 1

    @staticmethod
    def online_softmax(logits: Sequence[float]) -> list[float]:
        """Expose two-pass online softmax for stability verification."""
        return online_softmax_pass(logits)

    def retrieve(
        self,
        query_text: str,
        query_tokens: Sequence[str],
        target_facilities: Sequence[str],
        docs: Sequence[ApronBulletinDoc],
        top_k: int = 5,
        policy_hash: str | None = None,
        lex_mult: float = 1.0,
        vec_mult: float = 1.0,
    ) -> ApronSearchOutput:
        """Rank eligible NOTAMs via scale-invariant RRF fusion."""
        active_hash = policy_hash or self._policy_hash
        if active_hash != self._policy_hash:
            self._cache.clear()
            self._policy_hash = active_hash

        q_sig = compute_sha256_tree([query_text, sorted(target_facilities), lex_mult, vec_mult])
        d_sig = compute_sha256_tree([d.notam_id for d in docs])
        key = (active_hash, q_sig, d_sig, top_k)

        cached = self._cache.get(key)
        if cached is not None:
            return ApronSearchOutput(
                policy_hash=cached.policy_hash,
                cache_reused=True,
                hits=cached.hits,
                entropy_ratio=cached.entropy_ratio,
                stats=cached.stats,
            )

        hits, ent_ratio = score_and_fuse_notams(
            docs=docs,
            query_text=query_text,
            query_tokens=query_tokens,
            target_facilities=target_facilities,
            rrf_k_param=int(self._cfg.get("rrf_k_param", 52)),
            k1=float(self._cfg.get("bm25p_k1", 1.5)),
            b=float(self._cfg.get("bm25p_b", 0.75)),
            delta=float(self._cfg.get("bm25p_delta", 1.0)),
            icao_weight=float(self._cfg.get("icao_code_weight", 2.6)),
            ips_exponent=float(self._cfg.get("ips_exponent", 0.32)),
            lex_mult=lex_mult,
            vec_mult=vec_mult,
        )
        top_hits = tuple(hits[: max(1, top_k)]) if hits else ()
        out = ApronSearchOutput(
            policy_hash=active_hash,
            cache_reused=False,
            hits=top_hits,
            entropy_ratio=ent_ratio,
            stats={
                "eligible_notams": float(len(docs)),
                "rrf_k_param": float(self._cfg.get("rrf_k_param", 52)),
                "lead_rrf": top_hits[0].rrf_val if top_hits else 0.0,
            },
        )
        self._cache[key] = out
        return out
