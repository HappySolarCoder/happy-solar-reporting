# -*- coding: utf-8 -*-

"""Vercel Python function: /api/metrics/opportunities_created

Metric: Opportunities Created
Definition: Opportunities created (front half of the funnel), plus a booking-date
rebook when the hub booked an appointment and did not create a regional opportunity that day.
Calculation: count distinct opportunities created in included pipelines (Buffalo, Syracuse, Rochester, Virtual),
excluding specific pipelines (Rehash, Sweeper, Inbound/Lead Locker), by createdAt.
Also one credit per contact per America/New_York day when a countable appointment's
dateAdded falls in the window and that contact has no in-scope opportunity created
the same day. The credit is the contact's most recent regional opportunity.
Time filter: opportunity createdAt, or the appointment booking time, both America/New_York.

This endpoint supports the two requested “cards” via breakdowns:
- created_by_setter_last_name
- created_by_lead_gen_source

Params:
- year, month (defaults to current UTC year/month)
- format=json

Data sources (v2):
- ghl_opportunities_v2 (grain)
- ghl_pipelines_v2 (pipeline name)
- roster_people_v1 (owner display_name via ghl_user_id)
- ghl_contacts_v2 (setter + lead source)
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from google.oauth2 import service_account
from google.cloud import firestore

METRICS_DIR = Path(__file__).resolve().parent
if str(METRICS_DIR) not in sys.path:
    sys.path.insert(0, str(METRICS_DIR))

from closer_exclusions import assigned_user_id, is_excluded_closer
from ghl_user_names import load_ghl_user_names
from pipeline_scope import NON_FUNNEL_PIPELINE_IDS, is_non_funnel_pipeline, pipeline_in_scope, truthy_flag
from lead_gen_source import inbound_source_label
from leadgen_bucket import BUCKETS, leadgen_bucket
from sweeper_rehash_attribution import (
    attributed_last_name,
    lead_source_matches,
    self_gen_count_label,
    sweeper_rehash_last_name,
)

OWNER_NAME_OVERRIDES = {
    "0fhsjcmlntce0cpjyfhj": "William Breen",
}


def compact_str(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def looks_like_identifier(value: Any) -> bool:
    text = compact_str(value)
    if not text or " " in text or len(text) < 12:
        return False
    return all(ch.isalnum() or ch in {"-", "_"} for ch in text)


def best_person_name(record: dict[str, Any] | None, *, fallback: str = "") -> str:
    if not isinstance(record, dict):
        return fallback
    candidates = [
        record.get("name"),
        record.get("displayName"),
        record.get("fullName"),
        " ".join(part for part in (compact_str(record.get("firstName")), compact_str(record.get("lastName"))) if part),
        record.get("firstName"),
        record.get("lastName"),
        record.get("userName"),
        record.get("agentName"),
    ]
    for candidate in candidates:
        text = compact_str(candidate)
        if text and not looks_like_identifier(text):
            return text
    return fallback


def normalize_person_display(value: Any, *, empty: str) -> str:
    s = " ".join(str(value or "").strip().split())
    if not s:
        return empty
    low = s.lower()
    if low in {"none", "null", "n/a"}:
        return "none"
    if low in {"unassigned", "unknown"}:
        return "unassigned"
    return s


def pick_better_person_display(current: str | None, candidate: str) -> str:
    if not current or current == candidate:
        return candidate

    def score(v: str) -> tuple[int, int, int]:
        return (
            0 if v == v.lower() else 1,
            sum(1 for idx, ch in enumerate(v) if idx > 0 and ch.isupper()),
            -len(v),
        )

    return candidate if score(candidate) > score(current) else current


def add_casefold_count(
    counts: dict[str, int],
    labels: dict[str, str],
    raw_value: Any,
    *,
    empty: str,
    delta: int = 1,
) -> str:
    display = normalize_person_display(raw_value, empty=empty)
    key = display.casefold()
    labels[key] = pick_better_person_display(labels.get(key), display)
    counts[key] = counts.get(key, 0) + delta
    return labels[key]


def finalize_casefold_counts(counts: dict[str, int], labels: dict[str, str]) -> dict[str, int]:
    return {
        labels[key]: value
        for key, value in sorted(counts.items(), key=lambda kv: (-kv[1], labels.get(kv[0], kv[0])))
        if value > 0
    }


@dataclass(frozen=True)
class MetricContract:
    metric_name: str = "Opportunities Created"
    unit: str = "count"

    # collections
    opp_collection: str = "ghl_opportunities_v2"
    contact_collection: str = "ghl_contacts_v2"
    pipeline_collection: str = "ghl_pipelines_v2"
    users_collection: str = "ghl_users_v2"

    # time
    timezone: str = "America/New_York"
    created_at_field: str = "createdAt"  # ISO string

    # pipeline scoping
    included_pipeline_names: tuple[str, ...] = ("buffalo", "syracuse", "rochester", "virtual")  # pipeline name; not lead source
    # NOTE (2026-03-15): rehash + sweeper are INCLUDED for "opportunities created" counts.
    excluded_pipeline_names: tuple[str, ...] = ("inbound/lead locker",)

    # breakdown fields (already used in Sales)
    setter_last_name_contact_cf_id: str = "Eq4NLTSkJ56KTxbxypuE"
    # Opportunity "Setter Last Name" (opportunity.setter_last_name). Not the contact field id:
    # a later booking form overwrites the contact, and must not relabel this opp's month.
    setter_last_name_opportunity_cf_id: str = "6yC1MxhJn9AkVMbAYAUU"
    lead_gen_source_contact_cf_id: str = "hd5QqHEOVSsPom5bJ32P"
    # Contact "Sweeper/Rehash Last Name". Same id may also sit on the opportunity.
    sweeper_rehash_last_name_cf_id: str = "HWfjOp8MvE6soxBAL75f"


def get_db() -> firestore.Client:
    # Historical reads see each revived opp's frozen cycles (cycle_view.py).
    try:
        from cycle_view import cycle_aware as _cycle_aware
    except ImportError:  # pragma: no cover - api/ on sys.path instead of api/metrics/
        from metrics.cycle_view import cycle_aware as _cycle_aware

    creds_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON")
    project_id = os.environ.get("GCP_PROJECT_ID")
    database_id = os.environ.get("FIRESTORE_DATABASE_ID")

    if not (creds_json and project_id and database_id):
        missing = [
            k
            for k in ("FIREBASE_SERVICE_ACCOUNT_JSON", "GCP_PROJECT_ID", "FIRESTORE_DATABASE_ID")
            if not os.environ.get(k)
        ]
        raise RuntimeError(f"Missing required env vars: {', '.join(missing)}")

    creds_dict = json.loads(creds_json)
    creds = service_account.Credentials.from_service_account_info(creds_dict)
    return _cycle_aware(firestore.Client(project=project_id, database=database_id, credentials=creds))


def month_window(year: int, month: int, tz_name: str) -> tuple[datetime, datetime, str, str]:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    start_local = datetime(year, month, 1, 0, 0, 0, tzinfo=tz)
    if month == 12:
        end_local = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=tz)
    else:
        end_local = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=tz)
    return start_local, end_local, start_local.isoformat(), end_local.isoformat()


def parse_date_ymd(s: str | None) -> tuple[int,int,int] | None:
    if not s or not isinstance(s, str):
        return None
    t = s.strip()
    try:
        y, m, d = [int(x) for x in t.split('-')]
        return y, m, d
    except Exception:
        return None


def date_range_window(start_ymd: str, end_ymd: str, tz_name: str) -> tuple[datetime, datetime, str, str]:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    sp = parse_date_ymd(start_ymd)
    ep = parse_date_ymd(end_ymd)
    if not (sp and ep):
        raise ValueError('Invalid start/end date; expected YYYY-MM-DD')
    sy, sm, sd = sp
    ey, em, ed = ep
    start_local = datetime(sy, sm, sd, 0, 0, 0, tzinfo=tz)
    end_local = datetime(ey, em, ed, 0, 0, 0, tzinfo=tz) + timedelta(days=1)
    return start_local, end_local, start_local.isoformat(), end_local.isoformat()



def parse_iso_dt(s: str) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def contact_custom_field(contact: dict | None, cf_id: str) -> Any:
    if not isinstance(contact, dict):
        return None
    for cf in (contact.get("customFields") or []):
        if isinstance(cf, dict) and cf.get("id") == cf_id:
            return cf.get("value")
    return None


def pipeline_id_keys(raw: Any) -> list[str]:
    """Lookup keys for a pipelineId. compact_str and raw str() can differ (whitespace)."""
    keys: list[str] = []
    seen: set[str] = set()
    raw_s = "" if raw is None else str(raw)
    for candidate in (compact_str(raw), raw_s.strip(), raw_s):
        if candidate and candidate not in seen:
            seen.add(candidate)
            keys.append(candidate)
    return keys


def remember_pipeline_name(m: dict[str, str], name: Any, *raw_ids: Any) -> None:
    if not name:
        return
    name_s = str(name)
    for raw in raw_ids:
        for key in pipeline_id_keys(raw):
            m[key] = name_s


def resolve_pipeline_name(pipe_names: dict[str, str], raw_id: Any, *, fallback: str = "unknown") -> str:
    for key in pipeline_id_keys(raw_id):
        hit = pipe_names.get(key)
        if hit:
            return hit
    return compact_str(raw_id) or str(raw_id or "") or fallback


def load_contacts_by_ids(db: firestore.Client, contact_ids) -> dict[str, dict]:
    """Bounded ghl_contacts_v2 get_all for contactIds on the already-fetched opp set."""
    contacts_map: dict[str, dict] = {}
    needed: list[str] = []
    seen: set[str] = set()
    for raw in contact_ids:
        cid = compact_str(raw)
        if not cid or cid in seen:
            continue
        seen.add(cid)
        needed.append(cid)
    refs = [db.collection("ghl_contacts_v2").document(cid) for cid in needed]
    for i in range(0, len(refs), 300):
        for snap in db.get_all(refs[i : i + 300]):
            if not snap.exists:
                continue
            d = snap.to_dict() or {}
            cid = compact_str(d.get("id") or snap.id)
            if cid:
                contacts_map[cid] = d
            if snap.id:
                contacts_map[compact_str(snap.id)] = d
    for cid in needed:
        if cid in contacts_map:
            continue
        misses = list(
            db.collection("ghl_contacts_v2").where("id", "==", cid).limit(1).stream()
        )
        if misses:
            contacts_map[cid] = misses[0].to_dict() or {}
    return contacts_map


def pipeline_name_lookup(db: firestore.Client, pipeline_ids) -> dict[str, str]:
    """Bounded ghl_pipelines_v2 get_all for pipelineIds on the already-fetched opp set.

    Store every id alias (compact_str, strip, raw str, snap.id, field id) so the
    include filter's raw str(pipelineId) still resolves to the pipeline name.
    """
    m: dict[str, str] = {}
    needed: list[str] = []
    seen: set[str] = set()
    for raw in pipeline_ids:
        for pid in pipeline_id_keys(raw):
            if pid in seen:
                continue
            seen.add(pid)
            needed.append(pid)
    refs = [db.collection("ghl_pipelines_v2").document(pid) for pid in needed]
    for i in range(0, len(refs), 300):
        for snap in db.get_all(refs[i : i + 300]):
            if not snap.exists:
                continue
            d = snap.to_dict() or {}
            remember_pipeline_name(m, d.get("name"), d.get("id"), snap.id)
    for pid in needed:
        if any(key in m for key in pipeline_id_keys(pid)):
            name = next(m[key] for key in pipeline_id_keys(pid) if key in m)
            remember_pipeline_name(m, name, pid)
            continue
        misses = list(
            db.collection("ghl_pipelines_v2").where("id", "==", pid).limit(1).stream()
        )
        if misses:
            d = misses[0].to_dict() or {}
            remember_pipeline_name(m, d.get("name"), d.get("id"), misses[0].id, pid)
    return m


def _ghl_doc_name(data: dict) -> str | None:
    if not isinstance(data, dict):
        return None
    return compact_str(data.get("name")) or best_person_name(data) or None


def fill_missing_user_names(db: firestore.Client, names: dict[str, str], needed_ids) -> None:
    """Batched ghl_users_v2 names for assignedTo ids that missed roster.

    `in` queries of 30, cached for 60 seconds. No per-user query and no full user stream.
    """
    missed: list[str] = []
    seen: set[str] = set()
    for raw in needed_ids:
        uid = compact_str(raw)
        if not uid or uid in seen:
            continue
        if uid in names or uid.lower() in OWNER_NAME_OVERRIDES:
            continue
        seen.add(uid)
        missed.append(uid)
    if not missed:
        return
    found = load_ghl_user_names(db, missed, _ghl_doc_name, namespace="opportunities_created")
    for key, name in found.items():
        if key and name:
            names[key] = name


def user_name_lookup(db: firestore.Client, c: MetricContract) -> dict[str, str]:
    """Primary owner labels from roster_people_v1. Bounded ghl_users_v2 get_all for assignedTo misses only."""
    m: dict[str, str] = {}
    for doc in db.collection("roster_people_v1").stream():
        u = doc.to_dict() or {}
        name = compact_str(u.get("display_name")) or best_person_name(u)
        for key in {
            compact_str(u.get("ghl_user_id")),
            compact_str(u.get("ghlUserId")),
            compact_str(doc.id),
        }:
            if key and name:
                m[key] = name
    return m




def opportunity_custom_field(opportunity: dict | None, custom_field_id: str) -> Any:
    if not opportunity:
        return None
    for cf in (opportunity.get("customFields") or []):
        if isinstance(cf, dict) and cf.get("id") == custom_field_id:
            return cf.get("value") or cf.get("fieldValueString")
    return None
def normalize_channel(v: Any) -> str:
    if v is None:
        return "none"
    if isinstance(v, str):
        norm = v.strip()
        if norm.lower() in {"crm ui", "hand", "", "none", "null", "n/a"}:
            return "none"
        return inbound_source_label(norm) or norm
    labeled = inbound_source_label(v)
    return labeled or str(v)


def apply_booking_credits(
    db: firestore.Client,
    c: MetricContract,
    *,
    start_local: datetime,
    end_local: datetime,
    pipe_names: dict[str, str],
    contact_cache: dict[str, dict],
    matching_rows: dict[str, dict[str, Any]],
    counted_contact_days: set[tuple[str, Any]],
    by_pipeline: dict[str, int],
    by_setter: dict[str, int],
    setter_labels: dict[str, str],
    by_lead: dict[str, int],
    by_bucket: dict[str, int],
    by_bucket_setter: dict[str, dict[str, int]],
    bucket_setter_labels: dict[str, dict[str, str]],
    included: set[str],
    excluded: set[str],
    pipeline_scope_norm: str,
    pipeline: str | None,
    sweeper: bool,
    lead_source_norm: str | None,
    setter_filter_norm: str | None,
) -> dict[str, Any]:
    """Add one set per contact per ET booking day when no in-scope opp was created that day.

    Failures stay in debug. They never replace the createdAt count and never scan a collection.
    """
    import booking_rebooks as br

    try:
        events, debug = br.load_booked_appointments(db, start_local, end_local)
    except Exception as exc:
        return {"error": str(exc)[:300], "booking_credits": 0}
    chosen, stats = br.select_daily_bookings(events, counted_contact_days)
    debug["booking_selection"] = stats
    debug["booking_credits"] = 0
    if not chosen:
        return debug

    missing_contacts = [br.contact_id_of(ev) for ev in chosen if br.contact_id_of(ev) not in contact_cache]
    if missing_contacts:
        contact_cache.update(load_contacts_by_ids(db, missing_contacts))
    opps = br.load_opportunities_for_contacts(db, (br.contact_id_of(ev) for ev in chosen))
    needed_pipelines: list[Any] = []
    for opp in opps:
        needed_pipelines.extend(pipeline_id_keys(opp.get("pipelineId")))
    if needed_pipelines:
        pipe_names.update(pipeline_name_lookup(db, needed_pipelines))
    stage_names = br.load_stage_names(db, (opp.get("pipelineId") for opp in opps))

    def pipeline_label(raw_id: Any) -> str:
        return resolve_pipeline_name(pipe_names, raw_id)

    def stage_label(opp: dict) -> str:
        return br.stage_name_of(opp, stage_names)

    by_contact: dict[str, list[dict[str, Any]]] = {}
    for opp in opps:
        cid = compact_str(opp.get("contactId"))
        if cid:
            by_contact.setdefault(cid, []).append(opp)

    skipped_no_regional = 0
    skipped_same_day = 0
    skipped_filter = 0
    skipped_open = 0
    skipped_delayed = 0
    for event in chosen:
        cid = br.contact_id_of(event)
        moment = br.booking_moment(event)
        if not cid or moment is None:
            continue
        local = moment.astimezone(start_local.tzinfo)
        day = local.date()
        reason, regional = br.rebook_decision(by_contact.get(cid, []), pipeline_label, stage_label, moment)
        if reason == "same_day_opportunity":
            skipped_same_day += 1
            continue
        if reason == "created_within_7_days":
            skipped_delayed += 1
            continue
        if reason in {"open_regional_opp", "open_opp_earlier_appointment"}:
            skipped_open += 1
            continue
        if reason != "credit" or regional is None:
            skipped_no_regional += 1
            continue
        if is_non_funnel_pipeline(regional.get("pipelineId")):
            skipped_filter += 1
            continue
        pname = pipeline_label(regional.get("pipelineId"))
        pname_norm = pname.strip().lower()
        if pname_norm in excluded:
            skipped_filter += 1
            continue
        if pipeline_scope_norm != "all" and included and pname_norm not in included:
            skipped_filter += 1
            continue
        if not pipeline_in_scope(pname, pipeline=pipeline, sweeper=sweeper):
            skipped_filter += 1
            continue

        contact = contact_cache.get(cid)
        setter_opp = opportunity_custom_field(regional, c.setter_last_name_opportunity_cf_id)
        setter_contact = contact_custom_field(contact, c.setter_last_name_contact_cf_id)
        setter = setter_opp if setter_opp not in (None, "") else setter_contact
        lead = contact_custom_field(contact, c.lead_gen_source_contact_cf_id)
        lead_norm = normalize_channel(lead)
        sweeper_last = sweeper_rehash_last_name(contact, regional, c.sweeper_rehash_last_name_cf_id)
        credited = attributed_last_name(setter, lead_norm, sweeper_last, day)
        setter_norm = normalize_person_display(credited, empty="none")
        if setter_filter_norm and setter_norm.lower() != setter_filter_norm:
            skipped_filter += 1
            continue
        if not lead_source_matches(lead_source_norm, lead_norm, sweeper_last, day):
            skipped_filter += 1
            continue

        bucket = leadgen_bucket(lead_norm, sweeper_last, pname)
        bucket_name = sweeper_last if sweeper_last else setter_norm
        opp_id = compact_str(regional.get("id"))
        if not opp_id:
            skipped_no_regional += 1
            continue
        assignee = br.assignee_id(event)
        owner_id = assignee or str(regional.get("assignedTo") or "")
        row: dict[str, Any] = {
            "opportunityId": opp_id,
            "bookingRebook": True,
            "bookingDate": day.isoformat(),
            "appointmentId": br.appointment_id(event) or None,
            "pipeline": pname,
            "ownerId": owner_id,
            "contactId": cid,
            "contactLastName": (contact.get("lastName") if isinstance(contact, dict) else None),
            "createdAt": br.booking_iso(moment),
            "setterLastName": setter_norm,
            "leadGenSource": lead_norm,
            "sweeperRehashLastName": sweeper_last or None,
            "pipelineId": compact_str(regional.get("pipelineId")) or None,
            "pipelineStageId": compact_str(regional.get("pipelineStageId") or regional.get("pipelineStageUId")) or None,
            "pipelineStageName": compact_str(regional.get("pipelineStageName") or regional.get("stageName")) or None,
            "leadGenBucket": bucket,
        }
        if not assignee:
            for key in ("assignedToName", "assignedToUserName", "assignedUserName", "ownerName", "assignedToUser"):
                if regional.get(key) is not None:
                    row[key] = regional.get(key)
        matching_rows[f"{opp_id}~booked~{day.isoformat()}"] = row
        by_pipeline[pname] = by_pipeline.get(pname, 0) + 1
        add_casefold_count(by_setter, setter_labels, setter_norm, empty="none")
        lead_tally = self_gen_count_label(lead_norm, sweeper_last)
        by_lead[lead_tally] = by_lead.get(lead_tally, 0) + 1
        by_bucket[bucket] = by_bucket.get(bucket, 0) + 1
        add_casefold_count(
            by_bucket_setter[bucket],
            bucket_setter_labels[bucket],
            normalize_person_display(bucket_name, empty="none"),
            empty="none",
        )
        debug["booking_credits"] += 1

    debug["skipped_no_regional"] = skipped_no_regional
    debug["skipped_same_day_opp"] = skipped_same_day
    debug["skipped_open_opp"] = skipped_open
    debug["skipped_created_within_7_days"] = skipped_delayed
    debug["skipped_filter"] = skipped_filter
    return debug


def compute(db: firestore.Client, c: MetricContract, *, year: int, month: int, start: str | None = None, end: str | None = None, lead_source: str | None = None, pipeline_scope: str | None = None, setter_last_name: str | None = None, pipeline: str | None = None, sweeper: bool = False, include_rebooks: bool = False) -> dict[str, Any]:
    if start and end:
        start_local, end_local, start_iso, end_iso = date_range_window(start, end, c.timezone)
    else:
        start_local, end_local, start_iso, end_iso = month_window(year, month, c.timezone)

    lead_source_norm = normalize_channel(lead_source) if lead_source else None
    if lead_source_norm and lead_source_norm.lower() == 'virtual':
        lead_source_norm = 'Phones'

    setter_filter_norm = (str(setter_last_name).strip().lower() if setter_last_name else None)

    user_names = user_name_lookup(db, c)

    def resolve_owner_name(opp: dict, owner_id: str | None) -> str:
        uid = str(owner_id or "").strip()
        if not uid:
            return "unassigned"
        override = OWNER_NAME_OVERRIDES.get(uid.lower())
        if override:
            return override
        hit = user_names.get(uid)
        if hit and str(hit).strip():
            return normalize_person_display(hit, empty="unassigned")
        for k in ("assignedToName", "assignedToUserName", "assignedUserName", "ownerName"):
            v = opp.get(k)
            if v and str(v).strip():
                text = compact_str(v)
                if not looks_like_identifier(text):
                    return normalize_person_display(text, empty="unassigned")
        au = opp.get("assignedToUser")
        if isinstance(au, dict):
            text = best_person_name(au)
            if text:
                return normalize_person_display(text, empty="unassigned")
        return f"Unknown User ({uid[-6:]})"

    pipeline_scope_norm = str(pipeline_scope or "core").strip().lower()

    included = {x.strip().lower() for x in c.included_pipeline_names}
    excluded = {x.strip().lower() for x in c.excluded_pipeline_names}

    # createdAt is stored as ISO strings (e.g. 2026-08-01T12:14:35.991Z).
    # Range-query the NY window as date strings (widened one calendar day past end)
    # so format variants still match. Exact America/New_York compare stays below.
    # Do not fall back to a full collection stream if this query fails.
    start_bound = start_local.date().isoformat()
    end_bound = (end_local + timedelta(days=1)).date().isoformat()
    opp_snaps = list(
        db.collection(c.opp_collection)
        .where(c.created_at_field, ">=", start_bound)
        .where(c.created_at_field, "<", end_bound)
        .stream()
    )
    scanned = len(opp_snaps)

    needed_contact_ids: list[str] = []
    needed_pipeline_ids: list[str] = []
    for doc in opp_snaps:
        opp = doc.to_dict() or {}
        cid = compact_str(opp.get("contactId"))
        if cid:
            needed_contact_ids.append(cid)
        pid_raw = opp.get("pipelineId")
        if pipeline_id_keys(pid_raw):
            needed_pipeline_ids.extend(pipeline_id_keys(pid_raw))

    pipe_names = pipeline_name_lookup(db, needed_pipeline_ids)
    contact_cache = load_contacts_by_ids(db, needed_contact_ids)

    def get_contact(cid: str) -> dict | None:
        return contact_cache.get(str(cid).strip())

    in_time = 0
    in_pipeline = 0

    matching_rows: dict[str, dict[str, Any]] = {}
    # Contact + ET day already represented by an in-scope opportunity createdAt.
    # Setter and lead-source filters do not free that day for a second credit.
    counted_contact_days: set[tuple[str, Any]] = set()

    by_pipeline: dict[str, int] = {}
    by_owner: dict[str, int] = {}
    owner_labels: dict[str, str] = {}
    by_setter: dict[str, int] = {}
    setter_labels: dict[str, str] = {}
    by_lead: dict[str, int] = {}
    by_bucket: dict[str, int] = {b: 0 for b in BUCKETS}
    by_bucket_setter: dict[str, dict[str, int]] = {b: {} for b in BUCKETS}
    bucket_setter_labels: dict[str, dict[str, str]] = {b: {} for b in BUCKETS}
    sweeper_rehash_appointments = 0

    for doc in opp_snaps:
        opp = doc.to_dict() or {}
        if is_non_funnel_pipeline(opp.get("pipelineId")):
            continue
        opp_id = str(opp.get("id") or doc.id)

        created = parse_iso_dt(opp.get(c.created_at_field))
        if not created:
            continue
        created_local = created.astimezone(start_local.tzinfo)
        if not (start_local <= created_local < end_local):
            continue
        in_time += 1

        # pipeline include/exclude by resolved pipeline name.
        # Resolve with the same aliases get_all stored (compact_str vs raw str).
        pname = resolve_pipeline_name(pipe_names, opp.get("pipelineId"))
        pname_norm = pname.strip().lower() if isinstance(pname, str) else str(pname).strip().lower()

        if pname_norm in excluded:
            continue

        # pipeline scope
        # - core: restrict to included pipeline names (default)
        # - all: do not restrict by pipeline name
        if pipeline_scope_norm != "all":
            if included and pname_norm not in included:
                continue
        if not pipeline_in_scope(pname, pipeline=pipeline, sweeper=sweeper):
            continue

        in_pipeline += 1

        # owner resolved after bounded ghl_users_v2 fill for roster misses
        owner_id = str(opp.get("assignedTo") or "")
        oname = None

        # join to contact
        cid = str(opp.get("contactId") or "")
        if cid:
            counted_contact_days.add((compact_str(cid), created_local.date()))
        contact = get_contact(cid) if cid else None
        setter_opp = opportunity_custom_field(opp, c.setter_last_name_opportunity_cf_id)
        setter_contact = contact_custom_field(contact, c.setter_last_name_contact_cf_id)
        setter = setter_opp if setter_opp not in (None, "") else setter_contact
        lead = contact_custom_field(contact, c.lead_gen_source_contact_cf_id)
        lead_norm = normalize_channel(lead)
        sweeper_last = sweeper_rehash_last_name(contact, opp, c.sweeper_rehash_last_name_cf_id)
        # createdAt in America/New_York is this metric's appointment date.
        # Same cutoff as payroll sits: on or after Thursday 2026-09-24.
        appointment_date = created_local.date()
        credited = attributed_last_name(setter, lead_norm, sweeper_last, appointment_date)
        setter_norm = normalize_person_display(credited, empty="none")
        if setter_filter_norm and setter_norm.lower() != setter_filter_norm:
            continue

        if not lead_source_matches(lead_source_norm, lead_norm, sweeper_last, appointment_date):
            continue

        bucket = leadgen_bucket(lead_norm, sweeper_last, pname)
        # Bucket table: credited name, or the sweeper when the field is filled.
        bucket_name = sweeper_last if sweeper_last else setter_norm

        # record once, keyed so result always matches list
        matching_rows[opp_id] = {
            "opportunityId": opp_id,
            "pipeline": pname,
            "ownerId": owner_id,
            "assignedToName": opp.get("assignedToName"),
            "assignedToUserName": opp.get("assignedToUserName"),
            "assignedUserName": opp.get("assignedUserName"),
            "ownerName": opp.get("ownerName"),
            "assignedToUser": opp.get("assignedToUser"),
            "contactId": cid,
            "contactLastName": (contact.get("lastName") if isinstance(contact, dict) else None),
            "createdAt": opp.get(c.created_at_field),
            "setterLastName": setter_norm,
            "leadGenSource": lead_norm,
            # Raw Sweeper/Rehash Last Name (contact first, then opportunity). Bloom credits sweeper appointments by it.
            "sweeperRehashLastName": sweeper_last or None,
            # GHL pipeline stage at creation. Does not change the created count.
            "pipelineId": compact_str(opp.get("pipelineId")) or None,
            "pipelineStageId": compact_str(opp.get("pipelineStageId") or opp.get("pipelineStageUId")) or None,
            "pipelineStageName": compact_str(opp.get("pipelineStageName") or opp.get("stageName")) or None,
            "leadGenBucket": bucket,
        }

        by_pipeline[pname] = by_pipeline.get(pname, 0) + 1
        setter_norm = add_casefold_count(by_setter, setter_labels, setter_norm, empty="none")
        lead_tally = self_gen_count_label(lead_norm, sweeper_last)
        by_lead[lead_tally] = by_lead.get(lead_tally, 0) + 1
        by_bucket[bucket] += 1
        add_casefold_count(
            by_bucket_setter[bucket],
            bucket_setter_labels[bucket],
            normalize_person_display(bucket_name, empty="none"),
            empty="none",
        )

    booking_debug = apply_booking_credits(
        db,
        c,
        start_local=start_local,
        end_local=end_local,
        pipe_names=pipe_names,
        contact_cache=contact_cache,
        matching_rows=matching_rows,
        counted_contact_days=counted_contact_days,
        by_pipeline=by_pipeline,
        by_setter=by_setter,
        setter_labels=setter_labels,
        by_lead=by_lead,
        by_bucket=by_bucket,
        by_bucket_setter=by_bucket_setter,
        bucket_setter_labels=bucket_setter_labels,
        included=included,
        excluded=excluded,
        pipeline_scope_norm=pipeline_scope_norm,
        pipeline=pipeline,
        sweeper=sweeper,
        lead_source_norm=lead_source_norm,
        setter_filter_norm=setter_filter_norm,
    )

    sweeper_rehash_appointments = sum(
        1 for row in matching_rows.values() if row.get("sweeperRehashLastName")
    )

    fill_missing_user_names(db, user_names, (r.get("ownerId") for r in matching_rows.values()))
    by_owner = {}
    owner_labels = {}
    for r in matching_rows.values():
        oname = resolve_owner_name(r, r.get("ownerId")) or "unassigned"
        # created_by_owner only. Setter last name and sample row owner text stay.
        if not is_excluded_closer(user_id=assigned_user_id(r.get("ownerId")), name=oname):
            oname = add_casefold_count(by_owner, owner_labels, oname, empty="unassigned")
        r["owner"] = oname
        for k in ("ownerId", "assignedToName", "assignedToUserName", "assignedUserName", "ownerName", "assignedToUser"):
            r.pop(k, None)

    payload = {
        "metric": c.metric_name,
        "unit": c.unit,
        "year": year,
        "month": month,
        "timezone": c.timezone,
        "window_start_local": start_iso,
        "window_end_local": end_iso,
        "result": len(matching_rows),
        "count_method": (
            "COUNT in-scope ghl_opportunities_v2 createdAt in window (America/New_York), "
            "pipelines {Buffalo,Syracuse,Rochester,Virtual} excluding {Inbound/Lead Locker}, "
            "plus one booking-date credit per contact per ET day when a countable appointment "
            "dateAdded is in the window and that contact has no in-scope opportunity created the same day. "
            "The credit is the contact's most recent regional opportunity. "
            "Cancelled, deleted, and invalid appointments are ignored. One credit per contact per day."
        ),
        "debug": {
            "opps_scanned": scanned,
            "opps_in_time_window": in_time,
            "opps_in_time_and_pipeline_scope": in_pipeline,
            "rows_listed": len(matching_rows),
            "booking_rebooks": booking_debug,
            "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
        },
        "contract": {
            "base_collection": c.opp_collection,
            "time_field": f"{c.opp_collection}.{c.created_at_field}",
            "time_handling": (
                "Parse ISO -> convert to America/New_York -> compare to the window. "
                "A booking credit uses the appointment dateAdded (Booking Hub booking time) "
                "in America/New_York, not the appointment start."
            ),
            "booking_rebooks": (
                "A Booking Hub sales-calendar appointment (calendar group Blxh1ULhWznbBH5kZQBK; "
                "not Empower+ fglYHXEMSyXFHyi3BFN4, interview, onboarding, or personal) counts on "
                "dateAdded in America/New_York only when every Buffalo/Syracuse/Rochester/Virtual "
                "opportunity for the contact is terminal (Sold or Sale Cancelled; open DQ'd is not) "
                "and none was created that day or within the next 7 days. The credit is the most "
                "recent of those closed opportunities. Owner is the appointment assignee, or that "
                "opportunity's owner. Setter and lead source follow the created-opportunity rules, "
                "including the Sweeper/Rehash cutoff. One credit per contact per day. Cancelled, "
                "deleted, and invalid appointments do not count. Reads ghl_appointment_events_v2 "
                "by dateAdded range only (cached). An empty range probes one document so an empty "
                "collection is distinct from a dateAdded field mismatch. No full scan and no GoHighLevel write."
            ),
            "pipeline_field": f"{c.opp_collection}.pipelineId -> {c.pipeline_collection}.name",
            "included_pipeline_names": list(c.included_pipeline_names),
            "excluded_pipeline_names": list(c.excluded_pipeline_names),
            "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
            "owner_field": f"{c.opp_collection}.assignedTo -> roster_people_v1.ghl_user_id -> display_name (misses: ghl_users_v2 get_all, then assignedToName)",
            "setter_field": f"opportunity.customFields[{c.setter_last_name_opportunity_cf_id}] then fallback {c.contact_collection}.customFields[{c.setter_last_name_contact_cf_id}]",
            "sweeper_rehash_last_name_field": (
                f"{c.contact_collection}.customFields[{c.sweeper_rehash_last_name_cf_id}] "
                f"then opportunity.customFields[{c.sweeper_rehash_last_name_cf_id}]"
            ),
            "setter_attribution": (
                "created_by_setter_last_name uses Sweeper/Rehash Last Name when that field "
                "is non-empty and createdAt in America/New_York is on or after 2026-09-24. "
                "Earlier dates stay with the setter. Empty field keeps the setter, including "
                "true self-gen. A Self Gen lead_source filter excludes a filled "
                "Sweeper/Rehash Last Name, even when Lead Gen Source is Self Gen. "
                "On or after the cutoff, that filter still includes a Rehash lead "
                "source whose Sweeper/Rehash Last Name is blank."
            ),
            "lead_gen_source_field": f"{c.contact_collection}.customFields[{c.lead_gen_source_contact_cf_id}] (normalized to none)",
            "filters": {"lead_source": lead_source_norm, "pipeline_scope": pipeline_scope_norm, "setter_last_name": setter_filter_norm},
        },
        "breakdowns": {
            "created_by_pipeline": {k: v for k, v in sorted(by_pipeline.items(), key=lambda kv: (-kv[1], kv[0])) if v > 0},
            "created_by_owner": finalize_casefold_counts(by_owner, owner_labels),
            "created_by_setter_last_name": finalize_casefold_counts(by_setter, setter_labels),
            "created_by_lead_gen_source": {k: v for k, v in sorted(by_lead.items(), key=lambda kv: (-kv[1], kv[0])) if v > 0},
            # Daily dashboard Lead Generation buckets. Exactly one per opp; sums to result.
            "created_by_leadgen_bucket": dict(by_bucket),
            "created_by_leadgen_bucket_setter": {
                b: finalize_casefold_counts(by_bucket_setter[b], bucket_setter_labels[b]) for b in BUCKETS
            },
            # Filled Sweeper/Rehash Last Name. Inbound/Lead Locker is excluded even with pipeline_scope=all. Distinct opportunity id.
            "sweeper_rehash_appointments": sweeper_rehash_appointments,
        },
        "sample_rows": sorted(list(matching_rows.values()), key=lambda r: (r.get("createdAt") or "")),
        "generated_at": datetime.utcnow().isoformat() + "Z",
    }
    if include_rebooks:
        add_self_gen_rebooks(
            payload,
            db,
            c,
            start_local=start_local,
            end_local=end_local,
            matching_rows=matching_rows,
            user_names=user_names,
            resolve_owner_name=resolve_owner_name,
            pipe_names=pipe_names,
            included=included,
            excluded=excluded,
            pipeline_scope_norm=pipeline_scope_norm,
            pipeline=pipeline,
            sweeper=sweeper,
            lead_source_norm=lead_source_norm,
            setter_filter_norm=setter_filter_norm,
        )
    return payload


def add_self_gen_rebooks(
    payload: dict[str, Any],
    db: firestore.Client,
    c: MetricContract,
    *,
    start_local: datetime,
    end_local: datetime,
    matching_rows: dict[str, dict[str, Any]],
    user_names: dict[str, str],
    resolve_owner_name,
    pipe_names: dict[str, str],
    included: set[str],
    excluded: set[str],
    pipeline_scope_norm: str,
    pipeline: str | None,
    sweeper: bool,
    lead_source_norm: str | None,
    setter_filter_norm: str | None,
) -> None:
    """Opt-in Self Gen rebook credits, as separate fields.

    ``result``, ``sample_rows`` and the existing breakdowns never change, so
    company Opportunities Created totals stay createdAt-only.
    """
    import selfgen_rebooks as sr
    from channel_goals import self_gen_reason

    rows: list[dict[str, Any]] = []
    debug: dict[str, Any] = {}
    wants_self_gen = lead_source_norm is None or sr.fold(lead_source_norm) in sr.SELF_GEN_LEAD_SOURCES
    if wants_self_gen:
        credited = {
            str(r.get("contactId") or "")
            for r in matching_rows.values()
            if self_gen_reason(r.get("leadGenSource"), r.get("setterLastName"), r.get("owner"), r.get("sweeperRehashLastName"))
        }
        credited.discard("")

        def pipeline_label(raw_id: Any) -> str:
            hit = resolve_pipeline_name(pipe_names, raw_id, fallback="")
            if hit and hit != compact_str(raw_id):
                return hit
            extra = pipeline_name_lookup(db, pipeline_id_keys(raw_id))
            pipe_names.update(extra)
            return resolve_pipeline_name(pipe_names, raw_id)

        def pipeline_ok(pname: str) -> bool:
            low = str(pname or "").strip().lower()
            if low in excluded:
                return False
            if pipeline_scope_norm != "all" and included and low not in included:
                return False
            return pipeline_in_scope(pname, pipeline=pipeline, sweeper=sweeper)

        def owner_name(uid: str, fallback: str) -> str:
            fill_missing_user_names(db, user_names, [uid])
            name = resolve_owner_name({"assignedToName": fallback}, uid)
            return fallback if (not name or name.startswith("Unknown User")) and fallback else name

        try:
            res = sr.load_rebook_credits(
                db,
                start_local,
                end_local,
                load_contacts=load_contacts_by_ids,
                owner_name=owner_name,
                pipeline_name=pipeline_label,
                pipeline_ok=pipeline_ok,
                sweeper_last_name=lambda contact, opp: sweeper_rehash_last_name(contact, opp, c.sweeper_rehash_last_name_cf_id),
                bucket_of=lambda pname: leadgen_bucket("Self Gen", None, pname),
                already_credited_contact_ids=credited,
                roster_names=list(user_names.values()),
            )
            rows = [
                r for r in res.rows
                if not setter_filter_norm or str(r.get("setterLastName") or "").strip().lower() == setter_filter_norm
            ]
            debug = {
                "logs_scanned": res.logs_scanned,
                "excluded": res.excluded,
                "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
            }
        except Exception as exc:  # never break the dashboards on the opt-in path
            payload["self_gen_rebooks_error"] = str(exc)[:300]
            rows = []

    by_setter: dict[str, int] = {}
    setter_labels: dict[str, str] = {}
    by_owner: dict[str, int] = {}
    owner_labels: dict[str, str] = {}
    for r in rows:
        add_casefold_count(by_setter, setter_labels, r.get("setterLastName"), empty="none")
        if not is_excluded_closer(user_id=assigned_user_id(r.get("ownerId")), name=r.get("owner")):
            add_casefold_count(by_owner, owner_labels, r.get("owner"), empty="unassigned")
        r.pop("ownerId", None)
    payload["self_gen_rebooks"] = rows
    payload["self_gen_rebooks_count"] = len(rows)
    payload["breakdowns"]["self_gen_rebooks_by_setter_last_name"] = finalize_casefold_counts(by_setter, setter_labels)
    payload["breakdowns"]["self_gen_rebooks_by_owner"] = finalize_casefold_counts(by_owner, owner_labels)
    payload["debug"]["self_gen_rebooks"] = debug
    payload["contract"]["self_gen_rebooks"] = (
        "Opt-in (include_rebooks=1), separate from result and sample_rows. One Self Gen opp per "
        "consultant Booking Hub rebook in ghl_selfgen_rebooks_v1, dated its rebook date "
        "(America/New_York): Lead Gen Source Self Gen, blank Sweeper/Rehash Last Name, Rebook "
        "Setter Last Name equals the consultant's last name, prior stage DQ'ed / No Sit / No Show / "
        "Cancelled / Needs Rebook (never Sold or Sale Cancelled), 14+ days since the last "
        "appointment, at most one per contact per calendar month and none when the contact already "
        "has a Self Gen opp created in the window. Also one per owner revival outside the Booking "
        "Hub (ghl_opportunity_stage_history_v1 move into New Appointment, owner unchanged, blank "
        "Sweeper/Rehash Last Name, prior stage dead or Inbound/Lead Locker / Rehash, never Sweeper "
        "pipeline, no hub log that month, opp not created that month, 14+ days), credited to the owner "
        "whatever the contact's original Lead Gen Source or setter (rebookSource owner_revival)."
    )


def render_html(payload: dict[str, Any]) -> str:
    rows = payload.get("sample_rows", [])

    tr = []
    for r in rows:
        tr.append(
            "<tr>"
            f"<td><code>{r.get('opportunityId','')}</code></td>"
            f"<td>{(r.get('contactLastName') or '')}</td>"
            f"<td>{(r.get('pipeline') or '')}</td>"
            f"<td>{(r.get('owner') or '')}</td>"
            f"<td><code>{(r.get('createdAt') or '')}</code></td>"
            f"<td>{(r.get('setterLastName') or '')}</td>"
            f"<td>{(r.get('leadGenSource') or '')}</td>"
            "</tr>"
        )

    rows_html = "\n".join(tr) if tr else "<tr><td colspan='7' style='padding:8px'>No rows</td></tr>"

    return f"""<!doctype html>
<html><head><meta charset="utf-8"/><meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>QA — Opportunities Created</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;margin:0;background:#0b0f14;color:#e8eef6;}}
.wrap{{padding:18px;max-width:1180px;margin:0 auto;}}
.card{{background:#121a24;border:1px solid #1f2a38;border-radius:12px;padding:16px;margin-top:12px;}}
.label{{color:#9db0c7;font-size:12px;text-transform:uppercase;letter-spacing:.04em;}}
.kpi{{font-size:44px;font-weight:900;}}
code{{background:#0e1520;padding:2px 6px;border-radius:6px;}}
th,td{{border-bottom:1px solid #1f2a38;padding:8px;font-size:12px;}}
th{{color:#9db0c7;text-align:left;}}
</style></head>
<body><div class="wrap">
<div class="card" style="background:linear-gradient(135deg,#00C853 0%,#1b5e20 100%);border:none;">
  <div style="font-weight:900;font-size:18px">QA — Opportunities Created</div>
  <div style="opacity:.9">Window: {payload['window_start_local']} → {payload['window_end_local']} ({payload['timezone']})</div>
</div>
<div class="card"><div class="label">Result</div><div class="kpi">{payload['result']}</div>
<div style="color:#9db0c7">{payload['count_method']}</div>
<div style="margin-top:8px">JSON: <a style="color:#6ee7b7" href="?format=json">?format=json</a></div>
</div>
<div class="card"><div class="label">Contract</div>
<pre style="white-space:pre-wrap;color:#9db0c7">{json.dumps(payload['contract'], indent=2)}</pre>
</div>
<div class="card"><div class="label">Matching opportunities (all)</div>
<table style="width:100%; border-collapse: collapse; margin-top: 10px;">
<thead><tr>
<th>opportunityId</th><th>contact last</th><th>pipeline</th><th>owner</th><th>createdAt</th><th>setter</th><th>lead source</th>
</tr></thead>
<tbody>
{rows_html}
</tbody></table>
</div>
</div></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            want_json = qs.get("format", [""])[0].lower() == "json"

            now = datetime.utcnow()
            year = int(qs.get("year", [str(now.year)])[0])
            month = int(qs.get("month", [str(now.month)])[0])
            start = (qs.get("start", [""])[0] or "").strip() or None
            end = (qs.get("end", [""])[0] or "").strip() or None
            lead_source = (qs.get("lead_source", [""])[0] or "").strip() or None
            pipeline_scope = (qs.get("pipeline_scope", [""])[0] or "").strip() or None
            setter_last_name = (qs.get("setter_last_name", [""])[0] or "").strip() or None
            pipeline = (qs.get("pipeline", [""])[0] or "").strip() or None
            sweeper = truthy_flag(qs.get("sweeper", [""])[0])
            include_rebooks = truthy_flag(qs.get("include_rebooks", [""])[0])

            c = MetricContract()
            db = get_db()
            payload = compute(db, c, year=year, month=month, start=start, end=end, lead_source=lead_source, pipeline_scope=pipeline_scope, setter_last_name=setter_last_name, pipeline=pipeline, sweeper=sweeper, include_rebooks=include_rebooks)

            if want_json:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "public, s-maxage=600, stale-while-revalidate=3600")
                self.end_headers()
                self.wfile.write(body)
                return

            body = render_html(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "public, s-maxage=600, stale-while-revalidate=3600")
            self.end_headers()
            self.wfile.write(body)

        except Exception as e:
            body = ("ERROR: " + str(e)).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
