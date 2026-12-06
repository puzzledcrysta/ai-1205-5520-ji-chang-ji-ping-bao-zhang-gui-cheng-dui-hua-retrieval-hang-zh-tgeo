"""Public service facade for airport apron multi-turn intent resolution."""

from __future__ import annotations

from typing import Iterable

from .contracts import ApronQueryBundle, CoordinatorMessage, ResolvedApronIntent
from .stand_resolver import DEFAULT_FACILITY_ALIASES, resolve_apron_thread


class ApronIntentCoreService:
    """Resolves apron coordinator stand/taxiway/runway follow-up queries."""

    def __init__(self, facility_aliases: dict[str, str] | None = None) -> None:
        self._aliases: dict[str, str] = dict(DEFAULT_FACILITY_ALIASES)
        if facility_aliases:
            self._aliases.update(facility_aliases)

    def resolve_bundle(self, bundle: ApronQueryBundle) -> ResolvedApronIntent:
        """Resolve typed ApronQueryBundle."""
        return resolve_apron_thread(
            dispatch_id=bundle.dispatch_id,
            messages=bundle.messages,
            aliases=self._aliases,
            pinned_facility=bundle.pinned_facility,
        )

    def resolve_messages(
        self,
        dispatch_id: str,
        raw_messages: Iterable[dict[str, str] | str],
        pinned_facility: str | None = None,
    ) -> ResolvedApronIntent:
        """Resolve raw dict or string message sequences."""
        parsed: list[CoordinatorMessage] = []
        for idx, item in enumerate(raw_messages):
            if isinstance(item, str):
                parsed.append(CoordinatorMessage(speaker="coordinator", text=item))
            else:
                parsed.append(
                    CoordinatorMessage(
                        speaker=str(item.get("speaker", f"msg-{idx}")),
                        text=str(item.get("text", "")),
                    )
                )
        return self.resolve_bundle(
            ApronQueryBundle(
                dispatch_id=dispatch_id,
                messages=parsed,
                pinned_facility=pinned_facility,
            )
        )
