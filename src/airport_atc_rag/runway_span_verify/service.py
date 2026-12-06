"""Public service facade for ICAO span grounding and OOD hold verification."""

from __future__ import annotations

from typing import Sequence

from ..airport_rule_registry.contracts import RegistrySnapshot
from .contracts import RunwaySpanVerdict, SpanVerifyCandidate
from .icao_grounder import (
    apply_temperature_calibration,
    compute_ece_metric,
    locate_notam_clause,
    verify_notam_spans,
)


class RunwaySpanVerifyService:
    """Verifies exact NOTAM clause offsets and holds ungrounded OOD queries."""

    def __init__(self, snap: RegistrySnapshot) -> None:
        self._apply_cfg(snap)

    def on_registry_rotate(self, snap: RegistrySnapshot) -> None:
        """Refresh calibration & OOD thresholds on registry policy rotation."""
        self._apply_cfg(snap)

    def _apply_cfg(self, snap: RegistrySnapshot) -> None:
        sc = snap.scoring_cfg
        self._temp = float(sc.get("softmax_temp", 1.3))
        self._prob_floor = float(sc.get("ood_prob_floor", 0.22))
        self._overlap_floor = float(sc.get("ood_overlap_floor", 0.14))
        self._entropy_cap = float(sc.get("ood_entropy_cap", 0.96))

    def verify(
        self,
        candidates: Sequence[SpanVerifyCandidate],
        query_tokens: Sequence[str],
        entropy_ratio: float,
    ) -> RunwaySpanVerdict:
        """Verify span citations and enforce calibrated OOD hold gate."""
        return verify_notam_spans(
            candidates=candidates,
            query_tokens=query_tokens,
            entropy_ratio=entropy_ratio,
            softmax_temp=self._temp,
            ood_prob_floor=self._prob_floor,
            ood_overlap_floor=self._overlap_floor,
            ood_entropy_cap=self._entropy_cap,
        )

    @staticmethod
    def ground_clause(raw_bulletins: str, query_tokens: Sequence[str]) -> tuple[int, int, str, tuple[str, ...]]:
        """Direct character-span locator for single NOTAM verification."""
        return locate_notam_clause(raw_bulletins, query_tokens)

    @staticmethod
    def calibrate(logits: Sequence[float], temp: float) -> list[float]:
        """Temperature-scaled softmax helper."""
        return apply_temperature_calibration(logits, temp)

    @staticmethod
    def expected_ece(probs: Sequence[float], outcomes: Sequence[int]) -> float:
        """Compute ECE over confidence bins."""
        return compute_ece_metric(probs, outcomes)
