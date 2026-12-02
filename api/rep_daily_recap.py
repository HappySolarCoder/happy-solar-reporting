# -*- coding: utf-8 -*-

"""Vercel Python function: /api/rep_daily_recap

Rep Daily Recap dashboard.

Purpose:
- Show prior-day GHL appointments grouped by opportunity owner.
- Show the logged appointment outcome for each appointment.
- Add prior-day Powerline dials and Raydar doors knocked into each owner bucket
  as a simple "worked yesterday" recap.
- Appointments count only when the opportunity is in a territory pipeline
  (Buffalo / Rochester / Syracuse / Virtual). Sweeper, Rehash, Inbound/Lead
  Locker and Recruiting are excluded (ClickUp 86bc7a8zw, 86bc7ahnt).
- A marked demo (dispositionValue Sit) stays on the Eastern day it was
  marked. That day is frozen_sit_timestamp: the earlier of
  appointmentOccurredAt and dispositionDate (same first-write rule as
  Demo Rate). Moving the follow-up appointmentStartTime to a later day
  does not remove the demo (ClickUp 86bcarfdp, Kacia Coscia).

Identity join (Powerline / Raydar -> owner row):
- Seed owner cards from the full sales roster (role=rep / categories
  contain rep, plus ghl_user_id). Zero-activity roster reps still render.
- Warehouse 2026-09-02: roster_people_v1 is still 23 rows (9 rep /
  14 setter). April is still not a roster rep. Jeff/Mark/Evan Day are
  also off-roster; they appear only via appointments or this join.
- Roster reps keep the on-roster join (ghl_user_id / raydar_user_id /
  display_name).
- Also map onto owners already on the page (GHL assignedTo / owner_label)
  and onto non-setter ghl_users_v2 rows so a closer with no appointments
  that day still gets one owner card.
- Live warehouse IDs still hold: ghl IJrbhufMjsmwdxf252sb
  April Cornell-DeAngelis / raydar jLZoREmBADZmWjoUIiwdAf2BnsE3
  April Cornell. Email comes from ghl_users_v2 (april@happyslr.com).
- Hyphenated last names accept an unambiguous first+last short form
  ("April Cornell" -> "April Cornell-DeAngelis").
- Do not create owner rows for roster setters (Breen, Bo Hill, Emerson,
  Mancini, Meehan, Frazier, Evan Test Setter, …). Setter name/id/email
  stay out of the GHL directory sweep.

Window semantics:
- Default window is yesterday in America/New_York.
- Optional query params:
  - date=YYYY-MM-DD
  - start=YYYY-MM-DD&end=YYYY-MM-DD
- Scheduled rows use appointmentStartTime in that ET window.
- Marked Sit rows also match when frozen_sit_timestamp falls in the
  window, even if appointmentStartTime is now a different day.

Data sources:
- happy-solar Firestore:
  - ghl_opportunities_v2
  - ghl_contacts_v2
  - ghl_pipelines_v2
  - ghl_users_v2
  - roster_people_v1
  - raydar_users_v1
  - raydar_leads_v1
- Powerline Firestore:
  - powerline_call_history
  - powerline_agents
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlparse
from zoneinfo import ZoneInfo

from google.cloud import firestore
from google.oauth2 import service_account

API_DIR = Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from dashboard_nav import dashboard_nav_css, render_dashboard_nav
from knock_count import (
    knock_events,
    load_field_event_index,
    orphan_ledger_events,
    raydar_lead_query,
    to_millis,
)
from raydar_test_data import is_excluded_raydar_record, is_raydar_test_record, user_record_keys

METRICS_DIR = API_DIR / "metrics"
if str(METRICS_DIR) not in sys.path:
    sys.path.insert(0, str(METRICS_DIR))

from closer_exclusions import assigned_user_id, is_excluded_closer
from lead_gen_source import inbound_source_label
from pipeline_scope import NON_FUNNEL_PIPELINE_IDS, is_non_funnel_pipeline
from sit_timestamp import frozen_sit_timestamp


TZ = ZoneInfo("America/New_York")
POWERLINE_DEFAULT_PROJECT_ID = "gen-lang-client-0395385938"
OWNER_NAME_OVERRIDES = {
    "0fhsjcmlntce0cpjyfhj": "William Breen",
}
SETTER_LAST_NAME_FIELD_ID = "Eq4NLTSkJ56KTxbxypuE"
SETTER_LAST_NAME_FALLBACK_FIELD_ID = "Xhy6k4xfHRJ6s5IbfA5x"
LEAD_SOURCE_FIELD_ID = "hd5QqHEOVSsPom5bJ32P"
SELF_GEN_LEAD_SOURCE = "Self Gen"

# Territory (market) pipelines. Mirrors api/metrics/inbound_cac.py TERRITORY_PIPELINE_IDS.
BUFFALO_PIPELINE_ID = "GQtUlcTmLJ61HZjrGEPC"
ROCHESTER_PIPELINE_ID = "qJNvqKWp8Xc7DaBr8QYc"
SYRACUSE_PIPELINE_ID = "etLURrEVxupngZZRlISG"
VIRTUAL_PIPELINE_ID = "r1b9pwgliYj7WyWBchTV"
TERRITORY_PIPELINE_IDS: tuple[str, ...] = (
    BUFFALO_PIPELINE_ID, ROCHESTER_PIPELINE_ID, SYRACUSE_PIPELINE_ID, VIRTUAL_PIPELINE_ID,
)
TERRITORY_PIPELINE_ID_SET = frozenset(TERRITORY_PIPELINE_IDS)
# Non-market pipelines excluded from the recap (named for tests/readability).
SWEEPER_PIPELINE_ID = "0VNxqmhbk7FDO64j2pKu"
REHASH_PIPELINE_ID = "vQ63K9v80I6SLIUZ0MPJ"
INBOUND_LEAD_LOCKER_PIPELINE_ID = "7nSEgeoBYXZiIS7x41Jy"
RECRUITING_PIPELINE_ID = "nH7N7Dno6fOexH2OPxkB"

NICKNAME_EQUIVALENTS = {
    "josh": "joshua",
    "joshua": "josh",
    "zach": "zachary",
    "zachary": "zach",
    "tom": "thomas",
    "thomas": "tom",
    "will": "william",
    "william": "will",
    "mike": "michael",
    "michael": "mike",
}


def compact_str(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def looks_like_identifier(value: Any) -> bool:
    text = compact_str(value)
    if not text or " " in text or len(text) < 12:
        return False
    return all(ch.isalnum() or ch in {"-", "_"} for ch in text)


def html_escape(value: Any) -> str:
    text = "" if value is None else str(value)
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def parse_date_ymd(value: str | None) -> tuple[int, int, int] | None:
    if not value:
        return None
    try:
        year, month, day = [int(part) for part in str(value).strip().split("-")]
        return year, month, day
    except Exception:
        return None


def parse_iso_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def as_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        return parse_iso_dt(value)
    return None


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
    email = compact_str(record.get("email"))
    if "@" in email:
        return email.split("@", 1)[0].replace(".", " ").replace("_", " ").title()
    return fallback


def normalize_disposition(value: Any) -> str:
    text = compact_str(value)
    if not text:
        return ""
    low = text.lower().replace("_", " ").replace("-", " ")
    while "  " in low:
        low = low.replace("  ", " ")
    if low == "nosit":
        low = "no sit"
    if low == "sit":
        return "Sit"
    if low == "no sit":
        return "No Sit"
    return text


def normalize_lead_source(value: Any) -> str:
    text = compact_str(value)
    if not text:
        return "none"
    low = text.lower()
    if low in {"crm ui", "hand", "none", "null", "n/a"}:
        return "none"
    if low == "virtual":
        return "Phones"
    if low == "selfgen":
        return SELF_GEN_LEAD_SOURCE
    labeled = inbound_source_label(text)
    if labeled:
        return labeled
    if low == "3pl/inbound":
        return "3PL/Inbound"
    if low == "phones":
        return "Phones"
    if low == "doors":
        return "Doors"
    if low == "3pl":
        return "3PL"
    if low == "self gen":
        return SELF_GEN_LEAD_SOURCE
    return text


def is_self_gen_lead_source(value: Any) -> bool:
    """True when a recap appointment already carries normalized Self Gen."""
    return compact_str(value) == SELF_GEN_LEAD_SOURCE


def count_self_gen_appointments(appointments: list[dict[str, Any]] | None) -> int:
    """Count Self Gen rows already on an owner card. No extra Firestore stream."""
    return sum(1 for row in (appointments or []) if is_self_gen_lead_source((row or {}).get("lead_source")))


def is_recap_appointment_pipeline(pipeline_id: Any) -> bool:
    """Rep Daily Recap counts only territory-pipeline appointments (86bc7a8zw / 86bc7ahnt)."""
    return compact_str(pipeline_id) in TERRITORY_PIPELINE_ID_SET


def marked_demo_local(
    opp: dict[str, Any],
    start_local: datetime,
    end_local_excl: datetime,
    *,
    now_utc: datetime | None = None,
) -> datetime | None:
    """ET time a marked Sit belongs on this recap day, or None.

    Demos are dispositionValue Sit. The day is frozen_sit_timestamp
    (earlier of appointmentOccurredAt and dispositionDate), the same
    first-write stamp Demo Rate uses. A later follow-up
    appointmentStartTime must not move the demo off the day it was marked.
    Stamps still in the future are ignored, matching Demo Rate.
    """
    if normalize_disposition(opp.get("dispositionValue")) != "Sit":
        return None
    frozen = frozen_sit_timestamp(opp.get("appointmentOccurredAt"), opp.get("dispositionDate"))
    if not frozen:
        return None
    now = now_utc or datetime.now(timezone.utc)
    if frozen > now:
        return None
    local = frozen.astimezone(TZ)
    if not (start_local <= local < end_local_excl):
        return None
    return local


def stream_opportunity_window(db: firestore.Client, field: str, start_utc: datetime, end_utc: datetime) -> list[Any]:
    """Bounded ghl_opportunities_v2 range scan. Empty list if the query fails.

    Used for appointmentOccurredAt and dispositionDate so a missing index
    cannot take down the appointmentStartTime recap. Do not full-stream.
    """
    try:
        return list(
            db.collection("ghl_opportunities_v2")
            .where(field, ">=", start_utc)
            .where(field, "<", end_utc)
            .stream()
        )
    except Exception:
        return []


def format_local_datetime(value: Any) -> str:
    dt = as_dt(value)
    if not dt:
        return ""
    return dt.astimezone(TZ).strftime("%Y-%m-%d %I:%M %p")


def time_only_local(value: Any) -> str:
    dt = as_dt(value)
    if not dt:
        return ""
    return dt.astimezone(TZ).strftime("%I:%M %p").lstrip("0")


def slugify_name(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", normalize_name_key(value))
    return text.strip("-") or "unknown"


def normalize_name_key(value: Any) -> str:
    text = compact_str(value).lower()
    text = text.replace(".", " ").replace(",", " ").replace("-", " ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = " ".join(text.split())
    return text


def nickname_aliases(name: str) -> set[str]:
    base = normalize_name_key(name)
    if not base:
        return set()
    aliases = {base}
    parts = base.split()
    if parts:
        first = parts[0]
        alt = NICKNAME_EQUIVALENTS.get(first)
        if alt:
            aliases.add(" ".join([alt] + parts[1:]))
    return aliases


def identity_name_keys(name: str, *, include_short_form: bool = True) -> set[str]:
    """Lookup keys for a person name, including an unambiguous first+last short form.

    Hyphenated last names normalize to extra tokens ("April Cornell-DeAngelis" ->
    "april cornell deangelis"). The short form "april cornell" is also generated
    so Raydar labels that drop the hyphenated suffix can join when unique.
    """
    base = normalize_name_key(name)
    if not base:
        return set()
    keys = set(nickname_aliases(name))
    if include_short_form:
        parts = base.split()
        if len(parts) >= 3:
            keys.add(" ".join(parts[:2]))
    return {key for key in keys if key}


def first_name_equivalent(left: str, right: str) -> bool:
    if not left or not right:
        return False
    if left == right:
        return True
    if NICKNAME_EQUIVALENTS.get(left) == right or NICKNAME_EQUIVALENTS.get(right) == left:
        return True
    # Allow small prefix-style variations such as "josh" -> "joshua".
    return (len(left) >= 3 and right.startswith(left)) or (len(right) >= 3 and left.startswith(right))


def fuzzy_name_match(left: str, right: str) -> bool:
    left_key = normalize_name_key(left)
    right_key = normalize_name_key(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    if left_key in nickname_aliases(right_key) or right_key in nickname_aliases(left_key):
        return True

    left_parts = left_key.split()
    right_parts = right_key.split()
    if not left_parts or not right_parts:
        return False

    # Strong fuzzy rule for person names: same last name + compatible first name.
    if left_parts[-1] == right_parts[-1] and first_name_equivalent(left_parts[0], right_parts[0]):
        return True

    # Hyphenated last names: "April Cornell" vs "April Cornell-DeAngelis".
    if first_name_equivalent(left_parts[0], right_parts[0]):
        left_rest = left_parts[1:]
        right_rest = right_parts[1:]
        if left_rest and right_rest and (
            left_rest == right_rest[: len(left_rest)] or right_rest == left_rest[: len(right_rest)]
        ):
            return True

    return False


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
            key
            for key in ("FIREBASE_SERVICE_ACCOUNT_JSON", "GCP_PROJECT_ID", "FIRESTORE_DATABASE_ID")
            if not os.environ.get(key)
        ]
        raise RuntimeError(f"Missing required env vars: {', '.join(missing)}")
    creds = service_account.Credentials.from_service_account_info(json.loads(creds_json))
    return _cycle_aware(firestore.Client(project=project_id, database=database_id, credentials=creds))


def get_powerline_db() -> firestore.Client:
    creds_json = os.environ.get("POWERLINE_FIREBASE_SERVICE_ACCOUNT_JSON")
    project_id = os.environ.get("POWERLINE_GCP_PROJECT_ID") or POWERLINE_DEFAULT_PROJECT_ID
    if not creds_json:
        raise RuntimeError("Missing POWERLINE_FIREBASE_SERVICE_ACCOUNT_JSON")
    creds = service_account.Credentials.from_service_account_info(json.loads(creds_json))
    return firestore.Client(project=project_id, credentials=creds)


def resolve_window(qs: dict[str, list[str]]) -> tuple[datetime, datetime, str]:
    date_q = compact_str((qs.get("date", [""])[0] or ""))
    start_q = compact_str((qs.get("start", [""])[0] or ""))
    end_q = compact_str((qs.get("end", [""])[0] or ""))

    if date_q:
        parts = parse_date_ymd(date_q)
        if not parts:
            raise ValueError("Invalid date; expected YYYY-MM-DD")
        start_local = datetime(parts[0], parts[1], parts[2], 0, 0, 0, tzinfo=TZ)
        return start_local, start_local + timedelta(days=1), date_q

    if start_q and end_q:
        sp = parse_date_ymd(start_q)
        ep = parse_date_ymd(end_q)
        if not (sp and ep):
            raise ValueError("Invalid start/end; expected YYYY-MM-DD")
        start_local = datetime(sp[0], sp[1], sp[2], 0, 0, 0, tzinfo=TZ)
        end_local_excl = datetime(ep[0], ep[1], ep[2], 0, 0, 0, tzinfo=TZ) + timedelta(days=1)
        return start_local, end_local_excl, start_local.strftime("%Y-%m-%d")

    now_local = datetime.now(TZ)
    default_day = now_local.date() - timedelta(days=1)
    start_local = datetime(default_day.year, default_day.month, default_day.day, 0, 0, 0, tzinfo=TZ)
    return start_local, start_local + timedelta(days=1), start_local.strftime("%Y-%m-%d")


def contact_custom_field(contact: dict[str, Any] | None, field_id: str) -> Any:
    if not isinstance(contact, dict):
        return None
    for cf in (contact.get("customFields") or []):
        if isinstance(cf, dict) and cf.get("id") == field_id:
            return cf.get("value")
    return None


def normalize_email(value: Any) -> str:
    text = compact_str(value).lower()
    return text if "@" in text else ""


def load_ghl_user_directory(db: firestore.Client) -> dict[str, dict[str, str]]:
    users: dict[str, dict[str, str]] = {}
    for snap in db.collection("ghl_users_v2").stream():
        row = snap.to_dict() or {}
        label = best_person_name(row)
        email = normalize_email(row.get("email") or row.get("emailAddress") or row.get("userEmail"))
        profile = {"name": label, "email": email}
        for key in {compact_str(row.get("id")), compact_str(row.get("userId")), compact_str(snap.id)}:
            if key:
                users[key] = profile
    return users


def user_name_lookup(db: firestore.Client) -> dict[str, str]:
    return {
        uid: row["name"]
        for uid, row in load_ghl_user_directory(db).items()
        if row.get("name")
    }


def load_raydar_user_directory(db: firestore.Client) -> tuple[dict[str, dict[str, str]], set[str]]:
    """Real Raydar users, plus ids of the App Review test setter from that same stream."""

    users: dict[str, dict[str, str]] = {}
    test_user_ids: set[str] = set()
    for snap in db.collection("raydar_users_v1").stream():
        row = snap.to_dict() or {}
        keys = user_record_keys(snap.id, row)
        if is_raydar_test_record(row, doc_id=snap.id):
            test_user_ids.update(keys)
            continue
        users[compact_str(snap.id)] = {
            "name": compact_str(row.get("name")) or snap.id,
            "email": normalize_email(row.get("email") or row.get("emailAddress") or row.get("userEmail")),
        }
    return users, test_user_ids


def pipeline_name_lookup(db: firestore.Client) -> tuple[dict[str, str], dict[str, str]]:
    pipeline_names: dict[str, str] = {}
    stage_names: dict[str, str] = {}
    for snap in db.collection("ghl_pipelines_v2").stream():
        row = snap.to_dict() or {}
        pid = compact_str(row.get("id") or snap.id)
        pname = compact_str(row.get("name"))
        if pid and pname:
            pipeline_names[pid] = pname
        for stage in row.get("stages") or []:
            sid = compact_str((stage or {}).get("id"))
            sname = compact_str((stage or {}).get("name"))
            if sid and sname:
                stage_names[sid] = sname
    return pipeline_names, stage_names


def resolve_owner_name(opp: dict[str, Any], owner_id: str, user_names: dict[str, str]) -> str:
    if not owner_id:
        return "Unassigned"
    override = OWNER_NAME_OVERRIDES.get(owner_id.lower())
    if override:
        return override
    if owner_id in user_names:
        return user_names[owner_id]
    for key in ("assignedToName", "assignedToUserName", "assignedUserName", "ownerName"):
        text = compact_str(opp.get(key))
        if text and not looks_like_identifier(text):
            return text
    assigned_user = opp.get("assignedToUser")
    if isinstance(assigned_user, dict):
        text = best_person_name(assigned_user)
        if text:
            return text
    return f"Unknown User ({owner_id[-6:]})"


def empty_setter_blocklist() -> dict[str, set[str]]:
    return {
        "ghl_user_ids": set(),
        "raydar_user_ids": set(),
        "name_keys": set(),
        "emails": set(),
    }


def register_setter_identity(
    blocklist: dict[str, set[str]],
    *,
    owner_id: str = "",
    raydar_id: str = "",
    label: str = "",
    email: str = "",
) -> None:
    owner_id = compact_str(owner_id)
    if owner_id:
        blocklist["ghl_user_ids"].add(owner_id)
        blocklist["ghl_user_ids"].add(owner_id.lower())
    raydar_id = compact_str(raydar_id)
    if raydar_id:
        blocklist["raydar_user_ids"].add(raydar_id)
    email_n = normalize_email(email)
    if email_n:
        blocklist["emails"].add(email_n)
    for key in identity_name_keys(label) | {normalize_name_key(label)}:
        if key:
            blocklist["name_keys"].add(key)


def setter_blocklist_from_names(names: list[str] | tuple[str, ...]) -> dict[str, set[str]]:
    """Test helper: block setter labels so GHL directory sweep will not promote them."""
    blocklist = empty_setter_blocklist()
    for name in names:
        register_setter_identity(blocklist, label=name)
    return blocklist


def setter_identity_blocked(
    blocklist: dict[str, set[str]] | None,
    *,
    owner_id: str = "",
    raydar_id: str = "",
    label: str = "",
    email: str = "",
) -> bool:
    if not blocklist:
        return False
    owner_id = compact_str(owner_id)
    if owner_id and (
        owner_id in blocklist.get("ghl_user_ids", set())
        or owner_id.lower() in blocklist.get("ghl_user_ids", set())
    ):
        return True
    raydar_id = compact_str(raydar_id)
    if raydar_id and raydar_id in blocklist.get("raydar_user_ids", set()):
        return True
    email_n = normalize_email(email)
    if email_n and email_n in blocklist.get("emails", set()):
        return True
    for key in identity_name_keys(label) | {normalize_name_key(label)}:
        if key and key in blocklist.get("name_keys", set()):
            return True
    return False


def _roster_rep_profile(
    row: dict[str, Any],
    snap_id: str,
    owner_id: str,
    user_names: dict[str, str],
) -> dict[str, str]:
    return {
        "owner_id": owner_id,
        "label": compact_str(row.get("display_name"))
        or user_names.get(owner_id)
        or compact_str(row.get("ghl_user_name"))
        or owner_id,
        "team": compact_str(row.get("team") or row.get("segment")),
        "person_key": compact_str(row.get("person_key") or snap_id),
        "raydar_user_id": compact_str(row.get("raydar_user_id")),
        "ghl_user_name": compact_str(row.get("ghl_user_name")) or user_names.get(owner_id, ""),
        "email": normalize_email(row.get("email") or row.get("ghl_email")),
    }


def load_roster_partitions(
    db: firestore.Client, user_names: dict[str, str]
) -> tuple[dict[str, dict[str, str]], dict[str, set[str]]]:
    """Sales-roster reps plus a setter blocklist from the same roster stream.

    Warehouse 2026-09-02 bootstrap (live chi settings_api): still 23 rows,
    9 rep / 14 setter. April Cornell-DeAngelis is in neither. Do not promote
    setters to owner rows. A person who is both (Rueben Hand) stays a rep.
    """
    reps: dict[str, dict[str, str]] = {}
    setters = empty_setter_blocklist()
    for snap in db.collection("roster_people_v1").stream():
        row = snap.to_dict() or {}
        role = compact_str(row.get("role")).lower()
        categories = [compact_str(item).lower() for item in (row.get("categories") or []) if compact_str(item)]
        owner_id = compact_str(row.get("ghl_user_id") or row.get("ghlUserId"))
        label = (
            compact_str(row.get("display_name"))
            or user_names.get(owner_id)
            or compact_str(row.get("ghl_user_name"))
            or owner_id
        )
        is_rep = role == "rep" or "rep" in categories
        is_setter = role == "setter" or "setter" in categories
        if is_setter:
            register_setter_identity(
                setters,
                owner_id=owner_id,
                raydar_id=compact_str(row.get("raydar_user_id")),
                label=label,
                email=row.get("email") or row.get("ghl_email"),
            )
        if not is_rep or not owner_id:
            continue
        reps[owner_id] = _roster_rep_profile(row, compact_str(snap.id), owner_id, user_names)
    return reps, setters


def load_rep_roster(db: firestore.Client, user_names: dict[str, str]) -> dict[str, dict[str, str]]:
    """Roster reps keyed by ghl_user_id. Setters stay out of this index."""
    reps, _ = load_roster_partitions(db, user_names)
    return reps


def owner_should_render(bucket: dict[str, Any], roster_ids: set[str]) -> bool:
    """Roster sales reps always render (zeros). Off-roster rows need activity."""
    owner_id = compact_str(bucket.get("owner_id"))
    if owner_id and owner_id in roster_ids:
        return True
    return int(bucket.get("work_total") or 0) > 0


def collect_owner_identities(
    rep_roster: dict[str, dict[str, str]],
    extra_labels: dict[str, str] | None = None,
    ghl_users: dict[str, dict[str, str]] | None = None,
    setter_blocklist: dict[str, set[str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Join targets: roster reps, on-page owners, and non-setter GHL users.

    The GHL directory sweep is opt-in via setter_blocklist. Without that
    list, indexing every ghl_users_v2 row dumps setters (William Breen,
    Allen Frazier, Steven Emerson) onto new owner cards. Warehouse 2026-09-02:
    those three are roster setters and also have ghl_users_v2 rows.
    """
    identities: dict[str, dict[str, Any]] = {}
    directory = ghl_users or {}

    def upsert(owner_id: str, label: str = "", **extra: Any) -> None:
        owner_id = compact_str(owner_id)
        if not owner_id:
            return
        profile = directory.get(owner_id) or {}
        current = identities.get(owner_id)
        incoming_label = compact_str(label) or compact_str(profile.get("name"))
        incoming_email = normalize_email(extra.get("email") or profile.get("email"))
        if current is None:
            identities[owner_id] = {
                "owner_id": owner_id,
                "label": incoming_label or owner_id,
                "team": compact_str(extra.get("team")),
                "person_key": compact_str(extra.get("person_key")),
                "raydar_user_id": compact_str(extra.get("raydar_user_id")),
                "ghl_user_name": compact_str(extra.get("ghl_user_name")) or compact_str(profile.get("name")),
                "email": incoming_email,
                "extra_names": set(),
            }
            current = identities[owner_id]
        elif incoming_label and incoming_label != current.get("label"):
            current.setdefault("extra_names", set()).add(incoming_label)
        extra_names = current.setdefault("extra_names", set())
        extra_incoming = extra.get("extra_names")
        if isinstance(extra_incoming, (set, list, tuple)):
            extra_names.update(compact_str(item) for item in extra_incoming if compact_str(item))
        for key in ("team", "person_key", "raydar_user_id", "ghl_user_name", "email"):
            value = compact_str(extra.get(key)) if key != "email" else incoming_email
            if value and not current.get(key):
                current[key] = value
        if incoming_label and (
            not current.get("label") or current.get("label") == owner_id or looks_like_identifier(current.get("label"))
        ):
            current["label"] = incoming_label

    for owner_id, row in rep_roster.items():
        extra = {key: value for key, value in row.items() if key not in {"owner_id", "label"}}
        upsert(owner_id, compact_str(row.get("label")), **extra)

    if extra_labels:
        for owner_id, label in extra_labels.items():
            upsert(owner_id, label)

    # Opt-in GHL sweep so an off-roster closer (April) is joinable on a
    # day with no appointments. Skip when setter_blocklist is omitted so
    # existing on-page-only callers do not promote every ghl_users_v2 row.
    if directory and setter_blocklist is not None:
        for owner_id, profile in directory.items():
            owner_id = compact_str(owner_id)
            if not owner_id or owner_id in identities or owner_id in rep_roster:
                continue
            label = compact_str((profile or {}).get("name"))
            email = normalize_email((profile or {}).get("email"))
            if setter_identity_blocked(
                setter_blocklist,
                owner_id=owner_id,
                label=label,
                email=email,
            ):
                continue
            upsert(owner_id, label, email=email)

    return identities


def build_raydar_to_owner(
    identities: dict[str, dict[str, Any]],
    raydar_users: dict[str, dict[str, str]],
) -> dict[str, str]:
    """Map Raydar actor ids onto existing owner identities.

    Prefer roster raydar_user_id, then unambiguous email match
    (raydar_users_v1.email == ghl_users_v2.email) when that GHL user
    already has an owner card. Warehouse: jLZoREmBADZmWjoUIiwdAf2BnsE3
    / april@happyslr.com / IJrbhufMjsmwdxf252sb.
    """
    mapping: dict[str, str] = {}
    email_to_owners: dict[str, set[str]] = defaultdict(set)
    for owner_id, row in identities.items():
        rid = compact_str(row.get("raydar_user_id"))
        if rid:
            mapping[rid] = owner_id
        email = normalize_email(row.get("email"))
        if email:
            email_to_owners[email].add(owner_id)

    for raydar_id, info in raydar_users.items():
        rid = compact_str(raydar_id)
        if not rid or rid in mapping:
            continue
        owners = email_to_owners.get(normalize_email((info or {}).get("email")), set())
        if len(owners) == 1:
            mapping[rid] = next(iter(owners))
    return mapping


def _identity_display_names(row: dict[str, Any]) -> set[str]:
    names = {
        compact_str(row.get("label")),
        compact_str(row.get("ghl_user_name")),
    }
    extra = row.get("extra_names")
    if isinstance(extra, (set, list, tuple)):
        names.update(compact_str(item) for item in extra)
    return {name for name in names if name and not looks_like_identifier(name)}


def build_owner_alias_index(identities: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Unique name keys -> owner_id.

    Full-name keys win over hyphenated short forms. "April Cornell" stays on
    the owner whose full label is April Cornell when a second owner is
    April Cornell-DeAngelis. A short form is used only when it is unambiguous.
    """
    full_claimed: dict[str, set[str]] = defaultdict(set)
    short_claimed: dict[str, set[str]] = defaultdict(set)
    for owner_id, row in identities.items():
        for name in _identity_display_names(row):
            full_keys = identity_name_keys(name, include_short_form=False)
            short_keys = identity_name_keys(name, include_short_form=True) - full_keys
            for alias in full_keys:
                full_claimed[alias].add(owner_id)
            for alias in short_keys:
                short_claimed[alias].add(owner_id)

    aliases: dict[str, str] = {}
    for alias, owner_ids in full_claimed.items():
        if len(owner_ids) == 1:
            aliases[alias] = next(iter(owner_ids))
    for alias, owner_ids in short_claimed.items():
        if alias in full_claimed:
            continue
        if len(owner_ids) == 1:
            aliases[alias] = next(iter(owner_ids))
    return aliases


def get_contact(db: firestore.Client, cache: dict[str, dict[str, Any]], contact_id: str) -> dict[str, Any] | None:
    cid = compact_str(contact_id)
    if not cid:
        return None
    if cid in cache:
        return cache[cid]
    snap = db.collection("ghl_contacts_v2").document(cid).get()
    if snap.exists:
        cache[cid] = snap.to_dict() or {}
        return cache[cid]
    docs = list(db.collection("ghl_contacts_v2").where("id", "==", cid).limit(1).stream())
    cache[cid] = (docs[0].to_dict() or {}) if docs else {}
    return cache[cid] or None


def outcome_class(outcome: str) -> str:
    low = outcome.lower()
    if low == "sit":
        return "good"
    if low == "no sit":
        return "warn"
    return "pending"


def outcome_label(outcome: str) -> str:
    if outcome == "Sit":
        return "Demo"
    if outcome == "No Sit":
        return "No demo"
    return outcome


def map_powerline_agent_to_owner(label: str, alias_index: dict[str, str]) -> str | None:
    key = normalize_name_key(label)
    if not key:
        return None
    if key in alias_index:
        return alias_index[key]
    for alias in nickname_aliases(label):
        if alias in alias_index:
            return alias_index[alias]
    return None


def map_label_to_owner_fuzzy(
    label: str,
    alias_index: dict[str, str],
    identities: dict[str, dict[str, Any]],
) -> str | None:
    owner_key = map_powerline_agent_to_owner(label, alias_index)
    if owner_key:
        return owner_key

    matches: list[str] = []
    for owner_id, row in identities.items():
        candidates = {
            compact_str(row.get("label")),
            compact_str(row.get("ghl_user_name")),
        }
        extra = row.get("extra_names")
        if isinstance(extra, (set, list, tuple)):
            candidates.update(compact_str(item) for item in extra)
        if any(fuzzy_name_match(label, candidate) for candidate in candidates if candidate):
            if owner_id not in matches:
                matches.append(owner_id)
    if len(matches) == 1:
        return matches[0]
    return None


def build_payload(start_local: datetime, end_local_excl: datetime) -> dict[str, Any]:
    db = get_db()
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local_excl.astimezone(timezone.utc)

    ghl_users = load_ghl_user_directory(db)
    user_names = {uid: row["name"] for uid, row in ghl_users.items() if row.get("name")}
    pipeline_names, stage_names = pipeline_name_lookup(db)
    rep_roster, setter_blocklist = load_roster_partitions(db, user_names)
    identities = collect_owner_identities(
        rep_roster,
        ghl_users=ghl_users,
        setter_blocklist=setter_blocklist,
    )

    owner_buckets: dict[str, dict[str, Any]] = {}
    contact_cache: dict[str, dict[str, Any]] = {}
    unmapped_powerline = Counter()
    unmapped_raydar = Counter()
    excluded_pipeline_counts = Counter()

    def ensure_owner_bucket(owner_id: str, label: str) -> dict[str, Any]:
        bucket = owner_buckets.get(owner_id)
        if bucket:
            return bucket
        roster_row = identities.get(owner_id) or rep_roster.get(owner_id, {})
        bucket = {
            "owner_id": owner_id,
            "owner_label": label,
            "owner_slug": slugify_name(label),
            "team": compact_str(roster_row.get("team")) or "",
            "appointments": [],
            "appointment_total": 0,
            "self_gen_appointment_total": 0,
            "completed_total": 0,
            "sit_total": 0,
            "no_sit_total": 0,
            "pending_total": 0,
            "powerline_dials": 0,
            "powerline_results": Counter(),
            "doors_knocked": 0,
            "door_statuses": Counter(),
        }
        owner_buckets[owner_id] = bucket
        return bucket

    # Full sales roster first so zero-day reps still have an owner card.
    for owner_id, row in rep_roster.items():
        label = compact_str(row.get("label")) or user_names.get(owner_id) or owner_id
        if is_excluded_closer(user_id=owner_id, name=label):
            continue
        ensure_owner_bucket(owner_id, label)

    # GHL appointments by scheduled start, plus marked Sits whose frozen
    # timestamp falls on this ET day after the follow-up start moved.
    seen_opportunity_ids: set[str] = set()

    def remember_opportunity(opp: dict[str, Any], snap_id: str) -> None:
        for key in (compact_str(opp.get("id")), compact_str(snap_id)):
            if key:
                seen_opportunity_ids.add(key)

    def already_listed(opp: dict[str, Any], snap_id: str) -> bool:
        keys = {compact_str(opp.get("id")), compact_str(snap_id)}
        return any(key and key in seen_opportunity_ids for key in keys)

    def append_appointment(opp: dict[str, Any], snap_id: str, appt_dt: datetime, *, attribution: str) -> None:
        if is_non_funnel_pipeline(opp.get("pipelineId")):
            return
        pipeline_id = compact_str(opp.get("pipelineId"))
        raw_assigned = opp.get("assignedTo")
        owner_id = compact_str(raw_assigned)
        owner_label = resolve_owner_name(opp, owner_id, user_names) if owner_id else "Unassigned"
        if is_excluded_closer(user_id=assigned_user_id(raw_assigned) or owner_id, name=owner_label):
            return
        owner_key = owner_id or normalize_name_key(owner_label) or "unassigned"
        bucket = ensure_owner_bucket(owner_key, owner_label)

        contact = get_contact(db, contact_cache, compact_str(opp.get("contactId")))
        contact_name = ""
        if isinstance(opp.get("contact"), dict):
            contact_name = compact_str((opp.get("contact") or {}).get("name"))
        if not contact_name and isinstance(contact, dict):
            contact_name = compact_str(contact.get("contactName"))
        if not contact_name:
            contact_name = compact_str(opp.get("name"))

        setter_last = (
            compact_str(contact_custom_field(contact, SETTER_LAST_NAME_FIELD_ID))
            or compact_str(contact_custom_field(contact, SETTER_LAST_NAME_FALLBACK_FIELD_ID))
            or compact_str((contact or {}).get("setter"))
        )
        lead_source = normalize_lead_source(contact_custom_field(contact, LEAD_SOURCE_FIELD_ID) if contact else None)
        outcome = normalize_disposition(opp.get("dispositionValue")) or "No outcome logged"
        pipeline_name = pipeline_names.get(pipeline_id, pipeline_id or "Unknown")
        stage_name = stage_names.get(
            compact_str(opp.get("pipelineStageId") or opp.get("pipelineStageUId")),
            compact_str(opp.get("pipelineStageId") or opp.get("pipelineStageUId")) or "Unknown",
        )

        bucket["appointments"].append(
            {
                "time_local": time_only_local(appt_dt),
                "appointment_at": format_local_datetime(appt_dt),
                "contact_name": contact_name,
                "outcome": outcome,
                "outcome_class": outcome_class(outcome),
                "pipeline": pipeline_name,
                "stage": stage_name,
                "setter_last_name": setter_last or "—",
                "lead_source": lead_source,
                "opportunity_id": compact_str(opp.get("id") or snap_id),
                "attribution": attribution,
            }
        )
        bucket["appointment_total"] += 1
        if outcome == "Sit":
            bucket["completed_total"] += 1
            bucket["sit_total"] += 1
        elif outcome == "No Sit":
            bucket["completed_total"] += 1
            bucket["no_sit_total"] += 1
        else:
            bucket["pending_total"] += 1
        remember_opportunity(opp, snap_id)

    ghl_query = (
        db.collection("ghl_opportunities_v2")
        .where("appointmentStartTime", ">=", start_utc)
        .where("appointmentStartTime", "<", end_utc)
    )

    for snap in ghl_query.stream():
        opp = snap.to_dict() or {}
        if is_non_funnel_pipeline(opp.get("pipelineId")):
            continue
        appt_dt = as_dt(opp.get("appointmentStartTime"))
        if not appt_dt:
            continue
        pipeline_id = compact_str(opp.get("pipelineId"))
        if not is_recap_appointment_pipeline(pipeline_id):
            excluded_pipeline_counts[pipeline_names.get(pipeline_id, pipeline_id or "Unknown")] += 1
            remember_opportunity(opp, snap.id)
            continue
        append_appointment(opp, snap.id, appt_dt, attribution="appointment_start")

    now_utc = datetime.now(timezone.utc)
    extra_snaps: dict[str, Any] = {}
    for field in ("appointmentOccurredAt", "dispositionDate"):
        for snap in stream_opportunity_window(db, field, start_utc, end_utc):
            extra_snaps.setdefault(snap.id, snap)

    for snap in extra_snaps.values():
        opp = snap.to_dict() or {}
        if is_non_funnel_pipeline(opp.get("pipelineId")):
            continue
        if already_listed(opp, snap.id):
            continue
        pipeline_id = compact_str(opp.get("pipelineId"))
        if not is_recap_appointment_pipeline(pipeline_id):
            continue
        demo_local = marked_demo_local(opp, start_local, end_local_excl, now_utc=now_utc)
        if demo_local is None:
            continue
        append_appointment(opp, snap.id, demo_local, attribution="frozen_demo")

    # Register live owner-bucket labels so Powerline/Raydar join owners already
    # on the page (assignedTo / owner_label), plus non-setter GHL users
    # (April on a day with no appointments).
    identities = collect_owner_identities(
        rep_roster,
        extra_labels={owner_id: bucket["owner_label"] for owner_id, bucket in owner_buckets.items()},
        ghl_users=ghl_users,
        setter_blocklist=setter_blocklist,
    )
    alias_index = build_owner_alias_index(identities)
    raydar_users, test_user_ids = load_raydar_user_directory(db)
    raydar_to_owner = build_raydar_to_owner(identities, raydar_users)

    # Powerline calls by agent for the same ET window.
    powerline_available = True
    try:
        powerline_db = get_powerline_db()
        agent_labels: dict[str, str] = {}
        for snap in powerline_db.collection("powerline_agents").stream():
            row = snap.to_dict() or {}
            label = best_person_name(row, fallback="Unknown Agent")
            for key in {compact_str(row.get("id")), compact_str(row.get("userId")), compact_str(row.get("agentId")), compact_str(snap.id)}:
                if key:
                    agent_labels[key] = label

        for snap in powerline_db.collection("powerline_call_history").stream():
            row = snap.to_dict() or {}
            call_dt = parse_iso_dt(row.get("timestamp"))
            if not call_dt:
                continue
            call_local = call_dt.astimezone(TZ)
            if not (start_local <= call_local < end_local_excl):
                continue
            agent_id = compact_str(row.get("agentId"))
            agent_label = agent_labels.get(agent_id) or (f"Unknown Agent ({agent_id[-6:]})" if agent_id else "Unassigned")
            owner_key = map_label_to_owner_fuzzy(agent_label, alias_index, identities)
            if not owner_key:
                unmapped_powerline[agent_label] += 1
                continue
            bucket = ensure_owner_bucket(
                owner_key,
                identities.get(owner_key, {}).get("label") or user_names.get(owner_key) or agent_label,
            )
            result = compact_str(row.get("result")) or "unknown"
            bucket["powerline_dials"] += 1
            bucket["powerline_results"][result] += 1
    except Exception:
        powerline_available = False

    # Raydar door knocks: one per counted history event in the ET window.
    # Shade DQ and Has Solar do not count. The catalog is the name→id map only.
    dispositions: dict[str, dict[str, Any]] = {}
    for dsnap in db.collection("raydar_dispositions_v1").stream():
        drow = dsnap.to_dict() or {}
        dispositions[str(dsnap.id)] = {"name": str(drow.get("name") or dsnap.id)}
    start_ms = to_millis(start_utc)
    end_ms = to_millis(end_utc)
    seen_knocks: set[str] = set()
    # Counts-only knocks (fieldKnockEvents mirror). Empty or absent = no change.
    ledger = load_field_event_index(db, start_utc, end_utc, dispositions)
    streamed_lead_ids: set[str] = set()
    raydar_events: list[Any] = []
    for snap in raydar_lead_query(db.collection("raydar_leads_v1"), start_utc, end=end_utc).stream():
        row = snap.to_dict() or {}
        streamed_lead_ids.add(str(row.get("id") or snap.id))  # an excluded lead must not resurface as an orphan
        if is_excluded_raydar_record(row, doc_id=snap.id, test_user_ids=test_user_ids):
            continue
        lead = dict(row)
        if not lead.get("id"):
            lead["id"] = snap.id
        for event in knock_events(lead, dispositions, seen=seen_knocks, ledger=ledger):
            raydar_events.append(event)
    raydar_events.extend(orphan_ledger_events(ledger, streamed_lead_ids, seen_knocks, exclude_user_ids=test_user_ids))
    for event in raydar_events:
        if start_ms is not None and event.at < start_ms:
            continue
        if end_ms is not None and event.at >= end_ms:
            continue
        actor = compact_str(event.user_id)
        if not actor:
            unmapped_raydar["Unassigned"] += 1
            continue
        owner_key = raydar_to_owner.get(actor)
        actor_name = (raydar_users.get(actor) or {}).get("name") or actor
        if not owner_key:
            # Fallback name match only if the actor name resolves to a rep alias.
            owner_key = map_label_to_owner_fuzzy(actor_name, alias_index, identities)
        if not owner_key:
            unmapped_raydar[actor_name] += 1
            continue
        bucket = ensure_owner_bucket(
            owner_key,
            identities.get(owner_key, {}).get("label") or user_names.get(owner_key) or actor_name,
        )
        status = event.disposition_id or "unknown"
        bucket["doors_knocked"] += 1
        bucket["door_statuses"][status] += 1

    owners = []
    for bucket in owner_buckets.values():
        bucket["appointments"].sort(key=lambda item: item["appointment_at"])
        bucket["self_gen_appointment_total"] = count_self_gen_appointments(bucket["appointments"])
        bucket["powerline_results_top"] = [
            {"label": label, "count": count}
            for label, count in bucket["powerline_results"].most_common(5)
        ]
        bucket["door_statuses_top"] = [
            {"label": label, "count": count}
            for label, count in bucket["door_statuses"].most_common(5)
        ]
        bucket["work_total"] = bucket["appointment_total"] + bucket["powerline_dials"] + bucket["doors_knocked"]
        if is_excluded_closer(user_id=bucket.get("owner_id"), name=bucket.get("owner_label")):
            continue
        if owner_should_render(bucket, set(rep_roster)):
            owners.append(bucket)

    owners.sort(
        key=lambda item: (
            -int(item["work_total"]),
            -int(item["appointment_total"]),
            item["owner_label"].lower(),
        )
    )

    appointment_total = sum(int(item["appointment_total"]) for item in owners)
    self_gen_appointments_total = sum(int(item["self_gen_appointment_total"]) for item in owners)
    completed_total = sum(int(item["completed_total"]) for item in owners)
    powerline_total = sum(int(item["powerline_dials"]) for item in owners)
    raydar_total = sum(int(item["doors_knocked"]) for item in owners)

    return {
        "metric": "Rep Daily Recap",
        "timezone": "America/New_York",
        "window_start_local": start_local.isoformat(),
        "window_end_local_exclusive": end_local_excl.isoformat(),
        "date_label": start_local.strftime("%Y-%m-%d"),
        "summary": {
            "owners_with_activity": sum(1 for item in owners if int(item["work_total"]) > 0),
            "owners_total": len(owners),
            "appointments_total": appointment_total,
            "self_gen_appointments_total": self_gen_appointments_total,
            "completed_outcomes_total": completed_total,
            "pending_outcomes_total": appointment_total - completed_total,
            "powerline_dials_total": powerline_total,
            "doors_knocked_total": raydar_total,
            "work_total": appointment_total + powerline_total + raydar_total,
            "excluded_non_territory_appointments_total": sum(excluded_pipeline_counts.values()),
        },
        "owners": owners,
        "powerline_available": powerline_available,
        "unmapped_activity": {
            "powerline": [{"label": label, "count": count} for label, count in unmapped_powerline.most_common(10)],
            "raydar": [{"label": label, "count": count} for label, count in unmapped_raydar.most_common(10)],
        },
        "excluded_non_territory_appointments": [
            {"pipeline": pipeline, "count": count}
            for pipeline, count in excluded_pipeline_counts.most_common()
        ],
        "appointment_pipeline_scope": "territory",
        "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
        "contract": {
            "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
        },
        "debug": {
            "excluded_pipeline_ids": sorted(NON_FUNNEL_PIPELINE_IDS),
        },
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def render_stat(label: str, value: Any, sub: str) -> str:
    return f"""
      <div class="stat-card">
        <div class="stat-label">{html_escape(label)}</div>
        <div class="stat-value">{html_escape(value)}</div>
        <div class="stat-sub">{html_escape(sub)}</div>
      </div>
    """


def render_owner_card(owner: dict[str, Any]) -> str:
    summary_bits = []
    for row in owner.get("powerline_results_top", []):
        summary_bits.append(f"{row['label']}: {row['count']}")
    powerline_mix = " | ".join(summary_bits) if summary_bits else "No Powerline results"

    knock_bits = []
    for row in owner.get("door_statuses_top", []):
        knock_bits.append(f"{row['label']}: {row['count']}")
    knock_mix = " | ".join(knock_bits) if knock_bits else "No Raydar knock detail"

    appointments = owner.get("appointments") or []
    if appointments:
        appointment_rows = "".join(
            f"""
              <tr{" class='self-gen-row'" if is_self_gen_lead_source(row.get("lead_source")) else ""}>
                <td>{html_escape(row['time_local'])}</td>
                <td>{html_escape(row['contact_name'])}</td>
                <td><span class="outcome-pill {html_escape(row['outcome_class'])}">{html_escape(outcome_label(row['outcome']))}</span></td>
                <td>{html_escape(row['pipeline'])}</td>
                <td>{html_escape(row['stage'])}</td>
                <td>{html_escape(row['setter_last_name'])}</td>
                <td>{html_escape(row['lead_source'])}</td>
              </tr>
            """
            for row in appointments
        )
    else:
        appointment_rows = """
          <tr>
            <td colspan="7" class="empty-state">No GHL appointments in this window for this owner.</td>
          </tr>
        """

    team_label = f" · {owner['team'].title()}" if owner.get("team") else ""
    return f"""
      <section class="owner-card">
        <div class="owner-header">
          <div>
            <div class="owner-title">{html_escape(owner['owner_label'])}{html_escape(team_label)}</div>
            <div class="owner-sub">Worked total = appointments + Powerline dials + doors knocked</div>
          </div>
          <div class="owner-total">{html_escape(owner['work_total'])}</div>
        </div>
        <div class="owner-stats">
          <div class="mini-stat"><span>Appointments</span><strong>{html_escape(owner['appointment_total'])}</strong></div>
          <div class="mini-stat"><span>Self Gen</span><strong>{html_escape(owner.get('self_gen_appointment_total', 0))}</strong></div>
          <div class="mini-stat"><span>Completed</span><strong>{html_escape(owner['completed_total'])}</strong></div>
          <div class="mini-stat"><span>Demos</span><strong>{html_escape(owner['sit_total'])}</strong></div>
          <div class="mini-stat"><span>No demos</span><strong>{html_escape(owner['no_sit_total'])}</strong></div>
          <div class="mini-stat"><span>Pending</span><strong>{html_escape(owner['pending_total'])}</strong></div>
          <div class="mini-stat"><span>Powerline Dials</span><strong>{html_escape(owner['powerline_dials'])}</strong></div>
          <div class="mini-stat"><span>Doors Knocked</span><strong>{html_escape(owner['doors_knocked'])}</strong></div>
        </div>
        <div class="owner-grid">
          <div class="info-card">
            <div class="info-title">Powerline Result Mix</div>
            <div class="info-body">{html_escape(powerline_mix)}</div>
          </div>
          <div class="info-card">
            <div class="info-title">Door Knock Status Mix</div>
            <div class="info-body">{html_escape(knock_mix)}</div>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Appointment</th>
                <th>Outcome</th>
                <th>Pipeline</th>
                <th>Stage</th>
                <th>Setter</th>
                <th>Lead Source</th>
              </tr>
            </thead>
            <tbody>
              {appointment_rows}
            </tbody>
          </table>
        </div>
      </section>
    """


def render_html(payload: dict[str, Any], selected_date: str) -> str:
    nav_css = dashboard_nav_css()
    nav_html = render_dashboard_nav("rep_daily_recap")
    summary = payload["summary"]
    owner_cards = "".join(render_owner_card(owner) for owner in payload.get("owners") or [])
    if not owner_cards:
        owner_cards = '<section class="owner-card"><div class="empty-state">No owner activity in this window.</div></section>'

    unmapped_powerline = payload.get("unmapped_activity", {}).get("powerline") or []
    unmapped_raydar = payload.get("unmapped_activity", {}).get("raydar") or []
    unmapped_text = []
    if unmapped_powerline:
        unmapped_text.append(
            "Powerline unmatched: " + ", ".join(f"{row['label']} ({row['count']})" for row in unmapped_powerline[:6])
        )
    if unmapped_raydar:
        unmapped_text.append(
            "Raydar unmatched: " + ", ".join(f"{row['label']} ({row['count']})" for row in unmapped_raydar[:6])
        )
    unmapped_note = " | ".join(unmapped_text) if unmapped_text else "All mapped activity matched to an owner bucket."
    powerline_note = "Powerline live" if payload.get("powerline_available") else "Powerline unavailable in current environment"

    html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Happy Solar — Rep Daily Recap</title>
  <style>
    :root {{
      --bg:#f6f8fb;
      --card:#ffffff;
      --border:#e7ebf0;
      --text:#142033;
      --muted:#66758a;
      --muted2:#94a3b8;
      --pink:#ec4899;
      --pink2:#f472b6;
      --violet:#8b5cf6;
      --green:#10b981;
      --amber:#f59e0b;
      --red:#ef4444;
      --shadow:0 10px 30px rgba(15, 23, 42, 0.07);
    }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; background:
      radial-gradient(circle at top left, rgba(236,72,153,0.12), transparent 26%),
      radial-gradient(circle at top right, rgba(139,92,246,0.10), transparent 24%),
      linear-gradient(180deg, #ffffff 0%, var(--bg) 100%);
      color:var(--text); }}
    .wrap {{ max-width:1400px; margin:0 auto; padding:24px; }}
    .hero {{ padding:22px 24px; border-radius:22px; background:var(--card); border:1px solid var(--border); box-shadow:var(--shadow); }}
    .title {{ font-size:28px; font-weight:950; letter-spacing:-0.03em; }}
    .subtitle {{ margin-top:6px; color:var(--muted); font-size:14px; }}
    .pinkline {{ height:4px; width:220px; border-radius:999px; margin-top:12px; background:linear-gradient(90deg, var(--pink) 0%, var(--pink2) 55%, rgba(244,114,182,0) 100%); }}
__DASHBOARD_NAV_CSS__
    .filters {{ margin-top:16px; display:flex; gap:10px; flex-wrap:wrap; align-items:end; }}
    .filters label {{ display:block; font-size:12px; color:var(--muted); font-weight:900; margin-bottom:6px; text-transform:uppercase; letter-spacing:.05em; }}
    .filters input[type=date] {{ padding:10px 12px; border-radius:12px; border:1px solid var(--border); background:#fff; font-size:14px; font-weight:800; }}
    .btn {{ display:inline-flex; align-items:center; justify-content:center; border-radius:12px; padding:10px 14px; border:1px solid var(--border); background:#fff; color:#334155; font-size:13px; font-weight:900; text-decoration:none; cursor:pointer; }}
    .btn.primary {{ background:linear-gradient(90deg, #9d174d, #be185d); color:#fff; border:none; }}
    .grid {{ display:grid; grid-template-columns:repeat(4, minmax(0,1fr)); gap:14px; margin-top:16px; }}
    .stat-card {{ background:var(--card); border:1px solid var(--border); border-radius:18px; box-shadow:var(--shadow); padding:18px; min-height:120px; }}
    .stat-label {{ color:var(--muted); font-size:12px; font-weight:900; text-transform:uppercase; letter-spacing:.06em; }}
    .stat-value {{ margin-top:10px; font-size:40px; font-weight:950; line-height:1; }}
    .stat-sub {{ margin-top:10px; color:var(--muted); font-size:13px; }}
    .meta-note {{ margin-top:14px; background:#fff7fb; border:1px solid #f6d6e7; color:#7a3158; border-radius:16px; padding:14px 16px; font-size:13px; line-height:1.5; }}
    .owners {{ margin-top:18px; display:flex; flex-direction:column; gap:18px; }}
    .owner-card {{ background:var(--card); border:1px solid var(--border); border-radius:22px; box-shadow:var(--shadow); padding:20px; }}
    .owner-header {{ display:flex; justify-content:space-between; gap:16px; align-items:flex-start; }}
    .owner-title {{ font-size:22px; font-weight:950; letter-spacing:-0.02em; }}
    .owner-sub {{ margin-top:4px; color:var(--muted); font-size:13px; }}
    .owner-total {{ min-width:64px; text-align:center; font-size:40px; font-weight:950; line-height:1; color:#be185d; }}
    .owner-stats {{ display:grid; grid-template-columns:repeat(8, minmax(0,1fr)); gap:10px; margin-top:16px; }}
    .mini-stat {{ border:1px solid var(--border); border-radius:16px; background:#fbfcfe; padding:12px; }}
    .mini-stat span {{ display:block; color:var(--muted); font-size:11px; font-weight:900; text-transform:uppercase; letter-spacing:.05em; }}
    .mini-stat strong {{ display:block; margin-top:8px; font-size:24px; font-weight:950; }}
    .owner-grid {{ display:grid; grid-template-columns:1fr 1fr; gap:12px; margin-top:14px; }}
    .info-card {{ border:1px solid var(--border); border-radius:18px; padding:14px 16px; background:linear-gradient(180deg, rgba(236,72,153,0.05), rgba(255,255,255,0)); }}
    .info-title {{ color:#9d174d; font-size:12px; font-weight:900; text-transform:uppercase; letter-spacing:.06em; }}
    .info-body {{ margin-top:8px; color:#334155; font-size:14px; line-height:1.5; }}
    .table-wrap {{ margin-top:16px; overflow:auto; }}
    table {{ width:100%; border-collapse:collapse; min-width:880px; }}
    th, td {{ border-bottom:1px solid var(--border); padding:12px 10px; text-align:left; font-size:14px; }}
    th {{ color:var(--muted); font-size:12px; font-weight:900; text-transform:uppercase; letter-spacing:.06em; background:#fff8fc; }}
    td {{ font-weight:700; color:#162233; }}
    .outcome-pill {{ display:inline-flex; align-items:center; padding:6px 10px; border-radius:999px; font-size:12px; font-weight:900; }}
    .outcome-pill.good {{ background:rgba(16,185,129,0.12); color:#047857; }}
    .outcome-pill.warn {{ background:rgba(245,158,11,0.14); color:#b45309; }}
    .outcome-pill.pending {{ background:rgba(148,163,184,0.18); color:#475569; }}
    tr.self-gen-row td {{ background:rgba(236,72,153,0.06); }}
    .empty-state {{ color:var(--muted); text-align:center; padding:28px 12px; }}
    .footer-note {{ margin-top:18px; color:var(--muted); font-size:13px; line-height:1.5; }}
    @media (max-width: 1180px) {{
      .grid {{ grid-template-columns:repeat(2, minmax(0,1fr)); }}
      .owner-stats {{ grid-template-columns:repeat(4, minmax(0,1fr)); }}
    }}
    @media (max-width: 760px) {{
      .wrap {{ padding:14px; }}
      .grid {{ grid-template-columns:1fr; }}
      .owner-header {{ flex-direction:column; }}
      .owner-stats {{ grid-template-columns:repeat(2, minmax(0,1fr)); }}
      .owner-grid {{ grid-template-columns:1fr; }}
      .owner-total {{ text-align:left; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <section class="hero">
      <div class="title">Rep Daily Recap</div>
      <div class="subtitle">Previous-day rep activity grouped by GHL opportunity owner. Appointments come from GHL; extra work is layered in from Powerline dials and Raydar doors knocked.</div>
      <div class="pinkline"></div>
__DASHBOARD_NAV_HTML__
      <div class="filters">
        <div>
          <label>Date</label>
          <input id="dateInput" type="date" value="{html_escape(selected_date)}" />
        </div>
        <button class="btn primary" id="applyBtn">Apply</button>
        <button class="btn" id="yesterdayBtn">Yesterday</button>
      </div>
    </section>

    <section class="grid">
      {render_stat("Appointments", summary["appointments_total"], "Territory-pipeline (Buffalo/Rochester/Syracuse/Virtual) appointments scheduled in the selected ET day. Demos marked that day stay listed when the follow-up start moves.")}
      {render_stat("Completed Outcomes", summary["completed_outcomes_total"], "Appointments with a demo or no demo logged")}
      {render_stat("Powerline Dials", summary["powerline_dials_total"], powerline_note)}
      {render_stat("Doors Knocked", summary["doors_knocked_total"], "Raydar knocks attributed to mapped rep actors")}
    </section>

    <div class="meta-note">
      <strong>Worked total:</strong> {html_escape(summary["work_total"])} across {html_escape(summary["owners_with_activity"])} owners with activity
      ({html_escape(summary.get("owners_total", summary["owners_with_activity"]))} listed, including zero-day sales-roster reps).
      <br />
      <strong>Self Gen appointments:</strong> {html_escape(summary.get("self_gen_appointments_total", 0))}
      (contact lead source Self Gen on appointments scheduled that ET day).
      <br />
      Excluded non-territory appointments (Sweeper/Rehash/other): {html_escape(summary.get("excluded_non_territory_appointments_total", 0))}
      <br />
      <strong>Marked demos:</strong> a demo stays on the Eastern day it was marked
      (earlier of appointmentOccurredAt and dispositionDate), even when the follow-up appointment start is later moved.
      <br />
      {html_escape(unmapped_note)}
    </div>

    <section class="owners">
      {owner_cards}
    </section>
    <div class="footer-note">Self Gen = contact lead source Self Gen (hd5QqHEOVSsPom5bJ32P) on appointments scheduled that ET day.</div>
  </div>

  <script>
    (function() {{
      const dateInput = document.getElementById('dateInput');
      const applyBtn = document.getElementById('applyBtn');
      const yesterdayBtn = document.getElementById('yesterdayBtn');

      function nyYmd(date) {{
        const parts = new Intl.DateTimeFormat('en-CA', {{
          timeZone: 'America/New_York',
          year: 'numeric',
          month: '2-digit',
          day: '2-digit'
        }}).formatToParts(date);
        const map = Object.fromEntries(parts.map(p => [p.type, p.value]));
        return `${{map.year}}-${{map.month}}-${{map.day}}`;
      }}

      function ymdAddDays(ymd, delta) {{
        const [y, m, d] = ymd.split('-').map(Number);
        const dt = new Date(Date.UTC(y, m - 1, d));
        dt.setUTCDate(dt.getUTCDate() + delta);
        return `${{dt.getUTCFullYear()}}-${{String(dt.getUTCMonth() + 1).padStart(2, '0')}}-${{String(dt.getUTCDate()).padStart(2, '0')}}`;
      }}

      applyBtn.addEventListener('click', () => {{
        const value = String(dateInput.value || '').trim();
        if (!value) return;
        window.location.search = `?date=${{encodeURIComponent(value)}}`;
      }});

      yesterdayBtn.addEventListener('click', () => {{
        const today = nyYmd(new Date());
        const y = ymdAddDays(today, -1);
        window.location.search = `?date=${{encodeURIComponent(y)}}`;
      }});
    }})();
  </script>
</body>
</html>
"""
    return html.replace("__DASHBOARD_NAV_CSS__", nav_css).replace("__DASHBOARD_NAV_HTML__", nav_html)


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            start_local, end_local_excl, selected_date = resolve_window(qs)
            payload = build_payload(start_local, end_local_excl)

            response_format = (qs.get("format", ["html"])[0] or "html").lower()
            if response_format == "json":
                body = json.dumps(payload, default=str).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "public, s-maxage=300, stale-while-revalidate=1800")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = render_html(payload, selected_date).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "public, s-maxage=300, stale-while-revalidate=1800")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:
            body = json.dumps({"error": str(exc)}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
