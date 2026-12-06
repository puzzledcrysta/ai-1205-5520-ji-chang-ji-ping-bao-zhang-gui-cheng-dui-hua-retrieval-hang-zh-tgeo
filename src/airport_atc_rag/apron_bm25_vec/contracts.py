"""Data contracts for BM25+ and CRC32 dense cosine RRF retrieval of NOTAMs."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ApronBulletinDoc:
    """Eligible NOTAM document entering hybrid search after ACL and TTL filtering."""

    notam_id: str
    facility_id: str
    terminal_zone: str
    hazard_tag: str
    title: str
    bulletins: str
    lex_scale: float = 1.0
    vec_scale: float = 1.0


@dataclass(frozen=True)
class ApronSearchHit:
    """Scored NOTAM candidate with channel ranks, RRF, and online softmax prob."""

    notam_id: str
    facility_id: str
    bm25p_raw: float
    vec_cos: float
    rank_lex: int
    rank_vec: int
    rrf_val: float
    ips_rrf: float
    prob: float
    token_overlap: float


@dataclass(frozen=True)
class ApronSearchOutput:
    """Ranked NOTAM output bundle and numerical diagnostics."""

    policy_hash: str
    cache_reused: bool
    hits: tuple[ApronSearchHit, ...]
    entropy_ratio: float
    stats: dict[str, float] = field(default_factory=dict)
