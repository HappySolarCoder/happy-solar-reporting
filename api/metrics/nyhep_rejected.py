# -*- coding: utf-8 -*-

"""Rejected section of the EmPower+ Portal: who NYSERDA declined or dropped.

Three ways a customer lands here, none of them needs the portal to keep the row:

* status: the enrollment status is Cancelled, Rejected, Declined, Denied,
  Withdrawn or Ineligible.
* step: the workflow step or step status reads rejected, declined, ineligible,
  not income qualified or denied.
* dropped: the row fell off the portal export while not Closed. A Closed project
  drops off normally, so it is skipped.
* ghl_lost: the GHL Empower+ opportunity is Lost and has no portal row at all
  (a customer who never reached an enrollment).

The registry is stored server-side (nyhep_empower_rejected/registry) and written
by the ingest, so an entry stays listed after the portal stops showing it. An
entry leaves the list only when the enrollment returns to the export in a
non-rejected state, or finishes as Closed.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo


PHOENIX = ZoneInfo("America/Phoenix")
REGISTRY_COLLECTION = "nyhep_empower_rejected"
REGISTRY_DOC_ID = "registry"
GHL_LOCATION_ID_DEFAULT = "MMKRDviKggXzlcHQTnvZ"
GHL_OPP_URL = "https://app.gohighlevel.com/v2/location/{location_id}/opportunities/list/{opp_id}?tab=OpportunityDetails"

REJECTED_STATUSES = frozenset(
    {"cancelled", "canceled", "rejected", "declined", "denied", "withdrawn", "ineligible", "not eligible"}
)
_OUTCOME_RE = re.compile(
    r"reject|declin|ineligib|not\s+(?:income\s+)?(?:qualif|eligib)|denied|withdrawn", re.IGNORECASE
)
_CLOSED = frozenset({"closed", "completed", "complete"})
_SNAPSHOT_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")

KIND_LABELS = {
    "status": "Rejected in portal",
    "step": "Rejected at a step",
    "dropped": "Dropped off portal",
    "ghl_lost": "Lost in GHL, no enrollment",
}
DATE_LABELS = {
    "status": "First seen",
    "step": "First seen",
    "dropped": "Last seen",
    "ghl_lost": "Marked lost",
}


def _text(value: object) -> str:
    return str(value or "").strip()


def snapshot_day_text(snapshot: object) -> str:
    """M/D/YYYY from a snapshot id such as 2026-12-02_pm. Empty when it has no date."""
    match = _SNAPSHOT_DAY.match(_text(snapshot))
    if match is None:
        return ""
    year, month, day = (int(part) for part in match.groups())
    return f"{month}/{day}/{year}"


def iso_day_text(value: object) -> str:
    """M/D/YYYY from an ISO timestamp. Empty when it does not parse."""
    text = _text(value)
    if len(text) < 10:
        return ""
    try:
        parsed = date.fromisoformat(text[:10])
    except ValueError:
        return ""
    return f"{parsed.month}/{parsed.day}/{parsed.year}"


def rejection_kind(row: dict) -> str:
    """"status", "step" or "" for one export row."""
    status = _text(row.get("status")).lower()
    if status in REJECTED_STATUSES:
        return "status"
    if _OUTCOME_RE.search(f"{_text(row.get('step'))} {_text(row.get('stepStatus'))} {status}"):
        return "step"
    return ""


def _is_closed(row: dict) -> bool:
    return _text(row.get("status")).lower() in _CLOSED


def _entry_from_row(row: dict, kind: str, snapshot: str, previous: dict | None) -> dict:
    hidden = row.get("hidden") is True
    last_step = _text(row.get("lastSeenStep")) if hidden and _text(row.get("lastSeenStep")) else _text(row.get("step"))
    if hidden:
        last_seen = _text(row.get("lastSeenSnapshot")) or _text((previous or {}).get("lastSeen")) or snapshot
    else:
        last_seen = snapshot
    status = _text(row.get("status"))
    if kind == "dropped":
        reason = "Not on the portal export since " + (snapshot_day_text(last_seen) or "the last check")
    elif kind == "status":
        reason = "Portal enrollment status: " + (status or "unknown")
    else:
        reason = "Portal step: " + (_text(row.get("stepStatus")) or last_step or "unknown")
    prior = previous or {}
    return {
        "id": _text(row.get("id")),
        "customer": _text(row.get("customer")) or _text(prior.get("customer")),
        "city": _text(row.get("city")) or _text(prior.get("city")),
        "kind": kind,
        "status": status,
        "lastStep": last_step,
        "stepStatus": _text(row.get("stepStatus")),
        "lastSeen": last_seen,
        "offExport": hidden,
        "firstDetected": _text(prior.get("firstDetected")) or snapshot,
        "reason": reason,
        "active": True,
        "returnedAt": "",
    }


def update_registry(registry: object, projects: list[dict], snapshot: str) -> dict[str, dict]:
    """Registry after one check. projects is the full export plus carried hidden rows.

    Pure: returns a new dict. Entries are never deleted. One that no longer
    qualifies is kept with active False and returnedAt set.
    """
    entries: dict[str, dict] = {}
    if isinstance(registry, dict):
        for key, value in registry.items():
            if isinstance(value, dict):
                entries[str(key)] = dict(value)
    for row in projects:
        if not isinstance(row, dict):
            continue
        enrollment_id = _text(row.get("id"))
        if not enrollment_id:
            continue
        previous = entries.get(enrollment_id)
        kind = rejection_kind(row)
        if not kind and row.get("hidden") is True and not _is_closed(row):
            kind = "dropped"
        if kind:
            entries[enrollment_id] = _entry_from_row(row, kind, snapshot, previous)
        elif previous and previous.get("active"):
            entries[enrollment_id] = {**previous, "active": False, "returnedAt": snapshot}
    return entries


def _event_first_seen(events: list[dict]) -> dict[str, str]:
    """Earliest portal check an enrollment showed a rejected status, M/D/YYYY."""
    found: dict[str, tuple[str, str]] = {}
    for event in events or []:
        if not isinstance(event, dict):
            continue
        if _text(event.get("enrollment_status")).lower() not in REJECTED_STATUSES:
            continue
        enrollment_id = _text(event.get("enrollment_id"))
        stamp = _text(event.get("first_seen_at"))
        day = iso_day_text(stamp)
        if not enrollment_id or not day:
            continue
        if enrollment_id not in found or stamp < found[enrollment_id][0]:
            found[enrollment_id] = (stamp, day)
    return {key: value[1] for key, value in found.items()}


def _opp_id(opp: dict) -> str:
    return _text(opp.get("id") or opp.get("opp_id"))


def _opp_enrollment(opp: dict) -> str:
    from metrics.empower_linker import enrollment_id_on_opp

    return enrollment_id_on_opp(opp)


def build_rejected_view(
    payload: dict | None,
    registry: object = None,
    events: list[dict] | None = None,
    links: dict[str, dict] | None = None,
    opps: list[dict] | None = None,
    location_id: str = "",
    stage_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Rows for the Rejected table. No phone, email or address is copied."""
    source = payload if isinstance(payload, dict) else {}
    projects = [row for row in source.get("projects") or [] if isinstance(row, dict)]
    # Older snapshots mixed hidden rows into projects. A visible return wins on overlap.
    present = {_text(row.get("id")) for row in projects}
    for row in source.get("hiddenProjects") or []:
        if isinstance(row, dict) and _text(row.get("id")) not in present:
            projects.append(dict(row, hidden=True))
            present.add(_text(row.get("id")))
    snapshot = _text(source.get("snapshot"))
    merged = update_registry(registry, projects, snapshot)
    by_id = {_text(row.get("id")): row for row in projects}
    first_seen = _event_first_seen(events or [])
    opp_list = [opp for opp in (opps or []) if isinstance(opp, dict)]
    opps_by_id = {_opp_id(opp): opp for opp in opp_list}
    opp_by_enrollment: dict[str, dict] = {}
    for opp in opp_list:
        enrollment_id = _opp_enrollment(opp)
        if enrollment_id:
            opp_by_enrollment.setdefault(enrollment_id, opp)
    stage_names = stage_names or {}
    location = _text(location_id) or GHL_LOCATION_ID_DEFAULT

    def ghl_fields(enrollment_id: str) -> dict:
        link = (links or {}).get(enrollment_id) or {}
        linked_id = _text(link.get("opp_id")) if _text(link.get("status")) == "linked" else ""
        opp = opps_by_id.get(linked_id) or opp_by_enrollment.get(enrollment_id) or {}
        opp_id = linked_id or _opp_id(opp)
        if not opp_id:
            return {"ghlOppId": "", "ghlUrl": "", "ghlStage": "", "ghlStatus": ""}
        stage_id = _text(opp.get("pipelineStageId") or opp.get("pipeline_stage_id") or opp.get("stage_id"))
        return {
            "ghlOppId": opp_id,
            "ghlUrl": GHL_OPP_URL.format(location_id=location, opp_id=opp_id),
            "ghlStage": stage_names.get(stage_id, ""),
            "ghlStatus": _text(opp.get("status")).title(),
        }

    rows: list[dict] = []
    for enrollment_id, entry in merged.items():
        if not entry.get("active"):
            continue
        kind = _text(entry.get("kind"))
        if kind in {"status", "step"}:
            day = first_seen.get(enrollment_id) or snapshot_day_text(entry.get("firstDetected"))
        else:
            day = snapshot_day_text(entry.get("lastSeen"))
        live = by_id.get(enrollment_id) or {}
        rows.append(
            {
                "id": enrollment_id,
                "customer": _text(entry.get("customer")),
                "city": _text(entry.get("city")),
                "kind": kind,
                "kindLabel": KIND_LABELS.get(kind, kind),
                "status": _text(entry.get("status") or live.get("status")),
                "step": _text(entry.get("lastStep")),
                "stepStatus": _text(entry.get("stepStatus")),
                "date": day,
                "dateLabel": DATE_LABELS.get(kind, "Seen"),
                "reason": _text(entry.get("reason")),
                "offExport": entry.get("offExport") is True,
                **ghl_fields(enrollment_id),
            }
        )
    listed = {row["id"] for row in rows}
    shown_opps = {row["ghlOppId"] for row in rows if row.get("ghlOppId")}
    for link in (links or {}).values():
        if isinstance(link, dict) and _text(link.get("status")) == "linked" and _text(link.get("enrollment_id")) in by_id:
            shown_opps.add(_text(link.get("opp_id")))
    for opp in opp_list:
        if _text(opp.get("status")).lower() != "lost" or _opp_id(opp) in shown_opps:
            continue
        enrollment_id = _opp_enrollment(opp)
        if enrollment_id and (enrollment_id in listed or enrollment_id in by_id):
            continue
        stage_id = _text(opp.get("pipelineStageId") or opp.get("pipeline_stage_id") or opp.get("stage_id"))
        contact = opp.get("contact") if isinstance(opp.get("contact"), dict) else {}
        lost_reason = _text(opp.get("lostReasonId"))
        rows.append(
            {
                "id": enrollment_id or "—",
                "customer": _text(contact.get("name") or opp.get("name") or opp.get("contactName")),
                "city": "",
                "kind": "ghl_lost",
                "kindLabel": KIND_LABELS["ghl_lost"],
                "status": "Lost",
                "step": stage_names.get(stage_id, ""),
                "stepStatus": "",
                "date": iso_day_text(opp.get("lastStatusChangeAt")),
                "dateLabel": DATE_LABELS["ghl_lost"],
                "reason": "GHL opportunity is Lost" + ("" if lost_reason else ", no lost reason set"),
                "offExport": False,
                "ghlOppId": _opp_id(opp),
                "ghlUrl": GHL_OPP_URL.format(location_id=location, opp_id=_opp_id(opp)),
                "ghlStage": stage_names.get(stage_id, ""),
                "ghlStatus": "Lost",
            }
        )

    def sort_key(row: dict) -> tuple:
        parts = row["date"].split("/") if row["date"] else []
        try:
            stamp = date(int(parts[2]), int(parts[0]), int(parts[1])).toordinal()
        except (IndexError, ValueError):
            stamp = 0
        return (-stamp, row["id"])

    rows.sort(key=sort_key)
    counts = {kind: sum(1 for row in rows if row["kind"] == kind) for kind in KIND_LABELS}
    return {"rows": rows, "count": len(rows), "counts": counts, "registry": merged}


def registry_for_storage(entries: dict[str, dict], snapshot: str, updated_at: str) -> dict:
    return {"snapshot": snapshot, "entries": entries, "updatedAt": updated_at}


def load_registry(db) -> dict[str, dict]:
    try:
        snap = db.collection(REGISTRY_COLLECTION).document(REGISTRY_DOC_ID).get()
    except Exception:
        return {}
    if not getattr(snap, "exists", False):
        return {}
    data = snap.to_dict() or {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, dict) else {}


def save_registry(db, entries: dict[str, dict], snapshot: str, updated_at: str) -> None:
    db.collection(REGISTRY_COLLECTION).document(REGISTRY_DOC_ID).set(
        registry_for_storage(entries, snapshot, updated_at)
    )
