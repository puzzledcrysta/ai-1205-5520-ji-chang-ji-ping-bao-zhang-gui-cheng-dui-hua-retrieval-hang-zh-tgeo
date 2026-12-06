"""Half-open integer UTC TTL window evaluator and NOTAM overlap detector."""

from __future__ import annotations

from typing import Any, Sequence

from ..core.apron_journal import (
    ApronRuleError,
    NotamStatus,
    NotamWindowOverlapError,
    utc_iso_to_seconds,
)
from .contracts import NotamOverlapAlert, NotamTtlDescriptor

DROPPED_NOTAM_STATUSES = {
    NotamStatus.EXPIRED.value,
    NotamStatus.CANCELLED.value,
    NotamStatus.PENDING.value,
}


def merge_notam_patches(
    bulletin: dict[str, Any],
    patches: dict[str, dict[str, Any]] | None = None,
) -> NotamTtlDescriptor:
    """Apply live registry patches over base NOTAM TTL descriptor."""
    nid = str(bulletin["notam_id"])
    fac = str(bulletin.get("facility_id", nid))
    delta = {}
    if patches:
        if nid in patches:
            delta.update(patches[nid])
        elif fac in patches:
            delta.update(patches[fac])

    return NotamTtlDescriptor(
        notam_id=nid,
        facility_id=fac,
        serial=int(delta.get("serial", bulletin.get("serial", 1))),
        status=str(delta.get("status", bulletin.get("status", "ACTIVE"))).upper().strip(),
        activate_utc=str(delta.get("activate_utc", bulletin["activate_utc"])),
        expire_utc=str(delta.get("expire_utc", bulletin["expire_utc"])),
    )


def scan_facility_overlaps(
    descriptors: Sequence[NotamTtlDescriptor],
    strict: bool = False,
) -> list[NotamOverlapAlert]:
    """Detect overlapping half-open [activate_sec, expire_sec) windows."""
    by_fac: dict[str, dict[int, tuple[int, int]]] = {}
    for desc in descriptors:
        if desc.status != NotamStatus.ACTIVE:
            continue
        s_sec = utc_iso_to_seconds(desc.activate_utc)
        e_sec = utc_iso_to_seconds(desc.expire_utc)
        if e_sec <= s_sec:
            raise ApronRuleError("EMPTY_NOTAM_TTL", f"NOTAM {desc.notam_id} has invalid TTL [{s_sec}, {e_sec})")
        serial_map = by_fac.setdefault(desc.facility_id, {})
        if desc.serial not in serial_map:
            serial_map[desc.serial] = (s_sec, e_sec)
        else:
            p_s, p_e = serial_map[desc.serial]
            serial_map[desc.serial] = (min(p_s, s_sec), max(p_e, e_sec))

    alerts: list[NotamOverlapAlert] = []
    for fac, serial_map in sorted(by_fac.items()):
        pairs = sorted(serial_map.items())
        for i in range(len(pairs)):
            ser_a, (s_a, e_a) = pairs[i]
            for j in range(i + 1, len(pairs)):
                ser_b, (s_b, e_b) = pairs[j]
                ov_s = max(s_a, s_b)
                ov_e = min(e_a, e_b)
                if ov_s < ov_e:
                    if strict:
                        raise NotamWindowOverlapError(fac, ser_a, ser_b)
                    alerts.append(
                        NotamOverlapAlert(
                            facility_id=fac,
                            serial_low=ser_a,
                            serial_high=ser_b,
                            overlap_start_sec=ov_s,
                            overlap_end_sec=ov_e,
                        )
                    )
    return alerts


def evaluate_notam_ttl(
    descriptors: Sequence[NotamTtlDescriptor],
    as_of_utc: str,
    strict_overlap: bool = False,
) -> tuple[int, list[str], dict[str, str], list[NotamOverlapAlert]]:
    """Filter NOTAMs at dispatch time using half-open [activate_sec, expire_sec)."""
    dispatch_sec = utc_iso_to_seconds(as_of_utc)
    alerts = scan_facility_overlaps(descriptors, strict=strict_overlap)

    winning_serial: dict[str, int] = {}
    for alert in alerts:
        winning_serial[alert.facility_id] = max(
            winning_serial.get(alert.facility_id, alert.serial_high),
            alert.serial_high,
        )

    active_ids: list[str] = []
    dropped: dict[str, str] = {}

    for desc in descriptors:
        if desc.status in DROPPED_NOTAM_STATUSES:
            dropped[desc.notam_id] = f"NOTAM_{desc.status}"
            continue
        if desc.status != NotamStatus.ACTIVE:
            dropped[desc.notam_id] = f"NOTAM_{desc.status}"
            continue

        act_sec = utc_iso_to_seconds(desc.activate_utc)
        exp_sec = utc_iso_to_seconds(desc.expire_utc)
        if exp_sec <= act_sec:
            dropped[desc.notam_id] = "INVALID_TTL_RANGE"
            continue
        if dispatch_sec < act_sec:
            dropped[desc.notam_id] = "TTL_NOT_YET_ACTIVE"
            continue
        if dispatch_sec >= exp_sec:
            dropped[desc.notam_id] = "TTL_EXPIRED"
            continue

        top_ser = winning_serial.get(desc.facility_id)
        if top_ser is not None and desc.serial < top_ser:
            dropped[desc.notam_id] = f"OVERRIDDEN_BY_SERIAL_{top_ser}"
            continue

        active_ids.append(desc.notam_id)

    return dispatch_sec, active_ids, dropped, alerts
