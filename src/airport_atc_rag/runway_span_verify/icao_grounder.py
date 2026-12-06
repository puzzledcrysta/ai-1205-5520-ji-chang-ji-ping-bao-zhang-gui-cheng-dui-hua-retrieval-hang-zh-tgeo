"""Multibyte ICAO/CJK character-offset mapper and calibrated OOD hold gate."""

from __future__ import annotations

import math
import unicodedata
from typing import Sequence

from .contracts import RunwaySpanVerdict, SpanVerifyCandidate, VerifiedNotamSpan


def map_nfkc_to_raw_indices(raw_text: str) -> tuple[str, list[tuple[int, int]]]:
    """Produce NFKC lowercase string with exact raw [start, end) character pairs."""
    folded: list[str] = []
    pairs: list[tuple[int, int]] = []
    for raw_idx, ch in enumerate(raw_text):
        nfkc_str = unicodedata.normalize("NFKC", ch).lower()
        if not nfkc_str:
            continue
        for sub_ch in nfkc_str:
            if sub_ch.isspace():
                if folded and folded[-1] == " ":
                    lo, _ = pairs[-1]
                    pairs[-1] = (lo, raw_idx + 1)
                    continue
                folded.append(" ")
                pairs.append((raw_idx, raw_idx + 1))
            else:
                folded.append(sub_ch)
                pairs.append((raw_idx, raw_idx + 1))
    return "".join(folded), pairs


def locate_notam_clause(
    raw_bulletins: str,
    query_tokens: Sequence[str],
) -> tuple[int, int, str, tuple[str, ...]]:
    """Find best-supporting NOTAM clause and map back to exact raw [char_lo, char_hi)."""
    if not raw_bulletins:
        return 0, 0, "", ()

    norm_text, pairs = map_nfkc_to_raw_indices(raw_bulletins)
    if not norm_text:
        return 0, len(raw_bulletins), raw_bulletins, ()

    clauses: list[tuple[int, int]] = []
    c_lo = 0
    for idx, ch in enumerate(norm_text):
        if ch in {"。", "；", ";", "\n"}:
            if idx > c_lo:
                clauses.append((c_lo, idx + 1))
            c_lo = idx + 1
    if c_lo < len(norm_text):
        clauses.append((c_lo, len(norm_text)))
    if not clauses:
        clauses = [(0, len(norm_text))]

    norm_toks = [
        unicodedata.normalize("NFKC", tok).lower().strip()
        for tok in query_tokens
        if tok and tok.strip()
    ]

    best_score = -1
    best_span = clauses[0]
    best_matched: list[str] = []

    for lo, hi in clauses:
        frag = norm_text[lo:hi]
        hits = [t for t in dict.fromkeys(norm_toks) if t in frag]
        score = sum(2 if len(t) >= 2 else 1 for t in hits)
        if score > best_score:
            best_score = score
            best_span = (lo, hi)
            best_matched = hits

    n_lo, n_hi = best_span
    while n_lo < n_hi and norm_text[n_lo] == " ":
        n_lo += 1
    while n_hi > n_lo and norm_text[n_hi - 1] == " ":
        n_hi -= 1
    if n_lo >= n_hi:
        return 0, len(raw_bulletins), raw_bulletins, tuple(best_matched)

    raw_lo = pairs[n_lo][0]
    raw_hi = pairs[n_hi - 1][1]
    return raw_lo, raw_hi, raw_bulletins[raw_lo:raw_hi], tuple(best_matched)


def apply_temperature_calibration(logits: Sequence[float], temp: float) -> list[float]:
    """Compute temperature-scaled probabilities with max-shift stability."""
    if not logits:
        return []
    safe_t = max(float(temp), 1e-4)
    scaled = [float(v) / safe_t for v in logits]
    m = max(scaled)
    exps = [math.exp(v - m) for v in scaled]
    denom = sum(exps)
    return [v / denom for v in exps]


def compute_ece_metric(probs: Sequence[float], outcomes: Sequence[int], n_bins: int = 5) -> float:
    """Compute Expected Calibration Error across confidence bins."""
    if not probs or len(probs) != len(outcomes):
        return 0.0
    total = len(probs)
    ece = 0.0
    for idx in range(n_bins):
        lo = idx / n_bins
        hi = (idx + 1) / n_bins
        bucket = [
            (p, y)
            for p, y in zip(probs, outcomes)
            if (lo <= p < hi) or (idx == n_bins - 1 and p == 1.0)
        ]
        if not bucket:
            continue
        avg_p = sum(p for p, _ in bucket) / len(bucket)
        avg_y = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / total) * abs(avg_y - avg_p)
    return round(ece, 6)


def verify_notam_spans(
    candidates: Sequence[SpanVerifyCandidate],
    query_tokens: Sequence[str],
    entropy_ratio: float,
    softmax_temp: float = 1.3,
    ood_prob_floor: float = 0.22,
    ood_overlap_floor: float = 0.14,
    ood_entropy_cap: float = 0.96,
) -> RunwaySpanVerdict:
    """Ground NOTAM citations and hold dispatch on OOD / low evidence."""
    if not candidates:
        return RunwaySpanVerdict(
            held=True,
            verdict_code="HOLD_NO_NOTAMS",
            top_calibrated_prob=0.0,
            entropy_ratio=entropy_ratio,
        )

    logits = [c.rrf_val * 90.0 + c.token_overlap * 3.4 for c in candidates]
    cal_probs = apply_temperature_calibration(logits, softmax_temp)
    lead_prob = cal_probs[0]
    lead_overlap = candidates[0].token_overlap

    if lead_overlap < ood_overlap_floor:
        return RunwaySpanVerdict(
            held=True,
            verdict_code="HOLD_DISPATCH_OOD",
            top_calibrated_prob=round(lead_prob, 6),
            entropy_ratio=round(entropy_ratio, 6),
            diagnostics={"lead_overlap": round(lead_overlap, 6), "lead_prob": round(lead_prob, 6)},
        )

    if lead_prob < ood_prob_floor or (len(candidates) >= 3 and entropy_ratio > ood_entropy_cap and lead_overlap < 0.28):
        return RunwaySpanVerdict(
            held=True,
            verdict_code="HOLD_DISPATCH_LOW_EVIDENCE",
            top_calibrated_prob=round(lead_prob, 6),
            entropy_ratio=round(entropy_ratio, 6),
            diagnostics={"lead_overlap": round(lead_overlap, 6), "lead_prob": round(lead_prob, 6)},
        )

    spans: list[VerifiedNotamSpan] = []
    for cand, cp in zip(candidates[:3], cal_probs[:3]):
        if cand.token_overlap < ood_overlap_floor * 0.5:
            continue
        lo, hi, clause, matched = locate_notam_clause(cand.raw_bulletins, query_tokens)
        if lo < hi and clause:
            spans.append(
                VerifiedNotamSpan(
                    notam_id=cand.notam_id,
                    char_lo=lo,
                    char_hi=hi,
                    raw_clause=clause,
                    matched_tokens=matched,
                    calibrated_prob=round(cp, 6),
                )
            )

    if not spans:
        return RunwaySpanVerdict(
            held=True,
            verdict_code="HOLD_DISPATCH_LOW_EVIDENCE",
            top_calibrated_prob=round(lead_prob, 6),
            entropy_ratio=round(entropy_ratio, 6),
        )

    return RunwaySpanVerdict(
        held=False,
        verdict_code="VERIFIED_DISPATCH",
        top_calibrated_prob=round(lead_prob, 6),
        entropy_ratio=round(entropy_ratio, 6),
        spans=tuple(spans),
        diagnostics={"lead_overlap": round(lead_overlap, 6), "verified_spans": float(len(spans))},
    )
