# -*- coding: utf-8 -*-

"""Vercel Python function: /api/metrics/raydar_doors_knocked

Metric: Raydar — Dispositioned Leads (Doors Knocked)

Business rule (canonical):
- Each dispositionHistory entry is one knock for entry.userId at entry.timestamp.
- Shade DQ, Already Has Solar, and ownership states (claimed / unclaimed / …) do not count.
- Leads with an empty history fall back to one event from status/dispositionId + dispositionedAt.
- The lead read is dispositionedAt >= window start (no upper bound) so a later re-dispo cannot drop an earlier knock. Events are then filtered to the America/New_York window.
- Day grouping stays America/New_York. The Raydar app uses device-local Phoenix time; those day totals can differ near midnight.

Params:
- start=YYYY-MM-DD (optional; date-only, America/New_York)
- end=YYYY-MM-DD (optional; date-only, inclusive, America/New_York)
- period (optional) today|yesterday|7d|thiswk|lastwk|thismo|lastmo|all
- year (int) default current UTC year (used if no start/end/period)
- month (int) 1-12 default current UTC month (used if no start/end/period)
- format=json (optional)

Output:
- HTML QA page by default
- JSON if ?format=json

Extended outputs used by FMS Dashboard:
- breakdowns.knocks_by_claimed_by
- breakdowns.appointments_set_total / ..._by_claimed_by
- breakdowns.convos_total / ..._by_claimed_by
- breakdowns.time_on_doors_by_actor (first knock to last knock, per actor)
- time_on_doors (named rows for the Daily Dashboard)
- knocks_by_time (30-minute America/New_York buckets for the Daily Dashboard chart)
- top_knockers / top_appt_setters / top_convo_knockers

Convos definition (per Evan): dispositions that indicate we talked to homeowner.
Explicit exclusion: Shade DQ is NOT a convo.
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
from urllib.parse import parse_qs, urlparse

from google.cloud import firestore
from google.oauth2 import service_account

_API_DIR = Path(__file__).resolve().parent.parent
if str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))

from knock_count import (
    knock_events,
    load_field_event_index,
    orphan_ledger_events,
    raydar_lead_query,
    to_millis,
)
from query_result_cache import QueryCache, range_end_ymd, ttl_seconds
from raydar_test_data import (
    is_excluded_raydar_record,
    is_raydar_test_record,
    user_record_keys,
)
from time_on_doors import (
    knock_actor_id,
    knock_time_chart,
    observe_door_knock,
    time_on_doors_by_actor,
    time_on_doors_table,
)

_RAYDAR_CACHE = QueryCache()

# Convos: the latest disposition NAME (lowercased) says we talked to the homeowner.
# Not Solar / Used NYSERDA is a conversation, the same as Not Interested (BLD-21). The
# spelling variants cover the Raydar display name and hand-typed/legacy forms.
CONVO_DISPOSITION_NAMES = frozenset(
    {
        "appointment set",
        "call scheduling manager",
        "callback scheduled",
        "dq credit",
        "go back",
        "interested",
        "not interested",
        "not solar / used nyserda",
        "not solar/used nyserda",
        "not solar used nyserda",
        "renter",
        "sale!",
    }
)


@dataclass(frozen=True)
class MetricContract:
    metric_name: str = "Raydar — Doors Knocked"
    unit: str = "count"

    timezone: str = "America/New_York"  # MANDATORY

    leads_collection: str = "raydar_leads_v1"
    users_collection: str = "raydar_users_v1"
    dispositions_collection: str = "raydar_dispositions_v1"

    time_field: str = "dispositionedAt"  # Firestore Timestamp


def get_db() -> firestore.Client:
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
    return firestore.Client(project=project_id, database=database_id, credentials=creds)


def month_window(year: int, month: int, tz_name: str) -> tuple[datetime, datetime, str, str]:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    start_local = datetime(year, month, 1, 0, 0, 0, tzinfo=tz)
    if month == 12:
        end_local = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=tz)
    else:
        end_local = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=tz)

    return start_local, end_local, start_local.isoformat(), end_local.isoformat()


def period_window(period: str, tz_name: str) -> tuple[datetime, datetime, str, str, str]:
    """Return (start_local, end_local, start_iso, end_iso, label).

    Period values (Raydar-style): today, yesterday, 7d, thiswk, lastwk, thismo, lastmo, all
    All boundaries computed in America/New_York.
    """

    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    p = (period or "").strip().lower()

    def start_of_day(d: datetime) -> datetime:
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)

    if p == "today":
        start = start_of_day(now)
        end = now
        label = "Today"
    elif p == "yesterday":
        y = now - timedelta(days=1)
        start = start_of_day(y)
        end = start_of_day(now)
        label = "Yesterday"
    elif p in ("7d", "7days", "7_days", "7 days"):
        start = now - timedelta(days=7)
        end = now
        label = "7 Days"
    elif p == "thiswk":
        start = start_of_day(now) - timedelta(days=now.weekday())
        end = now
        label = "This Wk"
    elif p == "lastwk":
        this_start = start_of_day(now) - timedelta(days=now.weekday())
        start = this_start - timedelta(days=7)
        end = this_start
        label = "Last Wk"
    elif p == "thismo":
        start = datetime(now.year, now.month, 1, 0, 0, 0, tzinfo=tz)
        end = now
        label = "This Mo"
    elif p == "lastmo":
        if now.month == 1:
            y, m = now.year - 1, 12
        else:
            y, m = now.year, now.month - 1
        start = datetime(y, m, 1, 0, 0, 0, tzinfo=tz)
        end = datetime(now.year, now.month, 1, 0, 0, 0, tzinfo=tz)
        label = "Last Mo"
    elif p == "all":
        start = datetime(1970, 1, 1, 0, 0, 0, tzinfo=tz)
        end = now
        label = "All"
    else:
        raise ValueError(f"Unsupported period: {period}")

    return start, end, start.isoformat(), end.isoformat(), label


def parse_int(qs: dict[str, list[str]], key: str, default: int) -> int:
    try:
        return int(qs.get(key, [str(default)])[0])
    except Exception:
        return default


def parse_date_ymd(s: str | None) -> tuple[int, int, int] | None:
    if not s or not isinstance(s, str):
        return None
    t = s.strip()
    try:
        parts = t.split("-")
        if len(parts) != 3:
            return None
        y, m, d = (int(parts[0]), int(parts[1]), int(parts[2]))
        if y < 2000 or m < 1 or m > 12 or d < 1 or d > 31:
            return None
        return y, m, d
    except Exception:
        return None


def date_range_window(start_ymd: str, end_ymd: str, tz_name: str) -> tuple[datetime, datetime, str, str, str]:
    """Date-only range in tz, end date inclusive (full day).

    Returns (start_local, end_local_exclusive, start_iso, end_iso, label).
    """

    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    sp = parse_date_ymd(start_ymd)
    ep = parse_date_ymd(end_ymd)
    if not (sp and ep):
        raise ValueError("Invalid start/end date; expected YYYY-MM-DD")

    sy, sm, sd = sp
    ey, em, ed = ep

    start_local = datetime(sy, sm, sd, 0, 0, 0, tzinfo=tz)
    end_local_inclusive = datetime(ey, em, ed, 0, 0, 0, tzinfo=tz)
    end_local_exclusive = end_local_inclusive + timedelta(days=1)

    label = f"{start_ymd} → {end_ymd}"
    return start_local, end_local_exclusive, start_local.isoformat(), end_local_exclusive.isoformat(), label


def user_name_map(db: firestore.Client) -> tuple[dict[str, str], set[str]]:
    """Map Raydar user ids to display names, and collect App Review test user ids.

    Raydar leads often reference users via `dispositionHistory[0].userId`, which may not match
    the Firestore document id. So we index by:
    - doc id
    - d.id
    - d.userId

    Test users stay out of the name map. Their ids still come back so knocks they
    logged can be dropped from the same user stream.
    """

    out: dict[str, str] = {}
    test_user_ids: set[str] = set()
    for snap in db.collection(MetricContract.users_collection).stream():
        d = snap.to_dict() or {}
        keys = user_record_keys(snap.id, d)
        if is_raydar_test_record(d, doc_id=snap.id):
            test_user_ids.update(keys)
            continue
        name = str(d.get("name") or d.get("fullName") or d.get("displayName") or snap.id).strip()
        for key in keys:
            out[key] = name

    return out, test_user_ids


def disposition_map(db: firestore.Client) -> dict[str, dict[str, Any]]:
    """Map disposition id -> {name, countsAsDoorKnock}."""

    out: dict[str, dict[str, Any]] = {}
    for snap in db.collection(MetricContract.dispositions_collection).stream():
        d = snap.to_dict() or {}
        out[str(snap.id)] = {
            "name": str(d.get("name") or snap.id),
            "countsAsDoorKnock": bool(d.get("countsAsDoorKnock") is True),
        }
    return out


def resolve_adjustment_month_key(
    year: int,
    month: int,
    period: str | None,
    start: str | None,
    end: str | None,
    start_local: datetime,
    end_local: datetime,
) -> str | None:
    period_norm = (period or "").strip().lower()

    if period_norm in {"thismo", "lastmo"}:
        return f"{start_local.year:04d}-{start_local.month:02d}"

    if not period and not start and not end:
        return f"{year:04d}-{month:02d}"

    if start and end and start_local.day == 1 and end_local.day == 1:
        if start_local.month == 12:
            next_month_start = datetime(start_local.year + 1, 1, 1, 0, 0, 0, tzinfo=start_local.tzinfo)
        else:
            next_month_start = datetime(start_local.year, start_local.month + 1, 1, 0, 0, 0, tzinfo=start_local.tzinfo)
        if end_local == next_month_start:
            return f"{start_local.year:04d}-{start_local.month:02d}"

    return None


def load_knock_adjustments(month_key: str | None) -> tuple[dict[str, int], str | None]:
    if not month_key:
        return {}, None

    path = Path(__file__).resolve().parents[1] / "data" / "raydar_knock_adjustments.json"
    if not path.exists():
        return {}, str(path)

    try:
        raw = json.loads(path.read_text())
    except Exception:
        return {}, str(path)

    month_doc = ((raw or {}).get("months") or {}).get(month_key) or {}
    adjustments = month_doc.get("knocks_by_actor") or {}

    out: dict[str, int] = {}
    for uid, delta in adjustments.items():
        try:
            out[str(uid)] = int(delta)
        except Exception:
            continue

    return out, str(path)


def build_payload(
    db: firestore.Client,
    year: int,
    month: int,
    period: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> dict:
    from zoneinfo import ZoneInfo

    if start and end:
        start_local, end_local, start_iso, end_iso, period_label = date_range_window(start, end, MetricContract.timezone)
        period = None
    elif period:
        start_local, end_local, start_iso, end_iso, period_label = period_window(period, MetricContract.timezone)
    else:
        start_local, end_local, start_iso, end_iso = month_window(year, month, MetricContract.timezone)
        period_label = "Month"

    start_utc = start_local.astimezone(ZoneInfo("UTC"))
    end_utc = end_local.astimezone(ZoneInfo("UTC"))

    # dispositionedAt >= start and < end + 45 days. A later re-dispo inside
    # that lookahead still holds the in-window knocks.
    q = raydar_lead_query(
        db.collection(MetricContract.leads_collection),
        start_utc,
        end=end_utc,
        order=True,
    )
    start_ms = to_millis(start_utc)
    end_ms = to_millis(end_utc)
    seen_knocks: set[str] = set()

    users, test_user_ids = user_name_map(db)

    by_actor: dict[str, int] = {}
    by_claimed: dict[str, int] = {}
    by_assigned: dict[str, int] = {}
    # Counted knocks only. Month knock adjustments change knocks_by_actor and
    # do not invent first/last timestamps or half-hour chart points.
    door_spans: dict[str, dict[str, Any]] = {}
    door_knock_times: list[tuple[str, datetime]] = []

    streamed = 0
    dispo = disposition_map(db)

    appt_name = "appointment set"
    convo_allow = CONVO_DISPOSITION_NAMES

    appts_total = 0
    appts_by_claimed: dict[str, int] = {}

    convos_total = 0
    convos_by_claimed: dict[str, int] = {}

    # Counts-only knocks (fieldKnockEvents mirror). Empty or absent = no change.
    ledger = load_field_event_index(db, start_utc, end_utc, dispo)
    streamed_lead_ids: set[str] = set()

    for snap in q.stream():
        d = snap.to_dict() or {}
        streamed_lead_ids.add(str(d.get("id") or snap.id))  # an excluded lead must not resurface as an orphan
        if is_excluded_raydar_record(d, doc_id=snap.id, test_user_ids=test_user_ids):
            continue
        streamed += 1
        cb = d.get("claimedBy")
        at = d.get("assignedTo")

        # Appointments and convos stay on the latest disposition. They are not
        # knock totals. Only count them when that latest stamp is inside the
        # window, because the lead read now extends past the window.
        latest_ms = to_millis(d.get(MetricContract.time_field))
        latest_in_window = (
            latest_ms is not None
            and start_ms is not None
            and end_ms is not None
            and start_ms <= latest_ms < end_ms
        )
        actor = knock_actor_id(d)
        dispo_key = d.get("dispositionId")
        if dispo_key in (None, ""):
            dispo_key = d.get("status")
        dispo_rec = dispo.get(str(dispo_key), {}) if dispo_key not in (None, "") else {}
        dispo_name = str(dispo_rec.get("name") or "")
        dispo_low = dispo_name.strip().lower() if isinstance(dispo_name, str) else ""

        if latest_in_window and dispo_low in convo_allow:
            convos_total += 1
            if actor not in (None, ""):
                k = str(actor)
                convos_by_claimed[k] = convos_by_claimed.get(k, 0) + 1

        if latest_in_window and dispo_low == appt_name:
            appts_total += 1
            if actor not in (None, ""):
                k = str(actor)
                appts_by_claimed[k] = appts_by_claimed.get(k, 0) + 1

        lead = dict(d)
        if not lead.get("id"):
            lead["id"] = snap.id
        for event in knock_events(lead, dispo, seen=seen_knocks, ledger=ledger):
            if start_ms is not None and event.at < start_ms:
                continue
            if end_ms is not None and event.at >= end_ms:
                continue
            k = event.user_id
            by_actor[k] = by_actor.get(k, 0) + 1
            moment = datetime.fromtimestamp(event.at / 1000, tz=timezone.utc)
            observe_door_knock(door_spans, k, moment)
            door_knock_times.append((k, moment))
            # Debug breakdowns. One increment per counted knock, on the lead's
            # current owner fields. The knock total itself is by_actor.
            if cb not in (None, ""):
                claimed_key = str(cb)
                by_claimed[claimed_key] = by_claimed.get(claimed_key, 0) + 1
            if at not in (None, ""):
                assigned_key = str(at)
                by_assigned[assigned_key] = by_assigned.get(assigned_key, 0) + 1

    # Counts-only events on leads the lead query did not return (a refused pin
    # keeps its old dispositionedAt). No lead document, so no claimed/assigned
    # debug breakdown for these; the knock total and the rep are the event's own.
    for event in orphan_ledger_events(ledger, streamed_lead_ids, seen_knocks, exclude_user_ids=test_user_ids):
        if start_ms is not None and event.at < start_ms:
            continue
        if end_ms is not None and event.at >= end_ms:
            continue
        k = event.user_id
        by_actor[k] = by_actor.get(k, 0) + 1
        moment = datetime.fromtimestamp(event.at / 1000, tz=timezone.utc)
        observe_door_knock(door_spans, k, moment)
        door_knock_times.append((k, moment))

    adjustment_month_key = resolve_adjustment_month_key(year, month, period, start, end, start_local, end_local)
    manual_knock_adjustments, adjustment_source = load_knock_adjustments(adjustment_month_key)
    applied_adjustments: dict[str, int] = {}
    for uid, delta in manual_knock_adjustments.items():
        if delta == 0 or uid in test_user_ids:
            continue
        by_actor[uid] = int(by_actor.get(uid, 0)) + int(delta)
        applied_adjustments[uid] = int(delta)

    result = sum(int(v) for v in by_actor.values())
    count_method = "SUM(history knock events in window)" + (
        " + manual_month_adjustments" if applied_adjustments else ""
    )
    time_by_actor = time_on_doors_by_actor(door_spans)

    docs = list(q.limit(25).stream())

    sample_rows: list[dict[str, Any]] = []
    for snap in docs:
        dd = snap.to_dict() or {}
        if is_excluded_raydar_record(dd, doc_id=snap.id, test_user_ids=test_user_ids):
            continue
        ts = dd.get(MetricContract.time_field)
        ts_ms = to_millis(ts)
        if ts_ms is None or start_ms is None or end_ms is None or not (start_ms <= ts_ms < end_ms):
            continue
        ts_iso = ts.isoformat() if hasattr(ts, "isoformat") else None
        claimed_by = dd.get("claimedBy")
        assigned_to = dd.get("assignedTo")

        actor2 = None
        try:
            hist0 = (dd.get("dispositionHistory") or [None])[0]
            if isinstance(hist0, dict):
                actor2 = hist0.get("userId")
        except Exception:
            actor2 = None
        if actor2 in (None, ""):
            actor2 = claimed_by

        sample_rows.append(
            {
                "leadId": snap.id,
                "dispositionedAt": ts_iso,
                "actor": actor2,
                "actorName": users.get(str(actor2), actor2),
                "claimedBy": claimed_by,
                "claimedByName": users.get(str(claimed_by), claimed_by),
                "assignedTo": assigned_to,
                "assignedToName": users.get(str(assigned_to), assigned_to),
                "city": dd.get("city"),
                "state": dd.get("state"),
                "zip": dd.get("zip"),
                "status": dd.get("status"),
            }
        )

    return {
        "metric": MetricContract.metric_name,
        "unit": MetricContract.unit,
        "year": year,
        "month": month,
        "period": period or None,
        "start": start or None,
        "end": end or None,
        "period_label": period_label,
        "timezone": MetricContract.timezone,
        "window_start_local": start_iso,
        "window_end_local": end_iso,
        "result": int(result),
        "count_method": count_method,
        "contract": {
            "collection": MetricContract.leads_collection,
            "time_field": f"{MetricContract.leads_collection}.{MetricContract.time_field} (Timestamp)",
            "inclusion": "dispositionedAt >= window start and < window end + 45 days; each counted dispositionHistory event whose timestamp is inside the window. Same rep, lead, and disposition within 120 seconds is one knock.",
            "time_on_doors": "last counted knock event minus first counted knock event, per actor",
            "knocks_by_time": "counted knock events in 30-minute America/New_York buckets from the earliest knock to the latest knock. Each bucket is that half hour only, not a running total.",
            "timezone_note": "Days are America/New_York. The Raydar app buckets in device-local Phoenix time.",
        },
        "adjustments": {
            "month_key": adjustment_month_key,
            "source": adjustment_source,
            "knocks_by_actor": applied_adjustments,
        },
        "breakdowns": {
            "knocks_by_actor": by_actor,
            "knocks_by_claimed_by": by_claimed,
            "knocks_by_assigned_to": by_assigned,
            "appointments_set_total": appts_total,
            "appointments_set_by_actor": appts_by_claimed,
            "convos_total": convos_total,
            "convos_by_actor": convos_by_claimed,
            "time_on_doors_by_actor": time_by_actor,
        },
        "time_on_doors": time_on_doors_table(time_by_actor, users),
        "knocks_by_time": knock_time_chart(door_knock_times, users),
        "users": users,
        "top_knockers": [            {"userId": uid, "name": users.get(uid, uid), "knocks": cnt}
            for uid, cnt in sorted(by_actor.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        ],
        "top_convo_knockers": [
            {"userId": uid, "name": users.get(uid, uid), "convos": cnt}
            for uid, cnt in sorted(convos_by_claimed.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        ],
        "top_appt_setters": [
            {"userId": uid, "name": users.get(uid, uid), "appointments": cnt}
            for uid, cnt in sorted(appts_by_claimed.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        ],
        "sample_rows": sample_rows,
    }


def html_page(payload: dict) -> str:
    def esc(x: Any) -> str:
        return (
            str(x)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    rows = payload.get("sample_rows") or []
    table_rows = "".join(
        f"<tr><td>{esc(r.get('leadId'))}</td><td>{esc(r.get('dispositionedAt'))}</td><td>{esc(r.get('actorName'))}</td><td>{esc(r.get('claimedByName'))}</td><td>{esc(r.get('assignedToName'))}</td><td>{esc(r.get('city'))}</td><td>{esc(r.get('state'))}</td><td>{esc(r.get('zip'))}</td></tr>"
        for r in rows
    )

    return f"""<!doctype html>
<html>
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>QA — Raydar Doors Knocked</title>
  <style>
    body {{ font-family: ui-sans-serif, system-ui, -apple-system; margin: 0; background:#0b1220; color:#e5e7eb; }}
    .wrap {{ max-width: 1200px; margin: 0 auto; padding: 18px; }}
    .title {{ font-size: 20px; font-weight: 950; }}
    .sub {{ color:#9ca3af; margin-top:4px; }}
    .grid {{ display:grid; grid-template-columns: repeat(12, 1fr); gap: 12px; margin-top: 14px; }}
    .card {{ grid-column: span 4; background:#0f172a; border:1px solid rgba(255,255,255,0.06); border-radius: 14px; padding: 14px; }}
    .wide {{ grid-column: span 12; }}
    .label {{ color:#9ca3af; font-size: 12px; font-weight: 900; }}
    .kpi {{ font-size: 42px; font-weight: 950; margin-top: 6px; }}
    .meta {{ color:#9ca3af; font-size: 12px; margin-top: 6px; }}
    code {{ background:#0b1020; padding:2px 6px; border-radius: 8px; }}
    table {{ width:100%; border-collapse: collapse; margin-top: 10px; }}
    th, td {{ border-bottom: 1px solid rgba(255,255,255,0.06); padding: 8px 10px; font-size: 12px; text-align:left; }}
    th {{ color:#9ca3af; font-weight: 900; }}
  </style>
</head>
<body>
  <div class=\"wrap\">
    <div class=\"title\">QA — Raydar Doors Knocked</div>
    <div class=\"sub\">Window: {esc(payload.get('window_start_local'))} → {esc(payload.get('window_end_local'))} ({esc(payload.get('timezone'))})</div>

    <div class=\"grid\">
      <div class=\"card\">
        <div class=\"label\">Result</div>
        <div class=\"kpi\">{esc(payload.get('result'))}</div>
        <div class=\"meta\">History knock events whose timestamp is in the window. Shade DQ and Has Solar do not count.</div>
        <div class=\"meta\"><a style=\"color:#93c5fd\" href=\"?format=json&year={esc(payload.get('year'))}&month={esc(payload.get('month'))}\">?format=json</a></div>
      </div>

      <div class=\"card\">
        <div class=\"label\">Count method</div>
        <div class=\"kpi\" style=\"font-size:18px\">{esc(payload.get('count_method'))}</div>
        <div class=\"meta\">Uses Firestore count aggregation when available</div>
      </div>

      <div class=\"card\">
        <div class=\"label\">Contract</div>
        <div class=\"meta\"><code>{esc((payload.get('contract') or {}).get('collection'))}</code></div>
        <div class=\"meta\"><code>{esc((payload.get('contract') or {}).get('time_field'))}</code></div>
      </div>

      <div class=\"card wide\">
        <div class=\"label\">Sample rows (first 25)</div>
        <table>
          <thead>
            <tr>
              <th>leadId</th>
              <th>dispositionedAt</th>
              <th>actor</th>
              <th>claimedBy</th>
              <th>assignedTo</th>
              <th>city</th>
              <th>state</th>
              <th>zip</th>
            </tr>
          </thead>
          <tbody>
            {table_rows}
          </tbody>
        </table>
      </div>
    </div>
  </div>
</body>
</html>"""


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        qs = parse_qs(urlparse(self.path).query)
        now = datetime.utcnow()

        year = parse_int(qs, "year", now.year)
        month = parse_int(qs, "month", now.month)
        period = (qs.get("period", [""])[0] or "").strip() or None
        start = (qs.get("start", [""])[0] or "").strip() or None
        end = (qs.get("end", [""])[0] or "").strip() or None
        fmt = (qs.get("format", [""])[0] or "").lower()

        try:
            cache_key = f"year={year}&month={month}&period={period or ''}&start={start or ''}&end={end or ''}"
            payload = _RAYDAR_CACHE.get(cache_key)
            cache_hit = payload is not None
            if payload is None:
                db = get_db()
                payload = build_payload(db, year, month, period, start, end)
                end_ymd = range_end_ymd(start=start, end=end, year=year, month=month, period=period)
                _RAYDAR_CACHE.put(cache_key, payload, ttl_seconds(end_ymd))

            if fmt == "json":
                body = json.dumps(payload, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("X-Query-Cache", "hit" if cache_hit else "miss")
                self.send_header("Cache-Control", "public, s-maxage=600, stale-while-revalidate=3600")
                self.end_headers()
                self.wfile.write(body)
                return

            body = html_page(payload).encode("utf-8")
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
