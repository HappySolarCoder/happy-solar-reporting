# -*- coding: utf-8 -*-

"""Empower+ shadow sync for linked opportunities.

Writes the allowed NYHEP custom fields onto linked open Empower+ opportunities.
pipelineStageId is sent on that same PUT only when EMPOWER_FORWARD_STAGE_MOVES
is the string "true".

The approved income tier is one of those fields. EnrollmentList column
"Approved Income Tier" is already ingested as project["tier"] (or
project["approvedIncomeTier"] when a poster sends that key). A blank cell
is not approved yet and is never written, so an opportunity tier is not
cleared. "Tier I - Low Income" and "Tier III - Moderate Income" are the
approved values on the Dec 10, 2026 snapshot. The portal is read-only:
this module never calls NYSERDA.

Stage rule (Evan, Dec 2 2026): Portal Creation Needed is GHL-only. While the
portal step still maps to it (Create an Enrollment), the opportunity stays
where it is. Once the portal is past that point, the GHL stage must equal the
mapped portal stage (GHL stages after Portal Creation carry the portal step
names), so the opportunity is moved forward or back to match, including out
of any GHL-only working stage that still exists.

Auto-create stays off unless EMPOWER_AUTO_CREATE_OPPS is the string "true".
Created opportunities are posted to GoHighLevel only. They are not inserted
into ghl_opportunities_v2, so this path does not feed funnel counts.

dry_run plans the writes and does not call GHL or Firestore.

Portal ingest calls this from after_ingest. That path performs GoHighLevel
writes only when EMPOWER_SHADOW_SYNC_ON_INGEST is the string "true" and
GHL_API_KEY is set. Nothing on vercel.json cron runs this sync.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
from pathlib import Path
from zoneinfo import ZoneInfo

API_DIR = Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from metrics.empower_alerts import evaluate_jobs, stall_summary
from metrics.empower_ghl_events import diff_ghl_stage_events, load_open_ghl_events
from metrics.empower_ids import (
    CONTACT_FIELD_EMPOWER_TIER,
    EMPOWER_PIPELINE_ID,
    EMPOWER_TIER_OPTIONS,
    FIELD_DUE,
    FIELD_EMPOWER_TIER,
    FIELD_EMPOWER_YES,
    FIELD_ENROLLMENT_ID,
    FIELD_ENROLLMENT_STATUS,
    FIELD_LAST_SYNCED,
    FIELD_PROGRAM,
    FIELD_STALL,
    FIELD_STEP,
    FIELD_STEP_SINCE,
    FIELD_STEP_STATUS,
    FIELD_TRADE_ALLY,
    FIELD_WITH,
    GHL_API_VERSION,
    GHL_LOCATION_ID_DEFAULT,
    GHL_STAGE_EVENTS,
    GHL_STAGE_ID_BY_NAME,
    GHL_STAGE_INDEX,
    GHL_STAGE_NAME,
    GHL_STAGES,
    GHL_USER_AGENT,
    NYHEP_STAGE_POS,
    PROGRAM_OPTIONS,
    STATUS_OPTIONS,
    TRADE_OPTIONS,
    USER_BROOKE,
    WITH_OPTIONS,
)
from metrics.empower_linker import (
    _opp_id,
    _stage_id,
    _text,
    custom_field_map,
    guarded_set,
    is_empower_opp,
    load_empower_opps,
    load_links,
    match_matches_by_id,
    persist_links,
    sync_links,
)
from metrics.nyhep_stage_events import owner_side, parse_mdy


PHOENIX = ZoneInfo("America/Phoenix")
GHL_BASE = "https://services.leadconnectorhq.com"

# PUT /opportunities/{id} customFields items use fieldValue. Confirmed on the
# HighLevel update-opportunity operation for this host and path. field_value
# is not the write key. Reads still accept field_value, value, fieldValue, and
# the warehouse fieldValueString shape.
CUSTOM_FIELD_VALUE_KEY = "fieldValue"

# Allowed opportunity custom fields. Stall Flag, Step Since, and Opportunity
# Empower+ Yes are never included, even when the portal has a value for them.
WRITABLE_FIELD_IDS = (
    FIELD_ENROLLMENT_ID,
    FIELD_STEP,
    FIELD_STEP_STATUS,
    FIELD_LAST_SYNCED,
    FIELD_PROGRAM,
    FIELD_EMPOWER_TIER,
    FIELD_ENROLLMENT_STATUS,
    FIELD_WITH,
    FIELD_TRADE_ALLY,
    FIELD_DUE,
)
WRITABLE_FIELDS = frozenset(WRITABLE_FIELD_IDS)
NEVER_WRITE_FIELD_IDS = frozenset(
    {FIELD_STALL, FIELD_STEP_SINCE, FIELD_EMPOWER_YES, CONTACT_FIELD_EMPOWER_TIER}
)
PUT_BODY_KEYS = frozenset({"customFields", "pipelineStageId"})

# Remaining do-not-move ids. Evan (Dec 2, 2026, 7:56 PM) lifted the hold on
# JKz9f2thfRtVeXtFGA4y and enrollment 1176564 so they follow the portal.
# Comfort Home / REA program text is still checked in _hold_reason.
HELD_ENROLLMENT_IDS = frozenset()
HELD_OPP_IDS = frozenset()

# Comfort Home "Install Started" shares the Final Project Submission stage. The plan always shows this flag.
COLLAPSED_STAGE_STEPS = ("Final Project Submission", "Install Started")
COLLAPSED_STAGE_NAME = "Final Project Submission"


def auto_create_enabled() -> bool:
    return _text(os.environ.get("EMPOWER_AUTO_CREATE_OPPS")).lower() == "true"


def shadow_on_ingest() -> bool:
    return _text(os.environ.get("EMPOWER_SHADOW_SYNC_ON_INGEST")).lower() == "true"


def forward_stage_moves_enabled() -> bool:
    """True only when EMPOWER_FORWARD_STAGE_MOVES is the string "true"."""
    return _text(os.environ.get("EMPOWER_FORWARD_STAGE_MOVES")).lower() == "true"


def program_option(project: dict) -> str:
    text = f"{project.get('program') or ''} {project.get('tier') or ''}".lower()
    if "comfort" in text:
        return "Comfort Home"
    if "rea" in text and "empower" not in text:
        return "REA"
    if "empower" in text:
        return "EmPower+"
    return ""


def trade_ally_option(project: dict) -> str:
    text = _text(project.get("installer")).lower()
    if "essential" in text:
        return "Essential Homes LLC"
    if "happy" in text:
        return "A Happy Day LLC"
    return ""


def with_option(project: dict, event: dict | None) -> str:
    stage = _text((event or {}).get("stage") or project.get("step"))
    todo = _text((event or {}).get("todo_stage") or project.get("todoStep"))
    on_todo = bool(project.get("onTodo") or project.get("on_todo") or (event or {}).get("on_todo"))
    side = owner_side(on_todo, stage, todo)
    if side == "ours":
        return "Us"
    if side == "program":
        return "Program"
    return "Unclear"


def _iso_day(value: object) -> str:
    """YYYY-MM-DD, or empty when the value is not a real calendar date."""
    if hasattr(value, "isoformat") and not isinstance(value, str):
        text = str(value.isoformat())[:10]
    else:
        text = _text(value)
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            text = text[:10]
        else:
            parsed = parse_mdy(text)
            text = parsed.isoformat() if parsed else ""
    if len(text) != 10:
        return ""
    try:
        date.fromisoformat(text)
    except ValueError:
        return ""
    return text


def _put_field(fields: dict[str, str], field_id: str, value: object) -> None:
    if field_id not in WRITABLE_FIELDS or field_id in NEVER_WRITE_FIELD_IDS:
        return
    text = _text(value)
    if text:
        fields[field_id] = text


# EnrollmentList "Approved Income Tier" is ingested as `tier`. A poster that
# also sends the column under its own name wins, including when that value
# is blank. stepStatus is the workflow step ("New", "Unscheduled / Awaiting
# Results"), not income verification. ToDoList.xlsx does not carry a tier.
_APPROVED_TIER_KEYS = ("approvedIncomeTier", "approved_income_tier")
_REQUESTED_TIER_KEYS = (
    "requestedIncomeTier",
    "requestedTier",
    "pendingIncomeTier",
    "pendingTier",
)
_UNAPPROVED_TIER_RE = re.compile(
    r"\b(?:pending|requested|request|unapproved|denied|in\s+review|not\s+approved)\b",
    re.IGNORECASE,
)
# Roman I / III are the portal's own spelling ("Tier I - Low Income",
# "Tier III - Moderate Income"). Tier II / 2 is not an Empower+ option.
_TIER_TOKEN_RE = re.compile(
    r"^(?:approved\s+)?tier\s*(iii|ii|i|[123])\b.*$|^(iii|ii|i|[123])$",
    re.IGNORECASE,
)
_TIER_OPTION_BY_TOKEN = {"1": "Tier 1", "i": "Tier 1", "3": "Tier 3", "iii": "Tier 3"}


def classify_income_tier(raw: object) -> dict[str, str]:
    """Map one portal cell onto a GHL option, or a reason not to write it.

    ``value`` is "Tier 1", "Tier 3", or "". ``reason`` is approved, empty,
    unapproved, or unknown. Empty and unapproved do not clear an opportunity.
    Unknown (Tier 2, a program label, anything else) is not written either.
    """
    text = _text(raw)
    if not text:
        return {"value": "", "reason": "empty", "raw": ""}
    if _UNAPPROVED_TIER_RE.search(text):
        return {"value": "", "reason": "unapproved", "raw": text}
    match = _TIER_TOKEN_RE.match(text)
    token = ""
    if match:
        token = (match.group(1) or match.group(2) or "").lower()
    value = _TIER_OPTION_BY_TOKEN.get(token, "")
    if value in EMPOWER_TIER_OPTIONS:
        return {"value": value, "reason": "approved", "raw": text}
    return {"value": "", "reason": "unknown", "raw": text}


def approved_income_tier(project: dict) -> dict[str, str]:
    """Approved income tier for one ingested enrollment.

    A requested or pending tier on another key is not the approved column.
    When the approved key is present and blank, `tier` is not a fallback.
    """
    if not isinstance(project, dict):
        return {"value": "", "reason": "empty", "raw": ""}
    explicit = False
    raw = ""
    for key in _APPROVED_TIER_KEYS:
        if key in project:
            explicit = True
            raw = _text(project.get(key))
            break
    if not explicit:
        raw = _text(project.get("tier"))
    decision = classify_income_tier(raw)
    if decision["reason"] != "empty":
        return decision
    for key in _REQUESTED_TIER_KEYS:
        requested = _text(project.get(key))
        if requested:
            return {"value": "", "reason": "unapproved", "raw": requested}
    return decision


def _log_tier_change(opp_id: str, old: str, new: str) -> None:
    old_text = old if old else "(empty)"
    print(
        f"empower_ghl_sync tier change opp={opp_id} old={old_text} new={new}",
        file=sys.stderr,
    )


def _log_tier_skip(enrollment_id: str, opp_id: str, reason: str, raw: str) -> None:
    print(
        f"empower_ghl_sync tier skip enrollment={enrollment_id} opp={opp_id} "
        f"reason={reason} value={raw}",
        file=sys.stderr,
    )


def desired_fields(
    project: dict,
    event: dict | None,
    *,
    stall: str,
    today,
) -> dict[str, str]:
    """Allowed field id -> value. Empty values are omitted.

    stall is ignored. Stall Flag and Step Since are never written.
    """
    del stall
    status = _text(project.get("status"))
    if status.lower() == "open":
        status = "Open"
    elif status.lower() in {"closed", "completed", "complete"}:
        status = "Closed"
    elif status.lower() in {"cancelled", "canceled"}:
        status = "Cancelled"
    program = program_option(project)
    trade = trade_ally_option(project)
    who = with_option(project, event)
    fields: dict[str, str] = {}
    _put_field(fields, FIELD_ENROLLMENT_ID, project.get("id"))
    _put_field(fields, FIELD_STEP, project.get("step"))
    _put_field(fields, FIELD_STEP_STATUS, project.get("stepStatus") or project.get("step_status"))
    _put_field(fields, FIELD_LAST_SYNCED, today.isoformat())
    if program in PROGRAM_OPTIONS and program not in {"Comfort Home", "REA"}:
        _put_field(fields, FIELD_PROGRAM, program)
    tier = approved_income_tier(project)
    if tier["value"] in EMPOWER_TIER_OPTIONS:
        _put_field(fields, FIELD_EMPOWER_TIER, tier["value"])
    if status in STATUS_OPTIONS:
        _put_field(fields, FIELD_ENROLLMENT_STATUS, status)
    if who in WITH_OPTIONS:
        _put_field(fields, FIELD_WITH, who)
    if trade in TRADE_OPTIONS:
        _put_field(fields, FIELD_TRADE_ALLY, trade)
    _put_field(fields, FIELD_DUE, _iso_day(project.get("due")))
    return fields


def _values_match(field_id: str, previous: str, desired: str) -> bool:
    if previous == desired:
        return True
    if field_id == FIELD_EMPOWER_TIER:
        # "1" or "Tier I - Low Income" already stored on the opp is Tier 1.
        return classify_income_tier(previous)["value"] == desired and desired in EMPOWER_TIER_OPTIONS
    if field_id in {FIELD_DUE, FIELD_LAST_SYNCED}:
        left = _iso_day(previous)
        right = _iso_day(desired)
        return bool(left) and left == right
    return False


def changed_custom_fields(current: dict[str, str], desired: dict[str, str]) -> list[dict[str, str]]:
    changes = []
    for field_id in WRITABLE_FIELD_IDS:
        if field_id in NEVER_WRITE_FIELD_IDS or field_id not in desired:
            continue
        value = _text(desired.get(field_id))
        if not value:
            continue
        previous = "" if current.get(field_id) is None else str(current.get(field_id)).strip()
        if _values_match(field_id, previous, value):
            continue
        changes.append({"id": field_id, CUSTOM_FIELD_VALUE_KEY: value})
    return changes


def opportunity_put_body(changes: list[dict], stage_id: str) -> dict:
    """Body for PUT /opportunities/{id}. Only allowed fields and a forward stage."""
    fields = []
    for row in changes:
        if not isinstance(row, dict):
            continue
        field_id = _text(row.get("id"))
        value = _text(row.get(CUSTOM_FIELD_VALUE_KEY))
        if field_id not in WRITABLE_FIELDS or field_id in NEVER_WRITE_FIELD_IDS or not value:
            continue
        fields.append({"id": field_id, CUSTOM_FIELD_VALUE_KEY: value})
    body: dict = {}
    if fields:
        body["customFields"] = fields
    if stage_id:
        body["pipelineStageId"] = stage_id
    return {key: body[key] for key in body if key in PUT_BODY_KEYS}


def mapped_stage_id(step: str) -> str:
    """GHL stage id for a portal step. Empty when the step is not in the map."""
    pos = NYHEP_STAGE_POS.get(_text(step))
    if not isinstance(pos, int) or pos < 0 or pos >= len(GHL_STAGES):
        return ""
    return GHL_STAGES[pos][1]


def _portal_open(project: dict) -> bool:
    return _text(project.get("status")).lower() in {"open", "active", ""}


def _pipeline_id_mismatch(opp: dict) -> bool:
    """True when the opportunity names a pipeline that is not Empower+."""
    return bool(_text(opp.get("pipelineId") or opp.get("pipeline_id"))) and not is_empower_opp(opp)


def _hold_reason(project: dict, opp: dict | None = None) -> str:
    """Comfort Home, REA, and the held enrollment/opp are not written."""
    if _text(project.get("id")) in HELD_ENROLLMENT_IDS:
        return "held_enrollment"
    if opp is not None and _opp_id(opp) in HELD_OPP_IDS:
        return "held_opp"
    program = program_option(project)
    if program == "Comfort Home":
        return "comfort_home"
    if program == "REA":
        return "rea"
    return ""


def _stage_hold(project: dict, opp: dict | None, reason: str) -> dict:
    step = _text(project.get("step"))
    mapped_id = mapped_stage_id(step)
    current_id = _stage_id(opp) if isinstance(opp, dict) else ""
    return {
        "enrollmentId": _text(project.get("id")),
        "oppId": _opp_id(opp) if isinstance(opp, dict) else "",
        "reason": reason,
        "currentStage": GHL_STAGE_NAME.get(current_id, ""),
        "mappedStage": GHL_STAGE_NAME.get(mapped_id, ""),
    }


PORTAL_CREATION_POS = GHL_STAGE_INDEX[GHL_STAGE_ID_BY_NAME["Portal Creation Needed"]]


def portal_pipeline_stage_id(project: dict, opp: dict) -> tuple[str, str]:
    """Stage id to send so GHL equals the mapped portal stage, and why none is sent.

    Nothing moves while the portal step maps to Portal Creation Needed or an
    earlier stage. Past that point the opportunity is moved to the mapped
    stage, forward or back, including out of GHL-only working stages (Evan,
    Dec 2 2026 6:49 PM: exact match for every stage after Portal Creation).
    Held enrollments/opps, Comfort Home, REA and other pipelines never move.
    """
    if not is_empower_opp(opp):
        return "", "other_pipeline"
    if _text(opp.get("status")).lower() not in {"", "open"}:
        return "", "ghl_not_open"
    held = _hold_reason(project, opp)
    if held:
        return "", held
    current_id = _stage_id(opp)
    step = _text(project.get("step"))
    mapped_pos = NYHEP_STAGE_POS.get(step)
    if mapped_pos is None:
        return "", "unmapped_step"
    if mapped_pos <= PORTAL_CREATION_POS:
        return "", "portal_creation"
    current_pos = GHL_STAGE_INDEX.get(current_id)
    if current_pos is None:
        return "", "unknown_current_stage"
    if mapped_pos == current_pos:
        return "", "in_sync"
    stage_id = mapped_stage_id(step)
    if not stage_id:
        return "", "unmapped_step"
    return stage_id, ""


# Older name kept for callers and tests.
forward_pipeline_stage_id = portal_pipeline_stage_id


def mapping_flags(projects: list[dict]) -> list[dict]:
    """The Install Scheduled collapse stays visible on every plan."""
    note = {
        "flag": "collapsed_stage_mapping",
        "steps": list(COLLAPSED_STAGE_STEPS),
        "mappedStage": COLLAPSED_STAGE_NAME,
        "mappedStageId": GHL_STAGE_ID_BY_NAME[COLLAPSED_STAGE_NAME],
        "note": (
            "Final Project Submission and Install Started both map to Final Project Submission. "
            "Mapping kept."
        ),
    }
    rows = [note]
    for project in projects:
        if not isinstance(project, dict):
            continue
        step = _text(project.get("step"))
        if step not in COLLAPSED_STAGE_STEPS:
            continue
        rows.append(
            {
                "flag": "collapsed_stage_mapping",
                "enrollmentId": _text(project.get("id")),
                "step": step,
                "mappedStage": COLLAPSED_STAGE_NAME,
                "mappedStageId": GHL_STAGE_ID_BY_NAME[COLLAPSED_STAGE_NAME],
            }
        )
    return rows


def _phoenix_day(now: datetime | None):
    moment = now or datetime.now(PHOENIX)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=PHOENIX)
    return moment.astimezone(PHOENIX).date()


def run_shadow_sync(
    projects: list[dict],
    opps: list[dict],
    links: list[dict] | None = None,
    nyhep_events: list[dict] | None = None,
    *,
    contacts: dict[str, dict] | None = None,
    matches: list[dict] | None = None,
    open_ghl_events: dict | None = None,
    existing_links: dict[str, dict] | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    client: Callable[[str, str, dict | None], dict] | None = None,
    db=None,
    as_of=None,
) -> dict[str, Any]:
    """Plan or apply field puts, forward stage moves, stage events, and links.

    Stage moves require EMPOWER_FORWARD_STAGE_MOVES=true. The default sends
    fields only. dry_run does not call the client or Firestore.
    """
    moment = now or datetime.now(PHOENIX)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=PHOENIX)
    now_iso = moment.astimezone(PHOENIX).isoformat()
    today = _phoenix_day(moment)
    link_rows = list(links or [])
    if existing_links:
        for row in existing_links.values():
            if isinstance(row, dict):
                link_rows.append(row)
    changed_links = sync_links(projects, matches, opps, contacts, existing_links, now=now_iso)
    merged_links = { _text(row.get("enrollment_id")): row for row in link_rows if _text(row.get("enrollment_id")) }
    for _doc_id, body in changed_links:
        if body.get("enrollment_id"):
            merged_links[body["enrollment_id"]] = body

    events_by_enroll = {}
    for event in nyhep_events or []:
        if isinstance(event, dict) and event.get("ended_at") is None and _text(event.get("enrollment_id")):
            events_by_enroll[_text(event.get("enrollment_id"))] = event
    opps_by_id = {_opp_id(opp): opp for opp in opps if isinstance(opp, dict)}
    ghl_event_rows = []
    for pair in (open_ghl_events or {}).values():
        if isinstance(pair, tuple) and len(pair) == 2 and isinstance(pair[1], dict):
            ghl_event_rows.append(pair[1])
        elif isinstance(pair, dict):
            ghl_event_rows.append(pair)
    breaches = evaluate_jobs(
        projects,
        opps,
        list(merged_links.values()),
        nyhep_events,
        ghl_event_rows,
        as_of or today,
        snapshot_day=as_of,
        today=today,
    )
    puts = []
    skipped_auto = []
    auto_creates = []
    stage_skips = []
    tier_changes = []
    tier_skips = []
    moves_on = forward_stage_moves_enabled()
    for project in projects:
        if not isinstance(project, dict):
            continue
        enrollment_id = _text(project.get("id"))
        link = merged_links.get(enrollment_id) or {}
        if not _portal_open(project):
            continue
        if link.get("status") == "linked" and link.get("other_pipeline"):
            if moves_on:
                stage_skips.append(_stage_hold(project, opps_by_id.get(_text(link.get("opp_id"))), "other_pipeline"))
            continue
        linked = link.get("status") == "linked" and not link.get("other_pipeline")
        opp = opps_by_id.get(_text(link.get("opp_id"))) if linked else None
        if isinstance(opp, dict) and _pipeline_id_mismatch(opp):
            if moves_on:
                stage_skips.append(_stage_hold(project, opp, "other_pipeline"))
            continue
        hold = _hold_reason(project, opp if isinstance(opp, dict) else None)
        if hold:
            stage_skips.append(_stage_hold(project, opp if isinstance(opp, dict) else None, hold))
            continue
        if not isinstance(opp, dict):
            orphan = (
                _text(project.get("status")).lower() in {"open", "active"}
                and not link.get("other_pipeline")
                and not _text(link.get("opp_id"))
                and not _text(link.get("contact_id"))
                and not _text(link.get("suggested_opp_id"))
            )
            if orphan:
                skipped_auto.append({"enrollmentId": enrollment_id, "reason": "auto_create_disabled"})
            continue
        stall = stall_summary(breaches, enrollment_id=enrollment_id, opp_id=_opp_id(opp))
        current_fields = custom_field_map(opp.get("customFields"))
        tier = approved_income_tier(project)
        if tier["reason"] in {"unknown", "unapproved"}:
            _log_tier_skip(enrollment_id, _opp_id(opp), tier["reason"], tier["raw"])
            tier_skips.append(
                {
                    "enrollmentId": enrollment_id,
                    "oppId": _opp_id(opp),
                    "reason": tier["reason"],
                    "value": tier["raw"],
                }
            )
        desired = desired_fields(project, events_by_enroll.get(enrollment_id), stall=stall, today=today)
        changes = changed_custom_fields(current_fields, desired)
        tier_change = next((row for row in changes if row.get("id") == FIELD_EMPOWER_TIER), None)
        if tier_change:
            old_tier = current_fields.get(FIELD_EMPOWER_TIER, "")
            new_tier = _text(tier_change.get(CUSTOM_FIELD_VALUE_KEY))
            _log_tier_change(_opp_id(opp), old_tier, new_tier)
            tier_changes.append(
                {
                    "enrollmentId": enrollment_id,
                    "oppId": _opp_id(opp),
                    "old": old_tier,
                    "new": new_tier,
                }
            )
        stage_id = ""
        stage_move = None
        if moves_on:
            stage_id, reason = portal_pipeline_stage_id(project, opp)
            if reason:
                stage_skips.append(_stage_hold(project, opp, reason))
            elif stage_id:
                current_id = _stage_id(opp)
                stage_move = {
                    "direction": (
                        "back"
                        if GHL_STAGE_INDEX.get(stage_id, -1) < GHL_STAGE_INDEX.get(current_id, -1)
                        else "forward"
                    ),
                    "enrollmentId": enrollment_id,
                    "oppId": _opp_id(opp),
                    "fromStage": GHL_STAGE_NAME.get(current_id, ""),
                    "fromStageId": current_id,
                    "toStage": GHL_STAGE_NAME.get(stage_id, ""),
                    "toStageId": stage_id,
                }
        body = opportunity_put_body(changes, stage_id)
        if not body:
            continue
        put = {"oppId": _opp_id(opp), "enrollmentId": enrollment_id, "body": body}
        if stage_move:
            put["stageMove"] = stage_move
        puts.append(put)

    if auto_create_enabled():
        for project in projects:
            if not isinstance(project, dict):
                continue
            enrollment_id = _text(project.get("id"))
            link = merged_links.get(enrollment_id) or {}
            if _hold_reason(project):
                continue
            if link.get("status") == "linked" or link.get("contact_id") or link.get("opp_id"):
                continue
            if _text(project.get("status")).lower() not in {"open", "active"}:
                continue
            stage_id = mapped_stage_id(_text(project.get("step")))
            match = (match_matches_by_id(matches).get(enrollment_id) or {})
            create = {
                "enrollmentId": enrollment_id,
                "pipelineId": EMPOWER_PIPELINE_ID,
                "pipelineStageId": stage_id,
                "source": "NYHEP",
                "assignedTaskUser": USER_BROOKE,
                "hasTransientContact": bool(match.get("phone") or match.get("email") or match.get("name")),
            }
            auto_creates.append(create)
        skipped_auto = [row for row in skipped_auto if row["enrollmentId"] not in {item["enrollmentId"] for item in auto_creates}]

    enrollment_by_opp = {
        _text(body.get("opp_id")): _text(body.get("enrollment_id"))
        for body in merged_links.values()
        if body.get("status") == "linked" and body.get("opp_id") and not body.get("other_pipeline")
    }
    event_changes = diff_ghl_stage_events(
        open_ghl_events or {},
        opps,
        enrollment_by_opp,
        now_iso=now_iso,
        source="sync",
    )
    plan = {
        "dryRun": dry_run,
        "puts": puts,
        "autoCreates": auto_creates if auto_create_enabled() else [],
        "skippedAutoCreates": skipped_auto,
        "stageEvents": [{"id": doc_id, "body": body} for doc_id, body in event_changes],
        "links": [{"id": doc_id, "body": body} for doc_id, body in changed_links],
        "autoCreateEnabled": auto_create_enabled(),
        "forwardStageMovesEnabled": moves_on,
        "mappingFlags": mapping_flags(projects),
        "stageSkips": stage_skips,
        "tierChanges": tier_changes,
        "tierSkips": tier_skips,
    }
    if dry_run or client is None and db is None:
        return plan
    if not dry_run and client is not None:
        for put in puts:
            try:
                client("PUT", f"/opportunities/{put['oppId']}", put["body"])
                put["sent"] = True
            except Exception as exc:
                put["sent"] = False
                put["error"] = type(exc).__name__
                print(
                    f"empower_ghl_sync put failed opp={put['oppId']} error={type(exc).__name__}",
                    file=sys.stderr,
                )
        if auto_create_enabled():
            for create in auto_creates:
                client(
                    "POST",
                    "/opportunities/",
                    {
                        "pipelineId": create["pipelineId"],
                        "pipelineStageId": create["pipelineStageId"],
                        "locationId": os.environ.get("GHL_LOCATION_ID") or GHL_LOCATION_ID_DEFAULT,
                        "status": "open",
                        "source": "NYHEP",
                        "name": create["enrollmentId"],
                        "customFields": [
                            {"id": FIELD_ENROLLMENT_ID, CUSTOM_FIELD_VALUE_KEY: create["enrollmentId"]}
                        ],
                    },
                )
                client(
                    "POST",
                    "/contacts/tasks",
                    {
                        "title": f"Review NYHEP enrollment {create['enrollmentId']}",
                        "assignedTo": USER_BROOKE,
                    },
                )
    if not dry_run and db is not None:
        persist_links(db, changed_links)
        for doc_id, body in event_changes:
            guarded_set(db, GHL_STAGE_EVENTS, doc_id, body)
    return plan


def ghl_http(method: str, path: str, body: dict | None, api_key: str) -> dict:
    """Live GHL call. Callers must not reach this without an explicit sync request."""
    import urllib.request

    if not api_key:
        raise RuntimeError("missing_env:GHL_API_KEY")
    url = GHL_BASE + path
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Version": GHL_API_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": GHL_USER_AGENT,
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def after_ingest(db, cleaned: dict, matches: list | None) -> dict[str, int]:
    """Warehouse link and stage-event maintenance. No GHL writes unless explicitly enabled.

    An empty Empower+ warehouse and no transient matches write nothing, so a
    portal snapshot post stays the same shape.
    """
    projects = [row for row in (cleaned.get("projects") or []) if isinstance(row, dict)]
    opps = load_empower_opps(db)
    match_rows = matches or []
    open_events = load_open_ghl_events(db)
    if not match_rows and not opps and not open_events:
        return {"linkWrites": 0, "ghlStageEventWrites": 0}
    client = None
    # Ingest never calls GoHighLevel unless this flag is explicitly true.
    # The default is off, so a portal post cannot move or create opportunities.
    # pipelineStageId is added to those puts only when EMPOWER_FORWARD_STAGE_MOVES
    # is also the string "true".
    if shadow_on_ingest():
        api_key = os.environ.get("GHL_API_KEY") or ""
        if api_key:
            def client(method, path, body, api_key=api_key):
                return ghl_http(method, path, body, api_key)
    plan = run_shadow_sync(
        projects,
        opps,
        existing_links=load_links(db),
        open_ghl_events=open_events,
        matches=match_rows,
        dry_run=False,
        client=client,
        db=db,
    )
    sent = client is not None
    delivered = [put for put in plan["puts"] if put.get("sent")] if sent else []
    return {
        "linkWrites": len(plan["links"]),
        "ghlStageEventWrites": len(plan["stageEvents"]),
        "ghlPuts": len(delivered),
        "ghlStageMoves": sum(1 for put in delivered if put.get("body", {}).get("pipelineStageId")),
        "ghlPutErrors": sum(1 for put in plan["puts"] if put.get("sent") is False) if sent else 0,
        "tierChanges": sum(
            1
            for put in delivered
            if any(
                row.get("id") == FIELD_EMPOWER_TIER
                for row in (put.get("body") or {}).get("customFields") or []
            )
        ),
    }


def _wants_dry_run(path: str, body: dict) -> bool:
    query = parse_qs(urlparse(path).query)
    flag = (query.get("dry_run", [""])[0] or body.get("dry_run") or body.get("dryRun") or "")
    return str(flag).strip().lower() in {"1", "true", "yes"}


def _read_json(handler: BaseHTTPRequestHandler) -> dict:
    length = int(handler.headers.get("Content-Length") or "0")
    raw = handler.rfile.read(length) if length else b""
    if not raw:
        return {}
    payload = json.loads(raw.decode("utf-8") or "{}")
    if not isinstance(payload, dict):
        raise ValueError("invalid_body")
    return payload


def _write(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    raw = json.dumps(payload, default=str).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


class handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def do_POST(self) -> None:
        from empower_portal import view_identity

        if view_identity(self.headers) is None:
            _write(self, 401, {"ok": False, "error": "unauthorized"})
            return
        try:
            body = _read_json(self)
        except Exception:
            _write(self, 400, {"ok": False, "error": "invalid_body"})
            return
        dry_run = _wants_dry_run(self.path, body)
        try:
            from empower_portal_ingest import get_db, load_latest
            from metrics.nyhep_stage_events import load_open_events

            db = get_db()
            latest = load_latest(db) or {}
            projects = latest.get("projects") or []
            opps = body.get("opportunities") if isinstance(body.get("opportunities"), list) else load_empower_opps(db)
            open_nyhep = load_open_events(db)
            nyhep_events = [row[1] for row in open_nyhep.values() if isinstance(row, tuple) and len(row) == 2]
            client = None
            if not dry_run:
                api_key = os.environ.get("GHL_API_KEY") or ""
                if not api_key:
                    _write(self, 500, {"ok": False, "error": "missing_env", "missing": ["GHL_API_KEY"]})
                    return

                def client(method, path, payload, api_key=api_key):
                    return ghl_http(method, path, payload, api_key)

            plan = run_shadow_sync(
                projects,
                opps,
                nyhep_events=nyhep_events,
                existing_links=load_links(db),
                open_ghl_events=load_open_ghl_events(db),
                matches=body.get("matches") if isinstance(body.get("matches"), list) else None,
                dry_run=dry_run,
                client=client,
                db=None if dry_run else db,
            )
        except Exception:
            _write(self, 500, {"ok": False, "error": "warehouse_unavailable"})
            return
        _write(self, 200, {"ok": True, "plan": plan})


Handler = handler
