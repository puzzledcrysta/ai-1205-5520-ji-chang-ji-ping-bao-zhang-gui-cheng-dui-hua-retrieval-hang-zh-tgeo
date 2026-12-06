"""Data contracts for ICAO runway/stand citation span verification and OOD refusal."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SpanVerifyCandidate:
    """Ranked NOTAM bulletin candidate passed to span verification."""

    notam_id: str
    raw_bulletins: str
    rrf_val: float
    prob: float
    token_overlap: float


@dataclass(frozen=True)
class VerifiedNotamSpan:
    """Character-offset verified span inside raw NOTAM text."""

    notam_id: str
    char_lo: int
    char_hi: int
    raw_clause: str
    matched_tokens: tuple[str, ...]
    calibrated_prob: float


@dataclass(frozen=True)
class RunwaySpanVerdict:
    """Final span grounding and OOD hold verdict."""

    held: bool
    verdict_code: str  # VERIFIED_DISPATCH | HOLD_DISPATCH_OOD | HOLD_DISPATCH_LOW_EVIDENCE | HOLD_NO_NOTAMS
    top_calibrated_prob: float
    entropy_ratio: float
    spans: tuple[VerifiedNotamSpan, ...] = field(default_factory=tuple)
    diagnostics: dict[str, float] = field(default_factory=dict)
