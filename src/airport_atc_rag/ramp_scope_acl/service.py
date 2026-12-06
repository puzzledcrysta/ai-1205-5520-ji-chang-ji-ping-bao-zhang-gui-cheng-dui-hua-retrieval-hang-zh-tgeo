"""Service facade for pre-retrieval terminal-zone ACL isolation."""

from __future__ import annotations

from typing import Any, Sequence

from ..airport_rule_registry.contracts import RegistrySnapshot
from ..core.apron_journal import compute_sha256_tree
from .contracts import ApronOperatorCred, RampIsolationOutput, TerminalAclRule, ZoneAccessVerdict
from .terminal_policy import decide_terminal_zone, load_terminal_rules


class RampScopeAclService:
    """Isolates NOTAM bulletins across terminal zones before ranking."""

    def __init__(self, initial_snap: RegistrySnapshot) -> None:
        self._policy_hash: str = initial_snap.policy_hash
        self._rules: tuple[TerminalAclRule, ...] = load_terminal_rules(initial_snap.terminal_acl)
        self._cache: dict[tuple[str, str, int, tuple[str, ...], str], RampIsolationOutput] = {}
        self.invalidations: int = 0

    def on_registry_rotate(self, snap: RegistrySnapshot) -> None:
        """Flush terminal ACL cache on policy_hash change."""
        if snap.policy_hash != self._policy_hash:
            self._policy_hash = snap.policy_hash
            self._rules = load_terminal_rules(snap.terminal_acl)
            self._cache.clear()
            self.invalidations += 1

    def check_zone(self, zone: str, cred: ApronOperatorCred) -> ZoneAccessVerdict:
        """Evaluate access to a single terminal/airside zone."""
        return decide_terminal_zone(zone, cred, self._rules)

    def isolate_notams(
        self,
        bulletins: Sequence[dict[str, Any]],
        cred: ApronOperatorCred,
        policy_hash: str | None = None,
    ) -> RampIsolationOutput:
        """Filter NOTAM corpus to authorized terminal zones."""
        active_hash = policy_hash or self._policy_hash
        if active_hash != self._policy_hash:
            self._cache.clear()
            self._policy_hash = active_hash

        adhoc_sig = tuple(
            sorted(f"{r.policy_id}:{r.directive}:{r.role}:{r.zone}:{r.min_badge}" for r in cred.adhoc_rules)
        )
        corpus_sig = compute_sha256_tree(
            [(str(b.get("notam_id", "")), str(b.get("terminal_zone", ""))) for b in bulletins]
        )
        cache_key = (active_hash, cred.role.upper().strip(), cred.badge_level, adhoc_sig, corpus_sig)

        cached = self._cache.get(cache_key)
        if cached is not None:
            return RampIsolationOutput(
                policy_hash=cached.policy_hash,
                cache_reused=True,
                permitted_notam_ids=cached.permitted_notam_ids,
                isolated_notams=cached.isolated_notams,
                zone_verdicts=cached.zone_verdicts,
                conflict_notes=cached.conflict_notes,
            )

        zone_memo: dict[str, ZoneAccessVerdict] = {}
        permitted: list[str] = []
        isolated: dict[str, str] = {}
        notes: list[str] = []

        for item in bulletins:
            nid = str(item["notam_id"])
            zone = str(item.get("terminal_zone", "TOWER-OPS")).upper().strip()
            v = zone_memo.get(zone)
            if v is None:
                v = decide_terminal_zone(zone, cred, self._rules)
                zone_memo[zone] = v
                if v.blocking_policies and v.overridden_grants:
                    notes.append(
                        f"{zone}: BLOCK({','.join(v.blocking_policies)}) overrode GRANT({','.join(v.overridden_grants)})"
                    )
            if v.granted:
                permitted.append(nid)
            else:
                isolated[nid] = f"{v.reason}:{zone}"

        res = RampIsolationOutput(
            policy_hash=active_hash,
            cache_reused=False,
            permitted_notam_ids=tuple(permitted),
            isolated_notams=isolated,
            zone_verdicts=zone_memo,
            conflict_notes=tuple(sorted(notes)),
        )
        self._cache[cache_key] = res
        return res
