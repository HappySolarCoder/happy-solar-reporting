# -*- coding: utf-8 -*-

"""Vercel Python function: /api/metrics/sales

QA endpoint for Sales metric.

Sales definition (canonical):
- Count of unique contacts/customers with an opportunity in Sold OR Sale Cancelled stage IDs (8 IDs)
- Time filter is based on Contact Sold Date: ghl_contacts.dateSold (epoch millis)
- Scope: Buffalo, Rochester, Virtual, Syracuse (enforced implicitly by stage IDs)

Query notes:
- To avoid requiring composite indexes during QA, we query by dateSold range server-side,
  then apply stage filter client-side.

Params:
- year (int)  e.g. 2026
- month (int) 1-12
- tz (optional) default America/New_York
- format=json (optional) returns JSON, else HTML
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
import re
from urllib.parse import parse_qs, urlparse

_METRICS_DIR = Path(__file__).resolve().parent
if str(_METRICS_DIR) not in sys.path:
    sys.path.insert(0, str(_METRICS_DIR))

from google.oauth2 import service_account
from google.cloud import firestore

from closer_exclusions import assigned_user_id, is_excluded_closer
from ghl_user_names import load_ghl_user_names
from lead_gen_source import inbound_source_label
from pipeline_scope import NON_FUNNEL_PIPELINE_IDS, is_non_funnel_pipeline, pipeline_in_scope, truthy_flag
from sweeper_rehash_attribution import (
    excluded_from_owner_performance,
    owner_performance_credits_sweeper_sale,
    excluded_from_self_gen,
    self_gen_count_label,
    sweeper_rehash_last_name,
)

OWNER_NAME_OVERRIDES = {
    "0fhsjcmlntce0cpjyfhj": "William Breen",
}


def compact_str(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def normalize_sales_lead_source(value: Any) -> str:
    """Blank sources stay none. Inbound and Facebook Quick Form share one bucket."""
    if value is None:
        return "none"
    norm = str(value).strip()
    if norm.lower() in {"crm ui", "hand", "", "none", "null", "n/a"}:
        return "none"
    return inbound_source_label(norm) or norm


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
    ]
    for candidate in candidates:
        text = compact_str(candidate)
        if text and not looks_like_identifier(text):
            return text
    return fallback


def _ghl_doc_name(data: dict) -> str | None:
    if not isinstance(data, dict):
        return None
    return compact_str(data.get("name")) or best_person_name(data) or None


def fill_missing_ghl_user_names(db, names: dict[str, str | None], needed_ids) -> None:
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
    found = load_ghl_user_names(db, missed, _ghl_doc_name, namespace="sales")
    for key, name in found.items():
        if key and name:
            names[key] = name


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
class SalesMetricContract:
    metric_name: str = "Sales"
    unit: str = "count"

    # DB mapping
    collection: str = "ghl_opportunities_v2"
    # Canonical sold date lives in a Contact custom field (ISO string) in v2 payload
    sold_date_custom_field_id: str = "P9oBjgbZjJdeE0OkBj9T"  # Sold Date (ISO)

    # TODO: fill these in once we identify the exact custom field IDs in GHL
    setter_last_name_custom_field_id: str = "Eq4NLTSkJ56KTxbxypuE"  # Setter Last Name (primary)
    setter_last_name_fallback_custom_field_id: str = "Xhy6k4xfHRJ6s5IbfA5x"  # Setter Last Name (fallback)
    lead_gen_source_custom_field_id: str = "hd5QqHEOVSsPom5bJ32P"  # Lead Gen Source
    sold_date_field: str = "dateSold"  # legacy field name (not used in v2)
    stage_field: str = "pipelineStageId"
    opportunity_id_field: str = "id"  # opportunity id in ghl_opportunities

    # Stage IDs (Sold + Sale Cancelled)
    stage_ids: tuple[str, ...] = (
        # Buffalo
        "7981f111-73f2-4593-9662-6b95d99bf51a",  # Sold
        "adf3106e-d371-47ff-ab9e-6f7f33ecf415",  # Sale Cancelled
        # Syracuse
        "0aea9f94-1205-4623-ad3d-6e1b08ae8791",  # Sold
        "34a1882f-7959-4d22-878d-91fe35a42907",  # Sale Cancelled
        # Rochester
        "fa84c1cf-2ed6-461e-b6dc-b1730fae2750",  # Sold
        "9bd71abf-7285-47bb-8800-a255e7b90630",  # Sale Cancelled
        # Virtual
        "45acf2ef-ac72-4aa3-a327-7ed37c54b4ad",  # Sold
        "b9af1705-6e54-4a7b-a5b9-27fea93aeea6",  # Sale Cancelled
    )


INVALID_PRIMARY_SETTERS = frozenset({"rochester", "buffalo", "virtual", "syracuse", "doors", "phones", "3pl", "none"})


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


def month_window_ms(year: int, month: int, tz_name: str) -> tuple[int, int, str, str]:
    # We compute boundaries in the requested timezone, then convert to epoch millis.
    # Using zoneinfo keeps DST correct.
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    start_local = datetime(year, month, 1, 0, 0, 0, tzinfo=tz)
    if month == 12:
        next_local = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=tz)
    else:
        next_local = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=tz)

    start_ms = int(start_local.timestamp() * 1000)
    end_ms = int(next_local.timestamp() * 1000)
    return start_ms, end_ms, start_local.isoformat(), next_local.isoformat()


def parse_date_ymd(s: str | None) -> tuple[int,int,int] | None:
    if not s or not isinstance(s, str):
        return None
    t = s.strip()
    try:
        y, m, d = [int(x) for x in t.split('-')]
        return y, m, d
    except Exception:
        return None


def date_range_window_ms(start_ymd: str, end_ymd: str, tz_name: str) -> tuple[int, int, str, str]:
    """Date-only window, end inclusive; returns epoch ms boundaries [start, end_exclusive)."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    sp = parse_date_ymd(start_ymd)
    ep = parse_date_ymd(end_ymd)
    if not (sp and ep):
        raise ValueError('Invalid start/end date; expected YYYY-MM-DD')
    sy, sm, sd = sp
    ey, em, ed = ep
    start_local = datetime(sy, sm, sd, 0, 0, 0, tzinfo=tz)
    end_local = datetime(ey, em, ed, 0, 0, 0, tzinfo=tz)
    end_exclusive = end_local + timedelta(days=1)
    start_ms = int(start_local.timestamp() * 1000)
    end_ms = int(end_exclusive.timestamp() * 1000)
    return start_ms, end_ms, start_local.isoformat(), end_exclusive.isoformat()



def compute_sales(db: firestore.Client, contract: SalesMetricContract, *, year: int, month: int, tz: str, start: str | None = None, end: str | None = None, lead_source: str | None = None, pipeline: str | None = None, sweeper: bool = False, on_sale: Any = None, exclude_sweeper_rehash: bool = False) -> dict[str, Any]:
    if start and end:
        start_ms, end_ms, start_iso, end_iso = date_range_window_ms(start, end, tz)
    else:
        start_ms, end_ms, start_iso, end_iso = month_window_ms(year, month, tz)

    # Parse local window boundaries for date-only comparisons
    start_local = datetime.fromisoformat(start_iso)
    end_local = datetime.fromisoformat(end_iso)

    # Base query: opportunities in Sold/Sale Cancelled stages, deduplicated to contact grain.
    # Bounded: query the 8 stage IDs (Firestore `in` max 10). Do not stream all opps/contacts.
    stage_set = set(contract.stage_ids)
    stage_ids = list(contract.stage_ids)

    contrib_rows: list[dict[str, Any]] = []
    unique_opp_ids: set[str] = set()
    unique_contact_ids: set[str] = set()
    pipeline_counts: dict[str, int] = {}
    sweeper_rehash_sales = 0
    owner_counts: dict[str, int] = {}
    owner_labels: dict[str, str] = {}
    setter_counts: dict[str, int] = {}
    setter_labels: dict[str, str] = {}
    lead_source_counts: dict[str, int] = {}

    matched_date = 0

    opp_snaps = list(
        db.collection(contract.collection)
        .where(contract.stage_field, "in", stage_ids)
        .stream()
    )
    scanned = len(opp_snaps)
    matched_stage = 0

    needed_contact_ids: list[str] = []
    for snap in opp_snaps:
        opp = snap.to_dict() or {}
        if opp.get(contract.stage_field) not in stage_set:
            continue
        cid = compact_str(opp.get("contactId"))
        if cid:
            needed_contact_ids.append(cid)
    needed_contact_ids = list(dict.fromkeys(needed_contact_ids))

    contacts_map: dict[str, dict] = {}
    refs = [db.collection("ghl_contacts_v2").document(cid) for cid in needed_contact_ids]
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
    for cid in needed_contact_ids:
        if cid in contacts_map:
            continue
        misses = list(
            db.collection("ghl_contacts_v2").where("id", "==", cid).limit(1).stream()
        )
        if misses:
            d = misses[0].to_dict() or {}
            contacts_map[cid] = d

    needed_pipeline_ids: list[str] = []
    needed_owner_ids: list[str] = []
    for snap in opp_snaps:
        opp = snap.to_dict() or {}
        pid = compact_str(opp.get("pipelineId"))
        if pid:
            needed_pipeline_ids.append(pid)
        uid = compact_str(opp.get("assignedTo"))
        if uid:
            needed_owner_ids.append(uid)
    needed_pipeline_ids = list(dict.fromkeys(needed_pipeline_ids))
    needed_owner_ids = list(dict.fromkeys(needed_owner_ids))

    # Bounded: only the pipeline docs on this sold-opp set. No collection stream.
    pipeline_name_cache: dict[str, str | None] = {}
    pipe_refs = [db.collection("ghl_pipelines_v2").document(pid) for pid in needed_pipeline_ids]
    for i in range(0, len(pipe_refs), 300):
        for snap in db.get_all(pipe_refs[i : i + 300]):
            if not snap.exists:
                continue
            d = snap.to_dict() or {}
            pid = compact_str(d.get("id") or snap.id)
            if pid:
                pipeline_name_cache[pid] = d.get("name")
    for pid in needed_pipeline_ids:
        if pid in pipeline_name_cache:
            continue
        misses = list(
            db.collection("ghl_pipelines_v2").where("id", "==", pid).limit(1).stream()
        )
        if misses:
            d = misses[0].to_dict() or {}
            pipeline_name_cache[compact_str(d.get("id") or pid)] = d.get("name")

    # Primary owner labels: roster_people_v1 for these assignedTo IDs only.
    # get_all by doc id, then where ghl_user_id in chunks of 30. No roster stream.
    # Then batched ghl_users_v2 reads of remaining misses.
    user_name_cache: dict[str, str | None] = {}

    def _remember_roster(snap) -> None:
        d = snap.to_dict() or {}
        name = compact_str(d.get("display_name")) or best_person_name(d) or None
        if not name:
            return
        for key in {
            compact_str(d.get("ghl_user_id")),
            compact_str(d.get("ghlUserId")),
            compact_str(snap.id),
        }:
            if key:
                user_name_cache[key] = name

    roster_refs = [db.collection("roster_people_v1").document(uid) for uid in needed_owner_ids]
    for i in range(0, len(roster_refs), 300):
        for snap in db.get_all(roster_refs[i : i + 300]):
            if snap.exists:
                _remember_roster(snap)
    still_missing_roster = [uid for uid in needed_owner_ids if uid not in user_name_cache]
    for i in range(0, len(still_missing_roster), 30):
        chunk = still_missing_roster[i : i + 30]
        if not chunk:
            continue
        for snap in db.collection("roster_people_v1").where("ghl_user_id", "in", chunk).stream():
            _remember_roster(snap)
    fill_missing_ghl_user_names(db, user_name_cache, needed_owner_ids)

    def user_name_from_id(user_id: str | None, opp: dict | None = None) -> str | None:
        if not user_id:
            return None
        uid = str(user_id).strip()
        if not uid:
            return None
        override = OWNER_NAME_OVERRIDES.get(uid.lower())
        if override:
            return override
        hit = user_name_cache.get(uid)
        if hit:
            return hit
        if isinstance(opp, dict):
            for k in ("assignedToName", "assignedToUserName", "assignedUserName", "ownerName"):
                v = opp.get(k)
                if v and str(v).strip():
                    text = compact_str(v)
                    if not looks_like_identifier(text):
                        return text
            au = opp.get("assignedToUser")
            if isinstance(au, dict):
                text = best_person_name(au)
                if text:
                    return text
        return f"Unknown User ({uid[-6:]})"

    def pipeline_name_from_id(pipeline_id: str | None) -> str | None:
        if not pipeline_id:
            return None
        return pipeline_name_cache.get(str(pipeline_id).strip())

    for opp_doc in opp_snaps:
        opp = opp_doc.to_dict() or {}
        if is_non_funnel_pipeline(opp.get("pipelineId")):
            continue

        stage_id = opp.get(contract.stage_field)
        if stage_id not in stage_set:
            continue
        matched_stage += 1

        contact_id = opp.get("contactId")
        if not contact_id:
            continue

        # Join contact via preloaded id map
        cache_key = str(contact_id).strip()
        contact = contacts_map.get(cache_key)
        if not contact:
            continue

        # Extract Sold Date from customFields (ISO string)
        date_sold = None
        for cf in (contact.get("customFields") or []):
            if isinstance(cf, dict) and cf.get("id") == contract.sold_date_custom_field_id:
                date_sold = cf.get("value")
                break        # Interpret Sold Date as a DATE-ONLY field in EST.
        # GHL UI shows a calendar date (e.g., "Mar 1st 2026"). The API wraps it as an ISO timestamp
        # like 2026-03-01T00:00:00.000Z. We must NOT shift that into Feb 28 when converting timezones.
        sold_date_str = None
        if isinstance(date_sold, str) and len(date_sold) >= 10:
            sold_date_str = date_sold[:10]  # YYYY-MM-DD

        if not sold_date_str:
            continue

        # Compare by local date month window (EST)
        # Window boundaries are start_local/end_local; we compare on YYYY-MM-DD.
        # Convert boundaries to YYYY-MM-DD strings.
        start_date_str = start_local.date().isoformat()
        end_date_str = end_local.date().isoformat()

        if not (start_date_str <= sold_date_str < end_date_str):
            continue
        matched_date += 1

        # For display/debug, store dateSold as the YYYY-MM-DD string.
        date_sold_ms = sold_date_str

        # Breakdown by Lead Gen Source (custom field on contact, fallback to attributionSource)
        lead_src = None
        if contract.lead_gen_source_custom_field_id:
            for cf in (contact.get("customFields") or []):
                if isinstance(cf, dict) and cf.get("id") == contract.lead_gen_source_custom_field_id:
                    lead_src = cf.get("value")
                    break
        if not lead_src:
            attr = contact.get("attributionSource") or {}
            if isinstance(attr, dict):
                lead_src = attr.get("sessionSource") or attr.get("medium")

        lead_src = normalize_sales_lead_source(lead_src)
        sweeper_name = sweeper_rehash_last_name(contact, opp)

        # Optional lead source filter. Facebook Quick Form matches Inbound.
        # A filled Sweeper/Rehash Last Name is never Self Gen.
        if excluded_from_self_gen(lead_source, sweeper_name):
            continue
        if lead_source is not None and str(lead_source).strip() != "":
            want = normalize_sales_lead_source(lead_source)
            if str(lead_src).strip().lower() != want.lower():
                continue

        pname_for_filter = pipeline_name_from_id(opp.get("pipelineId")) or str(opp.get("pipelineId") or "unknown")
        if not pipeline_in_scope(pname_for_filter, pipeline=pipeline, sweeper=sweeper):
            continue
        # Owner Performance only. Default callers, including Diamond Sweeper, keep these rows.
        # A Diamond sweeper sale stays with the opportunity owner (Evan, 2026-11-03).
        if exclude_sweeper_rehash and excluded_from_owner_performance(lead_src, sweeper_name) and not owner_performance_credits_sweeper_sale(sweeper_name):
            continue

        opp_id = opp.get(contract.opportunity_id_field) or opp_doc.id
        unique_opp_ids.add(str(opp_id))

        # Canonical sales grain is one unique contact/customer per reporting window.
        # Multiple qualifying opportunities tied to the same contact contribute once
        # to the total and to every breakdown.
        if cache_key in unique_contact_ids:
            continue
        unique_contact_ids.add(cache_key)
        if sweeper_name:
            sweeper_rehash_sales += 1

        # Breakdown by pipeline (human name)
        pname = pipeline_name_from_id(opp.get("pipelineId")) or str(opp.get("pipelineId") or "unknown")
        pipeline_counts[pname] = pipeline_counts.get(pname, 0) + 1

        # Breakdown by opportunity owner (assignedTo).
        # Excluded closers stay in result, pipeline, setter, and lead source.
        owner_id = opp.get("assignedTo")
        oname = user_name_from_id(owner_id, opp) or str(owner_id or "unassigned")
        if not is_excluded_closer(user_id=assigned_user_id(owner_id), name=oname):
            oname = add_casefold_count(owner_counts, owner_labels, oname, empty="unassigned")

        # Breakdown by Setter Last Name (custom field on contact)
        # Primary field can sometimes contain team/channel labels (e.g., Rochester/Buffalo).
        # In that case, fallback to secondary setter field to avoid mis-attribution.
        setter_name_primary = None
        setter_name_fallback = None
        if contract.setter_last_name_custom_field_id or contract.setter_last_name_fallback_custom_field_id:
            for cf in (contact.get("customFields") or []):
                if not isinstance(cf, dict):
                    continue
                cid = str(cf.get("id") or "")
                val = cf.get("value")
                if val in (None, ""):
                    val = cf.get("fieldValueString")
                if cid == contract.setter_last_name_custom_field_id:
                    setter_name_primary = val
                if cid == contract.setter_last_name_fallback_custom_field_id:
                    setter_name_fallback = val

        primary_s = str(setter_name_primary).strip() if setter_name_primary not in (None, "") else ""
        fallback_s = str(setter_name_fallback).strip() if setter_name_fallback not in (None, "") else ""

        invalid_primary_values = INVALID_PRIMARY_SETTERS

        setter_name = primary_s
        if (not setter_name) or (setter_name.strip().lower() in invalid_primary_values and fallback_s):
            setter_name = fallback_s or setter_name

        setter_bucket = add_casefold_count(setter_counts, setter_labels, setter_name, empty="none")

        if lead_src:
            lead_tally = self_gen_count_label(lead_src, sweeper_name)
            lead_source_counts[str(lead_tally)] = lead_source_counts.get(str(lead_tally), 0) + 1

        if len(contrib_rows) < 50:
            contrib_rows.append(
                {
                    "opportunityId": opp_id,
                    "pipelineStageId": stage_id,
                    "pipelineId": opp.get("pipelineId"),
                    "status": opp.get("status"),
                    "contactId": contact_id,
                    "soldDateRaw": date_sold,
                    "dateSold": date_sold_ms,
                    "pipelineName": pipeline_name_from_id(opp.get("pipelineId")),
                    "stageName_contact": contact.get("stageName"),
                    "assignedTo_contact": contact.get("assignedTo"),
                    "setter_contact": contact.get("setter"),
                    "leadSource_contact": contact.get("leadSource"),
                    "lastName_contact": contact.get("lastName"),
                    "sweeperRehashLastName": sweeper_rehash_last_name(contact, opp) or None,
                    "customFieldsPreview": [
                        {"id": cf.get("id"), "value": cf.get("value")}
                        for cf in (contact.get("customFields") or [])
                        if isinstance(cf, dict) and cf.get("value") not in (None, "")
                    ][:12],
                }
            )

        # Optional row hook for dashboards that reuse this locked grain.
        # Invoked after counts/breakdowns so KPI totals cannot change.
        if on_sale is not None:
            on_sale(
                opp=opp,
                contact=contact,
                contact_id=cache_key,
                sold_date=sold_date_str,
                salesperson=oname,
            )

    payload = {
        "metric": contract.metric_name,
        "unit": contract.unit,
        "year": year,
        "month": month,
        "timezone": tz,
        "window_start_local": start_iso,
        "window_end_local": end_iso,
        "result": len(unique_contact_ids),
        "count_method": "COUNT_DISTINCT(ghl_opportunities_v2.contactId) where pipelineStageId in stage_ids AND joined ghl_contacts_v2 Sold Date (date-only, EST window) in window",
        "debug": {
            "opportunities_scanned": scanned,
            "opportunities_matched_stage": matched_stage,
            "opportunities_matched_stage_and_date": matched_date,
            "distinct_opportunity_ids": len(unique_opp_ids),
            "distinct_contact_ids": len(unique_contact_ids),
            "duplicate_opportunities_removed": len(unique_opp_ids) - len(unique_contact_ids),
            "join": "ghl_opportunities_v2.contactId -> ghl_contacts_v2.id",
            "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
        },
        "contract": {
            "base_collection": contract.collection,
            "stage_field": f"{contract.collection}.{contract.stage_field}",
            "opportunity_id_field": f"{contract.collection}.{contract.opportunity_id_field}",
            "deduplication_field": f"{contract.collection}.contactId",
            "contact_join": "ghl_opportunities_v2.contactId -> ghl_contacts_v2.id",
            "sold_date_field": f"ghl_contacts_v2.customFields[{contract.sold_date_custom_field_id}] (ISO)",
            "included_stage_ids": list(contract.stage_ids),
            "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
        },
        "filters": {
            "lead_source": lead_source,
            "exclude_sweeper_rehash": bool(exclude_sweeper_rehash),
        },
        "breakdowns": {
            "sales_by_pipeline": {k: v for k, v in sorted(pipeline_counts.items(), key=lambda kv: (-kv[1], kv[0])) if v > 0},
            "sales_by_owner": finalize_casefold_counts(owner_counts, owner_labels),
            "sales_by_setter_last_name": finalize_casefold_counts(setter_counts, setter_labels),
            "sales_by_lead_gen_source": {k: v for k, v in sorted(lead_source_counts.items(), key=lambda kv: (-kv[1], kv[0])) if v > 0},
            # Locked grain, then the contact Sweeper/Rehash Last Name. Does not change result.
            "sweeper_rehash_sales": sweeper_rehash_sales,
        },
        "sample_rows": contrib_rows,
        "generated_at": datetime.utcnow().isoformat() + "Z",
    }
    return payload


def render_html(payload: dict[str, Any]) -> str:
    # Keep it dead simple for mobile QA.
    rows_html = "".join(
        f"<tr><td><code>{r.get('opportunityId') or ''}</code></td><td><code>{r.get('contactId') or ''}</code></td><td><code>{r.get('pipelineStageId') or ''}</code></td><td>{r.get('pipelineName') or ''}</td><td>{r.get('lastName_contact') or ''}</td><td>{r.get('dateSold') or ''}</td></tr>"
        for r in payload.get("sample_rows", [])
    )

    return f"""<!doctype html>
<html>
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>QA — Sales</title>
  <style>
    body {{ font-family: -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; margin:0; background:#0b0f14; color:#e8eef6; }}
    .wrap {{ padding: 18px; max-width: 980px; margin: 0 auto; }}
    .card {{ background:#121a24; border:1px solid #1f2a38; border-radius:12px; padding:16px; margin-top:12px; }}
    .kpi {{ font-size:44px; font-weight:900; }}
    .label {{ color:#9db0c7; font-size:12px; text-transform:uppercase; letter-spacing:.04em; }}
    code {{ background:#0e1520; padding:2px 6px; border-radius:6px; }}
    table {{ width:100%; border-collapse: collapse; margin-top: 10px; }}
    th, td {{ border-bottom:1px solid #1f2a38; padding:8px; text-align:left; font-size: 13px; }}
    th {{ color:#9db0c7; font-weight:700; }}
    a {{ color:#6ee7b7; }}
  </style>
</head>
<body>
  <div class=\"wrap\">
    <div class=\"card\" style=\"background:linear-gradient(135deg,#00C853 0%,#1b5e20 100%); border:none;\">
      <div style=\"font-weight:900; font-size:18px\">QA — Sales</div>
      <div style=\"opacity:.9\">Window: {payload['window_start_local']} → {payload['window_end_local']} ({payload['timezone']})</div>
    </div>

    <div class=\"card\">
      <div class=\"label\">Result</div>
      <div class=\"kpi\">{payload['result']}</div>
      <div style=\"color:#9db0c7\">Method: {payload['count_method']}</div>
    </div>

    <div class=\"card\">
      <div class=\"label\">Contract (How it is formed from DB)</div>
      <div style=\"margin-top:8px\">Base collection: <code>{payload['contract']['base_collection']}</code></div>
      <div>Sold date field: <code>{payload['contract']['sold_date_field']}</code></div>
      <div>Stage field: <code>{payload['contract']['stage_field']}</code></div><div>Contact join: <code>{payload['contract']['contact_join']}</code></div>
      <div>Opportunity id field: <code>{payload['contract']['opportunity_id_field']}</code></div>
      <div style=\"margin-top:8px\">Included stage IDs: <code>{len(payload['contract']['included_stage_ids'])}</code></div>
      <div style=\"margin-top:8px\">Debug: opps scanned <code>{payload['debug']['opportunities_scanned']}</code>; matched stage <code>{payload['debug']['opportunities_matched_stage']}</code>; matched stage+date <code>{payload['debug']['opportunities_matched_stage_and_date']}</code></div>
      <div style=\"margin-top:8px\">JSON: <a href=\"?format=json\">?format=json</a></div>
    </div>

    <div class=\"card\">
      <div class=\"label\">Sample contributing rows (first 25)</div>
      <table>
        <thead>
          <tr><th>opportunityId</th><th>contactId</th><th>pipelineStageId</th><th>pipeline</th><th>lastName</th><th>dateSold</th></tr>
        </thead>
        <tbody>
          {rows_html or '<tr><td colspan="6">No rows in this window.</td></tr>'}
        </tbody>
      </table>
    </div>

    <div style=\"margin-top:12px; color:#9db0c7; font-size:12px\">Generated at {payload['generated_at']}</div>
  </div>
</body>
</html>"""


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
            pipeline = (qs.get("pipeline", [""])[0] or "").strip() or None
            sweeper = truthy_flag(qs.get("sweeper", [""])[0])
            exclude_sweeper_rehash = truthy_flag(qs.get("exclude_sweeper_rehash", [""])[0])

            # MANDATORY: all reporting uses EST (America/New_York). Ignore any incoming tz param.
            tz = "America/New_York"

            contract = SalesMetricContract()
            db = get_db()
            payload = compute_sales(
                db,
                contract,
                year=year,
                month=month,
                tz=tz,
                start=start,
                end=end,
                lead_source=lead_source,
                pipeline=pipeline,
                sweeper=sweeper,
                exclude_sweeper_rehash=exclude_sweeper_rehash,
            )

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
