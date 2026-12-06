"""Apron coordinator stand/taxiway/runway multi-turn coreference resolver."""

from __future__ import annotations

import re
import unicodedata
from typing import Sequence

from .contracts import CoordinatorMessage, ResolvedApronIntent

ICAO_FACILITY_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:RWY-\d{2}[LRC]?(?:/\d{2}[LRC]?)?|TWY-[A-Z]\d*|STAND-\d{1,3}|DEICE-PAD-\d+|FUEL-FARM)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

FACILITY_ANAPHORA: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("该机位", ("STAND-",)),
    ("那个机位", ("STAND-",)),
    ("该滑行道", ("TWY-",)),
    ("那条滑行道", ("TWY-",)),
    ("该跑道", ("RWY-",)),
    ("该除冰坪", ("DEICE-PAD-",)),
    ("它", ()),
)

HAZARD_TAG_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("FOD_AND_PUSHBACK", ("fod", "外来物", "推出", "翼尖", "轮挡", "风速", "kt")),
    ("LOW_VIS_CAT_II", ("低能见度", "rvr", "cat ii", "二类", "引导车", "敏感区")),
    ("DEICING_HOLD", ("除冰", "hot", "保持时间", "除冰液")),
    ("FUEL_SPILL", ("航油", "溢洒", "防爆", "吸油毡")),
    ("LIGHTNING_ALERT", ("雷暴", "闪电", "机坪停工")),
)

DEFAULT_FACILITY_ALIASES: dict[str, str] = {
    "西跑道": "RWY-18L/36R",
    "18l跑道": "RWY-18L/36R",
    "b4滑行道": "TWY-B4",
    "312机位": "STAND-312",
    "108机位": "STAND-108",
    "二号除冰坪": "DEICE-PAD-2",
    "除冰坪": "DEICE-PAD-2",
    "航油区": "FUEL-FARM",
}


def sanitize_apron_text(raw: str) -> str:
    """Normalize NFKC compatibility forms and whitespace."""
    nfkc = unicodedata.normalize("NFKC", raw or "")
    return re.sub(r"\s+", " ", nfkc).strip()


def extract_facilities(text: str, aliases: dict[str, str]) -> list[str]:
    """Identify ICAO airfield facility identifiers via regex and alias map."""
    clean = sanitize_apron_text(text)
    low = clean.lower()
    found: list[str] = []

    for m in ICAO_FACILITY_RE.finditer(clean):
        fac = m.group(0).upper()
        if fac not in found:
            found.append(fac)

    for alias, canonical in sorted(aliases.items(), key=lambda kv: len(kv[0]), reverse=True):
        if alias.lower() in low:
            up = canonical.upper()
            if up not in found:
                found.append(up)
    return found


def infer_hazard_tags(messages: Sequence[CoordinatorMessage]) -> tuple[str, ...]:
    """Infer active operational hazard categories from coordinator dialogue."""
    joined = " ".join(sanitize_apron_text(m.text) for m in messages).lower()
    tags = [tag for tag, markers in HAZARD_TAG_RULES if any(mk in joined for mk in markers)]
    return tuple(tags) if tags else ("GENERAL_APRON",)


def build_apron_tokens(text: str) -> tuple[str, ...]:
    """Produce ordered deduplicated tokens preserving ICAO slash/dash codes."""
    clean = sanitize_apron_text(text)
    ordered: list[str] = []
    seen: set[str] = set()
    for seg in re.findall(r"[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*|[\u4e00-\u9fff]+", clean):
        if re.fullmatch(r"[\u4e00-\u9fff]+", seg):
            items = list(seg) + [seg[i: i + 2] for i in range(len(seg) - 1)]
        else:
            items = [seg.upper()]
        for item in items:
            if item not in seen:
                seen.add(item)
                ordered.append(item)
    return tuple(ordered)


def resolve_apron_thread(
    dispatch_id: str,
    messages: Sequence[CoordinatorMessage],
    aliases: dict[str, str] | None = None,
    pinned_facility: str | None = None,
) -> ResolvedApronIntent:
    """Resolve multi-turn stand/taxiway/runway references into standalone query."""
    if not messages:
        raise ValueError("coordinator thread must contain at least one message")

    merged_aliases = dict(DEFAULT_FACILITY_ALIASES)
    if aliases:
        merged_aliases.update(aliases)

    fac_stack: list[str] = []
    for msg in messages[:-1]:
        for fac in extract_facilities(msg.text, merged_aliases):
            if fac in fac_stack:
                fac_stack.remove(fac)
            fac_stack.append(fac)

    if pinned_facility:
        pf = pinned_facility.upper().strip()
        if pf not in fac_stack:
            fac_stack.append(pf)

    last_raw = messages[-1].text
    last_clean = sanitize_apron_text(last_raw)
    facilities = extract_facilities(last_clean, merged_aliases)

    bindings: dict[str, str] = {}
    notes: list[str] = []
    for marker, prefix_filter in FACILITY_ANAPHORA:
        if marker not in last_clean:
            continue
        matched = None
        for fac in reversed(fac_stack):
            if not prefix_filter or any(fac.startswith(p) for p in prefix_filter):
                matched = fac
                break
        if matched is not None:
            bindings[marker] = matched
            if matched not in facilities:
                facilities.append(matched)
                notes.append(f"bound '{marker}' -> {matched}")

    if not facilities and fac_stack:
        facilities.append(fac_stack[-1])
        notes.append(f"inherited prior facility {fac_stack[-1]}")

    hazard_tags = infer_hazard_tags(messages)
    fac_prefix = " ".join(facilities)
    standalone = f"{fac_prefix} {last_clean}".strip() if fac_prefix else last_clean
    tokens = build_apron_tokens(standalone)

    return ResolvedApronIntent(
        dispatch_id=dispatch_id,
        last_utterance=last_raw,
        standalone_text=standalone,
        facilities=tuple(facilities),
        coref_bindings=bindings,
        hazard_tags=hazard_tags,
        search_tokens=tokens,
        notes=notes,
    )
