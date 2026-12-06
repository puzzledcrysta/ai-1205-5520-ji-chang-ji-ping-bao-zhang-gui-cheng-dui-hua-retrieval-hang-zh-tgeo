"""Data contracts for airport apron multi-turn intent and facility resolution."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class CoordinatorMessage:
    """Single coordinator or assistant message in a dispatch thread."""

    speaker: str
    text: str


@dataclass
class ApronQueryBundle:
    """Input conversation bundle for stand/taxiway/runway query resolution."""

    dispatch_id: str
    messages: list[CoordinatorMessage]
    pinned_facility: str | None = None


@dataclass
class ResolvedApronIntent:
    """Resolved standalone apron dispatch query with ICAO facilities and hazard tags."""

    dispatch_id: str
    last_utterance: str
    standalone_text: str
    facilities: tuple[str, ...]
    coref_bindings: dict[str, str]
    hazard_tags: tuple[str, ...]
    search_tokens: tuple[str, ...]
    notes: list[str] = field(default_factory=list)
