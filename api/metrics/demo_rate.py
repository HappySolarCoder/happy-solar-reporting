# -*- coding: utf-8 -*-

"""Vercel Python function: /api/metrics/demo_rate

Metric: Demo Rate
Definition: Percentage of Opportunities Ran whose disposition ("What happened with Appointment?") is "Sit".

Numerator: count of opportunities with dispositionValue == "Sit".
Denominator: count of opportunities with dispositionValue in {"Sit", "No Sit"}.

Time filter:
- First-write-wins Sit/No Sit timestamp: earlier of
  ghl_opportunities_v2.appointmentOccurredAt and
  ghl_opportunities_v2.dispositionDate (both written by ghl-firestore-sync-v2
  from GYGpLKBPfMpiBqyU2ogQ Sit / No Sit). A later follow-up start time must
  not move the sit. Follow-up is not a second sit.
- Month windows computed in America/New_York.

Inbound CAC KPI sits are not changed in this PR. Joanne OF48x1PrhxehlJS3ReMc
is Doors (not inbound title-bucket). Same field can poison inbound sits in
general; this opp is not CAC-attributed.

Filters (optional query params):
- pipeline=<pipeline name>   (e.g., buffalo)
- setter=<setter last name>  (contact custom field Eq4NLTSkJ56KTxbxypuE)
- lead_source=<lead gen source> (contact custom field hd5QqHEOVSsPom5bJ32P; normalized)

Output:
- HTML (default) for QA debugging (includes matching rows table)
- JSON via ?format=json
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from google.cloud import firestore
from google.oauth2 import service_account

METRICS_DIR = Path(__file__).resolve().parent
if str(METRICS_DIR) not in sys.path:
    sys.path.insert(0, str(METRICS_DIR))

from closer_exclusions import is_excluded_closer
from lead_gen_source import inbound_source_label
from pipeline_scope import NON_FUNNEL_PIPELINE_IDS, is_non_funnel_pipeline, pipeline_in_scope, truthy_flag
from sit_timestamp import frozen_sit_timestamp
from sweeper_rehash_attribution import (
    attributed_last_name,
    lead_source_matches,
    self_gen_count_label,
    sweeper_is_demo,
    sweeper_rehash_last_name,
)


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
    metric_name: str = "Demo Rate"
    unit: str = "percentage"

    opp_collection: str = "ghl_opportunities_v2"
    contact_collection: str = "ghl_contacts_v2"
    pipeline_collection: str = "ghl_pipelines_v2"

    timezone: str = "America/New_York"  # MANDATORY

    # Derived fields we write into ghl_opportunities_v2
    disposition_value_field: str = "dispositionValue"  # Sit / No Sit / null
    # GHL custom field "What happened with Appointment?" — source of dispositionValue
    what_happened_custom_field_id: str = "GYGpLKBPfMpiBqyU2ogQ"

    # Stable occurred timestamp used for ran/demo month windows
    appointment_occurred_at_field: str = "appointmentOccurredAt"  # Firestore Timestamp/datetime
    # First Sit/No Sit write time (preserved by sync). Used to freeze a sit that
    # was later rewritten onto a follow-up appointmentStartTime.
    disposition_date_field: str = "dispositionDate"

    # Pipeline scope
    included_pipeline_names: tuple[str, ...] = ("buffalo", "rochester", "virtual", "syracuse", "rehash", "sweeper")
    excluded_pipeline_names: tuple[str, ...] = ("inbound/lead locker",)  # do not exclude sweeper/rehash

    # Breakdown fields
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



def as_dt(v: Any) -> datetime | None:
    """Coerce Firestore Timestamp/datetime/ISO string to datetime."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def to_local_iso(dt: datetime | None, tz_name: str) -> str | None:
    if not dt:
        return None
    from zoneinfo import ZoneInfo

    aware = dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo("UTC"))
    return aware.astimezone(ZoneInfo(tz_name)).isoformat()


def load_demo_rate_snaps(
    db: firestore.Client,
    c: MetricContract,
    start_utc: datetime,
    end_utc: datetime,
) -> list:
    """Union of appointmentOccurredAt and dispositionDate window scans.

    Needed when a follow-up rewrites appointmentOccurredAt out of the original
    sit day/month. Do not full-stream the collection if a query fails.
    """
    by_id: dict[str, Any] = {}
    for snap in (
        db.collection(c.opp_collection)
        .where(c.appointment_occurred_at_field, ">=", start_utc)
        .where(c.appointment_occurred_at_field, "<", end_utc)
        .stream()
    ):
        by_id[snap.id] = snap
    try:
        for snap in (
            db.collection(c.opp_collection)
            .where(c.disposition_date_field, ">=", start_utc)
            .where(c.disposition_date_field, "<", end_utc)
            .stream()
        ):
            by_id.setdefault(snap.id, snap)
    except Exception:
        pass
    return list(by_id.values())


def normalize_lead_source(v: Any) -> str:
    """Normalize lead gen source to canonical casing.

    Business update: "Virtual" is now treated as "Phones".
    """

    if v is None:
        return "none"
    s = str(v).strip()
    if not s:
        return "none"

    low = s.lower()
    if low in ("crm ui", "hand", "manual"):
        return "none"

    if low in ("doors", "door", "d2d"):
        return "Doors"

    # New canonical
    if low in ("phones", "phone", "ph", "call", "calls"):
        return "Phones"

    # Legacy mapping
    if low in ("virtual", "virt"):
        return "Phones"

    if low in ("3pl", "3p", "threepl"):
        return "3PL"

    labeled = inbound_source_label(s)
    if labeled:
        return labeled
    return s


def compact_str(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


# Same overrides the sales and appointments dashboards use for assignedTo.
OWNER_NAME_OVERRIDES = {
    "0fhsjcmlntce0cpjyfhj": "William Breen",
}


def looks_like_identifier(value: Any) -> bool:
    text = compact_str(value)
    if not text or " " in text or len(text) < 12:
        return False
    return all(ch.isalnum() or ch in {"-", "_"} for ch in text)


def best_person_name(record: dict[str, Any] | None, *, fallback: str = "") -> str:
    if not isinstance(record, dict):
        return fallback
    joined = " ".join(
        part
        for part in (compact_str(record.get("firstName")), compact_str(record.get("lastName")))
        if part
    )
    for candidate in (
        record.get("name"),
        record.get("displayName"),
        record.get("fullName"),
        record.get("display_name"),
        record.get("ghl_user_name"),
        joined,
        record.get("firstName"),
        record.get("lastName"),
    ):
        text = compact_str(candidate)
        if text and not looks_like_identifier(text):
            return text
    return fallback


def assigned_user_id(opp: dict | None) -> str:
    """GHL opportunity owner. assignedTo is the user id, or a user object with one."""
    if not isinstance(opp, dict):
        return ""
    raw = opp.get("assignedTo")
    if isinstance(raw, dict):
        return compact_str(raw.get("id") or raw.get("userId"))
    return compact_str(raw)


def _user_email(row: dict | None) -> str:
    if not isinstance(row, dict):
        return ""
    for key in ("email", "emailAddress", "userEmail"):
        text = compact_str(row.get(key)).lower()
        if "@" in text and " " not in text and len(text) <= 254:
            return text
    return ""


def _remember_user(directory: dict[str, dict[str, str]], key: str, name: str, email: str, *, prefer_name: bool) -> None:
    if not key:
        return
    row = directory.setdefault(key, {"name": "", "email": "", "ghl_user_id": key})
    if name and (prefer_name or not row["name"]):
        row["name"] = name
    if email and not row["email"]:
        row["email"] = email


_IN_CHUNK = 30
_CACHE_TTL_SECONDS = 60.0
_CACHE_MAX = 16
_closer_cache: dict[tuple[str, ...], tuple[float, dict[str, dict[str, str]]]] = {}
_setter_cache: dict[tuple[str, ...], tuple[float, list[dict[str, str]]]] = {}


def _cache_get(cache: dict, key: tuple):
    hit = cache.get(key)
    if hit is None:
        return None
    stored, value = hit
    if time.monotonic() - stored > _CACHE_TTL_SECONDS:
        cache.pop(key, None)
        return None
    return value


def _cache_put(cache: dict, key: tuple, value) -> None:
    cache[key] = (time.monotonic(), value)
    if len(cache) <= _CACHE_MAX:
        return
    oldest = min(cache, key=lambda item: cache[item][0])
    cache.pop(oldest, None)


def _query_in(db: firestore.Client, collection: str, field: str, values: list[str]):
    """One bounded `in` read per chunk. Firestore allows 30 values per query."""
    found = []
    for start in range(0, len(values), _IN_CHUNK):
        chunk = values[start : start + _IN_CHUNK]
        if not chunk:
            continue
        found.extend(db.collection(collection).where(field, "in", chunk).stream())
    return found


def _read_closer_directory(db: firestore.Client, needed: list[str]) -> dict[str, dict[str, str]]:
    directory: dict[str, dict[str, str]] = {}

    def take_roster(snap) -> None:
        data = snap.to_dict() or {}
        name = compact_str(data.get("display_name")) or best_person_name(data)
        email = _user_email(data)
        for key in {
            compact_str(data.get("ghl_user_id")),
            compact_str(data.get("ghlUserId")),
            compact_str(snap.id),
        }:
            _remember_user(directory, key, name, email, prefer_name=True)

    roster_refs = [db.collection("roster_people_v1").document(uid) for uid in needed]
    for i in range(0, len(roster_refs), 300):
        for snap in db.get_all(roster_refs[i : i + 300]):
            if getattr(snap, "exists", False):
                take_roster(snap)
    still_roster = [uid for uid in needed if not directory.get(uid, {}).get("name")]
    for snap in _query_in(db, "roster_people_v1", "ghl_user_id", still_roster):
        take_roster(snap)

    def take_ghl(snap) -> None:
        data = snap.to_dict() or {}
        name = compact_str(data.get("name")) or best_person_name(data)
        email = _user_email(data)
        keys = {
            compact_str(data.get("id")),
            compact_str(data.get("userId")),
            compact_str(getattr(snap, "id", "")),
        }
        for key in keys:
            _remember_user(directory, key, name, email, prefer_name=False)

    user_refs = [db.collection("ghl_users_v2").document(uid) for uid in needed]
    for i in range(0, len(user_refs), 300):
        for snap in db.get_all(user_refs[i : i + 300]):
            if getattr(snap, "exists", False):
                take_ghl(snap)

    def incomplete() -> list[str]:
        pending = []
        for uid in needed:
            profile = directory.get(uid) or {}
            if profile.get("name") and profile.get("email"):
                continue
            pending.append(uid)
        return pending

    for field in ("id", "userId"):
        pending = incomplete()
        if not pending:
            break
        for snap in _query_in(db, "ghl_users_v2", field, pending):
            take_ghl(snap)
    return directory


def load_closer_directory(db: firestore.Client, user_ids) -> dict[str, dict[str, str]]:
    """assignedTo -> name and email.

    Roster display names win, matching sales and appointments. Email and a
    missed name come from ghl_users_v2, the synced GHL user directory.
    One bounded get_all plus one batched `in` read per collection. No per-user
    query, no opportunity stream, and no full user stream. Repeated asks for
    the same ids reuse a short in-memory cache.
    """
    needed: list[str] = []
    seen: set[str] = set()
    for raw in user_ids:
        uid = compact_str(raw)
        if not uid or uid in seen:
            continue
        seen.add(uid)
        needed.append(uid)
    if not needed:
        return {}
    key = tuple(sorted(needed))
    cached = _cache_get(_closer_cache, key)
    if cached is not None:
        return {uid: dict(row) for uid, row in cached.items()}
    directory = _read_closer_directory(db, needed)
    _cache_put(_closer_cache, key, directory)
    return {uid: dict(row) for uid, row in directory.items()}


def load_setter_directory(db: firestore.Client, last_names) -> list[dict[str, str]]:
    """Full name and identity for the last names stored on setter rows.

    roster_people_v1.ghl_setter_last_name is the setter row key. ghl_users_v2
    lastName fills a roster miss. One batched `in` read per collection, then a
    short cache. No full collection stream.
    """
    needed: list[str] = []
    seen: set[str] = set()
    for raw in last_names:
        label = compact_str(raw)
        if not label or label.casefold() in {"none", "unassigned", "unknown"}:
            continue
        if label.casefold() in seen:
            continue
        seen.add(label.casefold())
        needed.append(label)
    if not needed:
        return []
    key = tuple(sorted(name.casefold() for name in needed))
    cached = _cache_get(_setter_cache, key)
    if cached is not None:
        return [dict(row) for row in cached]
    wanted = {name.casefold() for name in needed}
    found: list[dict[str, str]] = []
    seen_people: set[tuple[str, str]] = set()

    def add(full_name: str, last_name: str, user_id: str, email: str) -> None:
        full_name = compact_str(full_name)
        last_name = compact_str(last_name)
        user_id = compact_str(user_id)
        if not full_name or not last_name or last_name.casefold() not in wanted:
            return
        ident = (user_id or full_name.casefold(), last_name.casefold())
        if ident in seen_people:
            return
        seen_people.add(ident)
        found.append(
            {
                "full_name": full_name,
                "last_name": last_name,
                "ghl_user_id": user_id,
                "email": email,
            }
        )

    for snap in _query_in(db, "roster_people_v1", "ghl_setter_last_name", needed):
        data = snap.to_dict() or {}
        add(
            compact_str(data.get("display_name")) or best_person_name(data),
            compact_str(data.get("ghl_setter_last_name")),
            compact_str(data.get("ghl_user_id") or data.get("ghlUserId")),
            _user_email(data),
        )
    for snap in _query_in(db, "ghl_users_v2", "lastName", needed):
        data = snap.to_dict() or {}
        add(
            compact_str(data.get("name")) or best_person_name(data),
            compact_str(data.get("lastName")),
            compact_str(data.get("id") or data.get("userId") or getattr(snap, "id", "")),
            _user_email(data),
        )
    _cache_put(_setter_cache, key, found)
    return [dict(row) for row in found]


def resolve_closer(opp: dict, directory: dict[str, dict[str, str]]) -> tuple[str, str, str]:
    """Display name, GHL user id, and email for the opportunity owner.

    Empty name means this opp is not a closer row. The sit total does not use this.
    """
    uid = assigned_user_id(opp)
    profile = directory.get(uid) or {}
    email = profile.get("email") or ""
    override = OWNER_NAME_OVERRIDES.get(uid.lower()) if uid else None
    if override:
        return override, uid, email
    if profile.get("name"):
        return profile["name"], uid, email
    for key in ("assignedToName", "assignedToUserName", "assignedUserName", "ownerName"):
        raw_name = opp.get(key)
        if not isinstance(raw_name, str):
            continue
        text = " ".join(raw_name.split())
        if not text or len(text) > 80 or looks_like_identifier(text):
            continue
        return text, uid, email
    assigned_user = opp.get("assignedToUser")
    if isinstance(assigned_user, dict):
        text = best_person_name(assigned_user)
        if text:
            return text, uid, email
    if isinstance(opp.get("assignedTo"), dict):
        text = best_person_name(opp.get("assignedTo"))
        if text:
            return text, uid, email
    if uid:
        return f"Unknown User ({uid[-6:]})", uid, email
    return "", "", ""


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


def contact_custom_field(contact: dict, cf_id: str) -> Any:
    for cf in (contact.get("customFields") or []):
        if isinstance(cf, dict) and cf.get("id") == cf_id:
            return cf.get("value")
    return None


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


def pipeline_name_lookup(
    db: firestore.Client,
    pipeline_ids,
    stage_names: dict[str, str] | None = None,
) -> dict[str, str]:
    """Bounded ghl_pipelines_v2 get_all for pipelineIds on the already-fetched opp set.

    When ``stage_names`` is passed, stage id → name is filled from the same
    pipeline documents. Callers use that for One Legger and Demo-* checks.
    """
    out: dict[str, str] = {}

    def remember_stages(data: dict) -> None:
        if stage_names is None:
            return
        for stage in data.get("stages") or []:
            if not isinstance(stage, dict):
                continue
            sid = compact_str(stage.get("id"))
            sname = compact_str(stage.get("name"))
            if sid and sname and sid not in stage_names:
                stage_names[sid] = sname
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
            remember_pipeline_name(out, d.get("name"), d.get("id"), snap.id)
            remember_stages(d)
    for pid in needed:
        if any(key in out for key in pipeline_id_keys(pid)):
            name = next(out[key] for key in pipeline_id_keys(pid) if key in out)
            remember_pipeline_name(out, name, pid)
            continue
        misses = list(
            db.collection("ghl_pipelines_v2").where("id", "==", pid).limit(1).stream()
        )
        if misses:
            d = misses[0].to_dict() or {}
            remember_pipeline_name(out, d.get("name"), d.get("id"), misses[0].id, pid)
            remember_stages(d)
    return out


def contact_lookup(db: firestore.Client, contact_id: str) -> dict | None:
    """Fetch contact by doc id; fallback to query where('id','==',contact_id)."""
    if not contact_id:
        return None

    snap = db.collection(MetricContract.contact_collection).document(str(contact_id)).get()
    if snap.exists:
        return snap.to_dict() or {}

    # fallback join (doc_id may not match)
    q = db.collection(MetricContract.contact_collection).where("id", "==", str(contact_id)).limit(1)
    docs = list(q.stream())
    if docs:
        return docs[0].to_dict() or {}
    return None


def parse_int(qs: dict[str, list[str]], key: str, default: int) -> int:
    try:
        return int(qs.get(key, [str(default)])[0])
    except Exception:
        return default


def pipeline_in_demo_scope(pname_low: str, contract: MetricContract) -> bool:
    """Same include/exclude lists demo_rate uses for Sit and No Sit."""
    if not pname_low:
        return False
    if pname_low in contract.excluded_pipeline_names:
        return False
    if pname_low not in contract.included_pipeline_names:
        return False
    return True


def frozen_disposition_local(
    opp: dict,
    contract: MetricContract,
    start_local: datetime,
    end_local: datetime,
    now_utc: datetime,
) -> tuple[datetime, str] | None:
    """Sit/No Sit whose frozen timestamp falls in [start_local, end_local).

    Shared with FMA payroll so week membership cannot drift from demo_rate.
    A follow-up is not a second sit: frozen_sit_timestamp is first-write-wins.
    """
    dispo = opp.get(contract.disposition_value_field)
    if dispo not in ("Sit", "No Sit"):
        return None
    frozen_dt = frozen_sit_timestamp(
        opp.get(contract.appointment_occurred_at_field),
        opp.get(contract.disposition_date_field),
    )
    if not frozen_dt:
        return None
    if frozen_dt > now_utc:
        return None
    try:
        from zoneinfo import ZoneInfo

        local_dt = frozen_dt.astimezone(ZoneInfo(contract.timezone))
    except Exception:
        return None
    if not (start_local <= local_dt < end_local):
        return None
    return local_dt, dispo


def html_page(payload: dict) -> str:
    # Dark QA page (matches other QA endpoints)
    rows = payload.get("rows") or []

    def esc(x: Any) -> str:
        return (
            str(x)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    table_rows = "".join(
        f"<tr><td>{esc(r.get('opportunityId'))}</td><td>{esc(r.get('pipeline'))}</td><td>{esc(r.get('disposition'))}</td><td>{esc(r.get('frozenAppointmentOccurredAt'))}</td><td>{esc(r.get('appointmentOccurredAt'))}</td><td>{esc(r.get('dispositionDate'))}</td><td>{esc(r.get('contactFirstName'))}</td><td>{esc(r.get('contactLastName'))}</td><td>{esc(r.get('setter'))}</td><td>{esc(r.get('lead_source'))}</td></tr>"
        for r in rows[:500]
    )

    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>QA — Demo Rate</title>
  <style>
    body {{ font-family: ui-sans-serif, system-ui, -apple-system; margin: 0; background:#0b1220; color:#e5e7eb; }}
    .wrap {{ max-width: 1200px; margin: 0 auto; padding: 18px; }}
    .title {{ font-size: 20px; font-weight: 900; }}
    .sub {{ color:#9ca3af; margin-top:4px; }}
    .grid {{ display:grid; grid-template-columns: repeat(12, 1fr); gap: 12px; margin-top: 14px; }}
    .card {{ grid-column: span 4; background:#0f172a; border:1px solid rgba(255,255,255,0.06); border-radius: 14px; padding: 14px; }}
    .label {{ color:#9ca3af; font-size: 12px; font-weight: 800; }}
    .kpi {{ font-size: 34px; font-weight: 950; margin-top: 6px; }}
    .meta {{ color:#9ca3af; font-size: 12px; margin-top: 6px; }}
    .wide {{ grid-column: span 12; }}
    table {{ width:100%; border-collapse: collapse; }}
    th, td {{ border-bottom: 1px solid rgba(255,255,255,0.06); padding: 8px 10px; font-size: 12px; text-align:left; }}
    th {{ color:#a7f3d0; font-weight: 900; }}
    a {{ color:#34d399; }}
    code {{ background: rgba(255,255,255,0.06); padding: 2px 6px; border-radius: 8px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="title">QA — Demo Rate</div>
    <div class="sub">{esc(payload.get('metric_name'))} • window {esc(payload.get('window_start_local'))} → {esc(payload.get('window_end_local'))} ({esc(payload.get('timezone'))})</div>

    <div class="grid">
      <div class="card">
        <div class="label">Demo Rate</div>
        <div class="kpi">{esc(payload.get('result'))}%</div>
        <div class="meta">Demos {esc(payload.get('sit_count'))} / Ran {esc(payload.get('ran_count'))}</div>
      </div>
      <div class="card">
        <div class="label">Filters</div>
        <div class="meta"><code>pipeline</code>: {esc(payload.get('filters', {}).get('pipeline') or '—')}</div>
        <div class="meta"><code>setter</code>: {esc(payload.get('filters', {}).get('setter') or '—')}</div>
        <div class="meta"><code>lead_source</code>: {esc(payload.get('filters', {}).get('lead_source') or '—')}</div>
      </div>
      <div class="card">
        <div class="label">JSON</div>
        <div class="meta"><a href="?format=json&year={esc(payload.get('year'))}&month={esc(payload.get('month'))}">?format=json</a></div>
      </div>

      <div class="card wide">
        <div class="label">Matching opportunities (first 500)</div>
        <div class="meta">Row count: {len(rows)} (table capped at 500)</div>
        <div style="overflow:auto; margin-top:10px">
          <table>
            <thead>
              <tr>
                <th>opportunityId</th>
                <th>pipeline</th>
                <th>disposition</th>
                <th>Demo timestamp</th>
                <th>appointmentOccurredAt (raw)</th>
                <th>dispositionDate</th>
                <th>contactFirstName</th>
                <th>contactLastName</th>
                <th>setter</th>
                <th>lead_source</th>
              </tr>
            </thead>
            <tbody>
              {table_rows}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</body>
</html>"""


def build_payload(db: firestore.Client, year: int, month: int, filters: dict[str, str | None], start: str | None = None, end: str | None = None) -> dict:
    c = MetricContract()
    if start and end:
        start_local, end_local, start_str, end_str = date_range_window(start, end, c.timezone)
    else:
        start_local, end_local, start_str, end_str = month_window(year, month, c.timezone)

    # Firestore query: only scan opportunities in the month window (big speedup)
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)
    now_utc = datetime.now(timezone.utc)

    # Do not cap the warehouse scan at "now". Locked opp only:
    # Joanne Miechowski OF48x1PrhxehlJS3ReMc / contact vPLhdbmd9ggy9d0i0GTY
    # Buffalo GQtUlcTmLJ61HZjrGEPC / Demo-Negotiating d22673c6-28aa-48c8-821b-8a8573d498da
    # appointmentOccurredAt 2026-08-26T18:00:00Z (follow-up, still future vs now)
    # dispositionDate 2026-08-20T20:45:48.990Z (first Sit write — freeze here)
    # lastStageChangeAt 2026-08-20T20:45:46.331Z (New Appointment → Demo-Negotiating)
    # 2025 duplicate is not this opp. Frozen stamp still capped below.
    # Do not fall back to a full collection stream if a query fails.
    opp_snaps = load_demo_rate_snaps(db, c, start_utc, end_utc)

    needed_contact_ids: list[str] = []
    needed_pipeline_ids: list[str] = []
    for snap in opp_snaps:
        opp = snap.to_dict() or {}
        cid = compact_str(opp.get("contactId"))
        if cid:
            needed_contact_ids.append(cid)
        pid_raw = opp.get("pipelineId")
        if pipeline_id_keys(pid_raw):
            needed_pipeline_ids.extend(pipeline_id_keys(pid_raw))

    stage_names: dict[str, str] = {}
    pipelines = pipeline_name_lookup(db, needed_pipeline_ids, stage_names)
    contacts_map = load_contacts_by_ids(db, needed_contact_ids)

    matching = []
    ran = 0
    sit = 0
    sweeper_ran = 0
    sweeper_demos = 0
    seen_sweeper: set[str] = set()

    # breakdowns
    ran_by_setter: dict[str, int] = {}
    sit_by_setter: dict[str, int] = {}
    setter_labels: dict[str, str] = {}
    ran_by_owner: dict[str, int] = {}
    sit_by_owner: dict[str, int] = {}
    owner_labels: dict[str, str] = {}
    owner_profiles: dict[str, dict[str, str]] = {}
    by_pipeline: dict[str, int] = {}
    sit_by_pipeline: dict[str, int] = {}
    by_lead: dict[str, int] = {}
    sit_by_lead: dict[str, int] = {}

    # Closer is the opportunity's assigned user. A directory miss cannot change
    # who counts as a demo; it only leaves that closer row unnamed.
    owner_ids = [assigned_user_id(snap.to_dict() or {}) for snap in opp_snaps]
    try:
        closer_directory = load_closer_directory(db, owner_ids) if any(owner_ids) else {}
    except Exception:
        closer_directory = {}

    def remember_closer(label: str, uid: str, email: str) -> None:
        key = label.casefold()
        profile = owner_profiles.get(key)
        if profile is None:
            owner_profiles[key] = {"name": label, "ghl_user_id": uid, "email": email}
            return
        if uid and profile.get("ghl_user_id") not in ("", uid):
            profile["ghl_user_id"] = ""
            profile["email"] = ""
        elif email and not profile.get("email"):
            profile["email"] = email
        if label and len(label) >= len(profile.get("name") or ""):
            profile["name"] = label

    for snap in opp_snaps:
        opp = snap.to_dict() or {}
        if is_non_funnel_pipeline(opp.get("pipelineId")):
            continue

        pname = resolve_pipeline_name(pipelines, opp.get("pipelineId"), fallback="").strip()
        pname_low = pname.lower()

        if not pipeline_in_demo_scope(pname_low, c):
            continue

        windowed = frozen_disposition_local(opp, c, start_local, end_local, now_utc)
        if not windowed:
            continue
        local_dt, dispo = windowed

        # join contact for setter + lead source filters/breakdowns
        contact = contacts_map.get(str(opp.get("contactId") or "").strip()) or {}
        setter_opp = opportunity_custom_field(opp, c.setter_last_name_opportunity_cf_id)
        setter_contact = contact_custom_field(contact, c.setter_last_name_contact_cf_id)
        setter = setter_opp if setter_opp not in (None, "") else setter_contact
        lead = normalize_lead_source(contact_custom_field(contact, c.lead_gen_source_contact_cf_id))
        sweeper_last = sweeper_rehash_last_name(contact, opp, c.sweeper_rehash_last_name_cf_id)
        # Same ET business date payroll uses for Thu–Wed week membership
        # (frozen sit timestamp localized to America/New_York). Sweeper credit
        # starts 2026-09-24. Earlier sits stay with the setter, including the
        # breakdown commissions and the Scottsdale incentive read.
        appointment_date = local_dt.date()
        credited = attributed_last_name(setter, lead, sweeper_last, appointment_date)
        setter_s = normalize_person_display(credited, empty="none")

        # Apply optional filters. pipeline=sweeper matches Sweeper and Rehash.
        if not pipeline_in_scope(
            pname,
            pipeline=filters.get("pipeline"),
            sweeper=truthy_flag(filters.get("sweeper")),
        ):
            continue
        if filters.get("setter") and setter_s.lower() != str(filters["setter"]).strip().lower():
            continue
        if not lead_source_matches(filters.get("lead_source"), lead, sweeper_last, appointment_date):
            continue

        ran += 1
        if dispo == "Sit":
            sit += 1

        stage_id = compact_str(opp.get("pipelineStageId") or opp.get("pipelineStageUId"))
        stage_label = (
            compact_str(opp.get("pipelineStageName") or opp.get("stageName"))
            or (stage_names.get(stage_id) if stage_id else "")
            or ""
        )
        # Sweeper credit follows the contact field on included pipelines, excluding Inbound/Lead Locker. Company
        # sit/ran above is unchanged. One Legger is not a sweeper demo.
        # An earlier FMA sit on this contact does not drop this row.
        if sweeper_last:
            sweeper_key = str(opp.get("id") or snap.id)
            if sweeper_key not in seen_sweeper:
                seen_sweeper.add(sweeper_key)
                sweeper_ran += 1
                if sweeper_is_demo(dispo, stage_label):
                    sweeper_demos += 1

        setter_s = add_casefold_count(ran_by_setter, setter_labels, setter_s, empty="none")
        if dispo == "Sit":
            add_casefold_count(sit_by_setter, setter_labels, setter_s, empty="none")
        closer, closer_id, closer_email = resolve_closer(opp, closer_directory)
        if closer and closer.casefold() not in {"unassigned", "none", "unknown"}:
            # Closer rows only. ran/sit totals and setter breakdowns already counted.
            if not is_excluded_closer(user_id=closer_id, name=closer):
                closer_label = add_casefold_count(ran_by_owner, owner_labels, closer, empty="unassigned")
                remember_closer(closer_label, closer_id, closer_email)
                if dispo == "Sit":
                    add_casefold_count(sit_by_owner, owner_labels, closer, empty="unassigned")
        by_pipeline[pname] = by_pipeline.get(pname, 0) + 1
        lead_tally = self_gen_count_label(lead, sweeper_last)
        by_lead[lead_tally] = by_lead.get(lead_tally, 0) + 1
        if dispo == "Sit":
            sit_by_lead[lead_tally] = sit_by_lead.get(lead_tally, 0) + 1
            sit_by_pipeline[pname] = sit_by_pipeline.get(pname, 0) + 1

        matching.append(
            {
                "opportunityId": str(opp.get("id") or snap.id),
                "pipeline": pname,
                "disposition": dispo,
                "frozenAppointmentOccurredAt": local_dt.isoformat(),
                "appointmentOccurredAt": to_local_iso(
                    as_dt(opp.get(c.appointment_occurred_at_field)), c.timezone
                ),
                "dispositionDate": to_local_iso(
                    as_dt(opp.get(c.disposition_date_field)), c.timezone
                ),
                "contactFirstName": contact.get("firstName"),
                "contactLastName": contact.get("lastName"),
                "setter": setter_s,
                "lead_source": lead,
                "sweeperRehashLastName": sweeper_last,
                "closer": closer or None,
                "contactId": compact_str(opp.get("contactId")) or None,
                # GHL pipeline stage. Sit/No Sit above is the company demo flag.
                "pipelineId": compact_str(opp.get("pipelineId")) or None,
                "pipelineStageId": stage_id or None,
                "pipelineStageName": stage_label or None,
            }
        )

    pct = round((sit / ran) * 100, 1) if ran else 0.0

    try:
        setter_names = list(setter_labels.values())
        setter_profiles = load_setter_directory(db, setter_names) if setter_names else []
    except Exception:
        setter_profiles = []

    return {
        "metric_name": c.metric_name,
        "unit": c.unit,
        "timezone": c.timezone,
        "year": year,
        "month": month,
        "window_start_local": start_str,
        "window_end_local": end_str,
        "filters": filters,
        "ran_count": ran,
        "sit_count": sit,
        "result": pct,
        "count_method": (
            "Demos / Ran. Window = first-write-wins "
            "min(appointmentOccurredAt, dispositionDate). "
            "GYGpLKBPfMpiBqyU2ogQ / dispositionValue for a demo or no demo. "
            "Follow-up is not a second demo."
        ),
        "breakdowns": {
            "ran_by_setter_last_name": finalize_casefold_counts(ran_by_setter, setter_labels),
            "sit_by_setter_last_name": finalize_casefold_counts(sit_by_setter, setter_labels),
            "ran_by_owner": finalize_casefold_counts(ran_by_owner, owner_labels),
            "sit_by_owner": finalize_casefold_counts(sit_by_owner, owner_labels),
            "demo_rate_by_setter_last_name": finalize_casefold_counts(ran_by_setter, setter_labels),  # legacy: was misnamed; kept for backward-compat

            "demo_rate_by_pipeline": by_pipeline,
            "ran_by_pipeline": by_pipeline,
            "sit_by_pipeline": sit_by_pipeline,
            "ran_by_lead_gen_source": by_lead,
            "sit_by_lead_gen_source": sit_by_lead,
            "demo_rate_by_lead_gen_source": {k: (round((sit_by_lead.get(k,0)/v)*100,1) if v else 0.0) for k,v in by_lead.items()},
            # Last-name sweeper credit on included pipelines, excluding Inbound/Lead Locker. Not the Rehash pipeline total.
            "sweeper_rehash_ran": sweeper_ran,
            "sweeper_rehash_demos": sweeper_demos,
        },
        "rows": matching,
        "owner_profiles": list(owner_profiles.values()),
        "setter_profiles": setter_profiles,
        "contract": {
            "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
        },
        "debug": {
            "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
        },
    }


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        qs = parse_qs(urlparse(self.path).query)
        now = datetime.utcnow()

        year = parse_int(qs, "year", now.year)
        month = parse_int(qs, "month", now.month)
        fmt = (qs.get("format", [""])[0] or "").lower()

        start = (qs.get("start", [None])[0] or None)
        end = (qs.get("end", [None])[0] or None)

        filters = {
            "pipeline": (qs.get("pipeline", [None])[0] or None),
            "setter": (qs.get("setter", [None])[0] or None),
            "lead_source": (qs.get("lead_source", [None])[0] or None),
            "sweeper": (qs.get("sweeper", [None])[0] or None),
        }

        try:
            db = get_db()
            payload = build_payload(db, year, month, filters, start, end)
            # Emails stay on the copilot path. The public QA payload does not include them.
            public = dict(payload)
            public.pop("owner_profiles", None)
            public.pop("setter_profiles", None)

            if fmt == "json":
                body = json.dumps(public, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "public, s-maxage=600, stale-while-revalidate=3600")
                self.end_headers()
                self.wfile.write(body)
                return

            body = html_page(public).encode("utf-8")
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


def opportunity_custom_field(opportunity: dict | None, custom_field_id: str) -> Any:
    if not opportunity:
        return None
    for cf in (opportunity.get("customFields") or []):
        if isinstance(cf, dict) and cf.get("id") == custom_field_id:
            return cf.get("value") or cf.get("fieldValueString")
    return None
