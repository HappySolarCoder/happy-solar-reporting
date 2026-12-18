# -*- coding: utf-8 -*-

"""Vercel Python function: /api/metrics/sales_list

JSON grain for the Sales List dashboard (Essential / Momentum / 3rd Roc / All).
Reuses compute_essential_sales → compute_sales. Does not invent a new sales grain,
does not change locked stage IDs or the Sold Date field, and does not write to GHL.

Dashboard overlays (notes, email, phone, WC, ASI Tyler) live in Firestore
named DB happy-solar, collection sales_list_notes_v1, keyed by contactId.
Welcome call attempts are appended on that same document as welcomeCalls
so the list load stays one batched read. GHL Appointment Notes stay
read-only. Email/phone/WC fall back to the sales row until an overlay is
saved. ASI Tyler is blank until a Yes or No is saved.
"""

from __future__ import annotations

import calendar
import json
import os
import sys
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

METRICS_DIR = Path(__file__).resolve().parent
if str(METRICS_DIR) not in sys.path:
    sys.path.insert(0, str(METRICS_DIR))

from essential_sales import ESSENTIAL_COLUMNS, compute_essential_sales
from sales import SalesMetricContract, get_db

NOTES_COLLECTION = "sales_list_notes_v1"
ALL_TIME_START = "2018-01-01"
DEFAULT_TZ = "America/New_York"
GHL_APP_ORIGIN = "https://app.gohighlevel.com"
DEFAULT_GHL_LOCATION_ID = "MMKRDviKggXzlcHQTnvZ"
TIMEFRAMES: tuple[str, ...] = ("all", "year", "month", "quarter")
MONTH_DROPDOWN_COUNT = 24
OVERLAY_UNSET = object()
SEARCH_FIELDS: tuple[str, ...] = (
    "client",
    "address",
    "email",
    "phone",
    "salesperson",
    "installer",
    "saleType",
    "contactId",
    "notes",
    "dashboardNote",
    "wc",
    "asiTyler",
    "welcomeCallOutcome",
    "welcomeCallRisk",
    "welcomeCallBy",
)

INSTALLER_TABS: tuple[tuple[str, str], ...] = (
    ("all", "All"),
    ("essential", "Essential"),
    ("momentum", "Momentum"),
    ("3rd_roc", "3rd Roc"),
)

INSTALLER_ALIASES: dict[str, frozenset[str]] = {
    "essential": frozenset(
        {
            "essential",
            "essential solar",
            "essential energy",
            "essentials",
            "essential slr",
            "happy essential",
        }
    ),
    "momentum": frozenset(
        {
            "momentum",
            "momentum solar",
            "momentum energy",
            "momentum slr",
        }
    ),
    "3rd_roc": frozenset(
        {
            "3rd roc",
            "3rdroc",
            "3rd-roc",
            "3rd rock",
            "3rdrock",
            "3rd-rock",
            "third roc",
            "third rock",
            "3rd rochester",
            "third rochester",
            "3rdroc solar",
            "3rd roc solar",
        }
    ),
}

# Date sold stays first. Evan: client name 2nd, installer 3rd. Remaining
# Essential-tab fields keep their prior relative order, plus dashboard notes.
_ESSENTIAL_LABELS = {key: label for key, label in ESSENTIAL_COLUMNS}
_EXTRA_LABELS = {
    "dashboardNote": "Dashboard notes",
    "asiTyler": "ASI Tyler",
    "saleType": "Sale Type",
    "welcomeCall": "Welcome Call",
}
ASI_TYLER_VALUES = ("", "Yes", "No")
WC_MAX_LENGTH = 200
WELCOME_CALL_OUTCOMES: tuple[str, ...] = (
    "Completed",
    "No Answer - Attempt 1",
    "No Answer - Attempt 2",
    "No Answer - Attempt 3",
)
WELCOME_CALL_RISKS: tuple[str, ...] = (
    "Low risk",
    "Medium risk",
    "High risk",
)
WELCOME_CALL_NOTES_MAX = 4000
WELCOME_CALL_LOGGED_BY_MAX = 80
WELCOME_CALL_ENTRY_KEYS: tuple[str, ...] = (
    "id",
    "loggedBy",
    "loggedAt",
    "outcome",
    "notes",
    "risk",
)
SALES_LIST_COLUMN_KEYS: tuple[str, ...] = (
    "submissionDate",
    "client",
    "installer",
    "welcomeCall",
    "financeType",
    "saleType",
    "salesperson",
    "wc",
    "asi",
    "asiTyler",
    "esco",
    "cdg",
    "size",
    "phone",
    "email",
    "address",
    "notes",
    "dashboardNote",
    "retentionRep",
    "systemChecks",
    "qp",
)
SALES_LIST_COLUMNS: tuple[tuple[str, str], ...] = tuple(
    (key, _EXTRA_LABELS[key] if key in _EXTRA_LABELS else _ESSENTIAL_LABELS[key])
    for key in SALES_LIST_COLUMN_KEYS
)


def compact_text(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def ghl_location_id(value: Any = None) -> str:
    """Happy Solar GHL location. Same default as data_cleanup / buffalo_overrides."""
    return compact_text(value) or compact_text(os.environ.get("GHL_LOCATION_ID")) or DEFAULT_GHL_LOCATION_ID


def is_ghl_id(value: Any) -> bool:
    text = compact_text(value)
    return bool(text) and all(ch.isalnum() or ch in "-_" for ch in text)


def ghl_contact_url(contact_id: Any, location_id: Any = None) -> str:
    """Deep link used by buffalo_overrides / missing_dispos / data_cleanup."""
    cid = compact_text(contact_id)
    loc = ghl_location_id(location_id)
    if not is_ghl_id(cid) or not is_ghl_id(loc):
        return ""
    return f"{GHL_APP_ORIGIN}/v2/location/{loc}/contacts/detail/{cid}"


def attach_ghl_contact_urls(
    rows: Iterable[dict[str, Any]],
    *,
    location_id: Any = None,
) -> list[dict[str, Any]]:
    loc = ghl_location_id(location_id)
    attached: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["ghlContactUrl"] = ghl_contact_url(item.get("contactId"), loc)
        attached.append(item)
    return attached


def normalize_installer_tab(value: Any) -> str | None:
    """Map a raw GHL installer string onto Essential / Momentum / 3rd Roc."""
    text = compact_text(value).lower()
    if not text:
        return None
    slug = text.replace("-", " ").replace("_", " ")
    slug = " ".join(slug.split())
    collapsed = slug.replace(" ", "")
    for key, aliases in INSTALLER_ALIASES.items():
        if text in aliases or slug in aliases or collapsed in {a.replace(" ", "") for a in aliases}:
            return key
    if ("3rd" in slug or "third" in slug) and ("roc" in slug or "rock" in slug or "rochester" in slug):
        return "3rd_roc"
    if "momentum" in slug:
        return "momentum"
    if "essential" in slug:
        return "essential"
    return None


def parse_installer_filter(value: Any) -> str:
    raw = compact_text(value)
    if not raw or raw.lower() == "all":
        return "all"
    key = normalize_installer_tab(raw)
    return key or "all"


def parse_salesperson_filter(value: Any) -> str:
    text = compact_text(value)
    if not text or text.lower() == "all":
        return ""
    return text


def parse_timeframe(value: Any) -> str:
    text = compact_text(value).lower().replace("_", "-")
    if text in {"month"}:
        return "month"
    if text in {"year", "this-year", "thisyear"}:
        return "year"
    if text in {"quarter", "q"}:
        return "quarter"
    if text in {"range", "custom"}:
        return "range"
    return "all"


def current_quarter(month: int) -> int:
    return ((int(month) - 1) // 3) + 1


def parse_quarter(value: Any, *, default: int | None = None) -> int:
    raw = compact_text(value).upper().replace("QTR", "Q")
    if raw in {"1", "Q1"}:
        return 1
    if raw in {"2", "Q2"}:
        return 2
    if raw in {"3", "Q3"}:
        return 3
    if raw in {"4", "Q4"}:
        return 4
    if default is not None:
        return default
    return 1


def quarter_date_bounds(year: int, quarter: int) -> tuple[str, str]:
    q = parse_quarter(quarter, default=1)
    start_month = (q - 1) * 3 + 1
    end_month = start_month + 2
    last_day = calendar.monthrange(int(year), end_month)[1]
    return f"{int(year):04d}-{start_month:02d}-01", f"{int(year):04d}-{end_month:02d}-{last_day:02d}"


def year_date_bounds(year: int) -> tuple[str, str]:
    """Inclusive calendar-year sold-date bounds (Jan 1 → Dec 31)."""
    y = int(year)
    return f"{y:04d}-01-01", f"{y:04d}-12-31"


def recent_calendar_months(
    now: datetime | None = None,
    *,
    count: int = MONTH_DROPDOWN_COUNT,
    tz: str = DEFAULT_TZ,
) -> list[dict[str, Any]]:
    """Newest-first calendar months for the Sales List month dropdown."""
    zone = ZoneInfo(tz)
    current = now.astimezone(zone) if now is not None else datetime.now(zone)
    year = current.year
    month = current.month
    months: list[dict[str, Any]] = []
    for _ in range(max(0, int(count))):
        months.append(
            {
                "year": year,
                "month": month,
                "value": f"{year:04d}-{month:02d}",
                "label": datetime(year, month, 1).strftime("%b %Y"),
            }
        )
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return months


def all_time_date_bounds(now: datetime | None = None, tz: str = DEFAULT_TZ) -> tuple[str, str]:
    """Wide sold-date window: 2018-01-01 through now+1 day (end inclusive in compute_sales)."""
    zone = ZoneInfo(tz)
    current = now.astimezone(zone) if now is not None else datetime.now(zone)
    end = (current.date() + timedelta(days=1)).isoformat()
    return ALL_TIME_START, end


def resolve_sales_list_window(
    *,
    timeframe: str = "all",
    year: int | None = None,
    month: int | None = None,
    quarter: int | None = None,
    start: str | None = None,
    end: str | None = None,
    tz: str = DEFAULT_TZ,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Resolve timeframe to compute_sales start/end (or year/month for Month mode)."""
    zone = ZoneInfo(tz)
    current = now.astimezone(zone) if now is not None else datetime.now(zone)
    tf = parse_timeframe(timeframe)
    resolved_year = int(year) if year else current.year
    resolved_month = int(month) if month else current.month
    resolved_quarter = parse_quarter(quarter, default=current_quarter(current.month))
    custom_start = compact_text(start) or None
    custom_end = compact_text(end) or None

    if custom_start and custom_end:
        out_tf = tf if tf in TIMEFRAMES else "range"
        if tf == "range":
            out_tf = "range"
        return {
            "timeframe": out_tf,
            "year": resolved_year,
            "month": resolved_month,
            "quarter": resolved_quarter,
            "start": custom_start,
            "end": custom_end,
        }
    if tf == "month":
        return {
            "timeframe": "month",
            "year": resolved_year,
            "month": resolved_month,
            "quarter": current_quarter(resolved_month),
            "start": None,
            "end": None,
        }
    if tf == "year":
        y_start, y_end = year_date_bounds(resolved_year)
        return {
            "timeframe": "year",
            "year": resolved_year,
            "month": 1,
            "quarter": current_quarter(current.month) if resolved_year == current.year else 1,
            "start": y_start,
            "end": y_end,
        }
    if tf == "quarter":
        q_start, q_end = quarter_date_bounds(resolved_year, resolved_quarter)
        return {
            "timeframe": "quarter",
            "year": resolved_year,
            "month": (resolved_quarter - 1) * 3 + 1,
            "quarter": resolved_quarter,
            "start": q_start,
            "end": q_end,
        }
    all_start, all_end = all_time_date_bounds(current, tz)
    return {
        "timeframe": "all",
        "year": current.year,
        "month": current.month,
        "quarter": current_quarter(current.month),
        "start": all_start,
        "end": all_end,
    }


def installer_matches(raw_installer: Any, installer_filter: str) -> bool:
    wanted = parse_installer_filter(installer_filter)
    if wanted == "all":
        return True
    return normalize_installer_tab(raw_installer) == wanted


def salesperson_matches(raw_salesperson: Any, salesperson_filter: str) -> bool:
    wanted = parse_salesperson_filter(salesperson_filter)
    if not wanted:
        return True
    return compact_text(raw_salesperson).casefold() == wanted.casefold()


def apply_sales_list_filters(
    rows: Iterable[dict[str, Any]],
    *,
    installer: str = "all",
    salesperson: str = "",
) -> list[dict[str, Any]]:
    return [
        row
        for row in rows
        if installer_matches(row.get("installer"), installer)
        and salesperson_matches(row.get("salesperson"), salesperson)
    ]


def unique_salespeople(rows: Iterable[dict[str, Any]]) -> list[str]:
    names: dict[str, str] = {}
    for row in rows:
        name = compact_text(row.get("salesperson"))
        if not name:
            continue
        key = name.casefold()
        current = names.get(key)
        if current is None or (current == current.lower() and name != name.lower()):
            names[key] = name
    return [names[key] for key in sorted(names)]


def overlay_text(value: Any) -> str:
    return "" if value is None else str(value)


def normalize_wc(value: Any) -> str:
    if isinstance(value, (dict, list)):
        raise ValueError("wc must be text")
    text = compact_text(value)
    if len(text) > WC_MAX_LENGTH:
        raise ValueError("wc must be 200 characters or fewer")
    return text


def normalize_asi_tyler(value: Any) -> str:
    if isinstance(value, (dict, list)):
        raise ValueError("asiTyler must be Yes, No, or blank")
    text = compact_text(value)
    if not text:
        return ""
    folded = text.casefold()
    if folded == "yes":
        return "Yes"
    if folded == "no":
        return "No"
    raise ValueError("asiTyler must be Yes, No, or blank")


def stored_asi_tyler(value: Any) -> str:
    """Read path: a value that is not Yes/No/blank displays as blank."""
    try:
        return normalize_asi_tyler(value)
    except ValueError:
        return ""


def _choice_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return ""
    return compact_text(value).replace("–", "-").replace("—", "-")


def match_welcome_choice(value: Any, choices: tuple[str, ...]) -> str:
    folded = _choice_text(value).casefold()
    if not folded:
        return ""
    for choice in choices:
        if folded == choice.casefold():
            return choice
    aliases = {
        "low": "Low risk",
        "medium": "Medium risk",
        "high": "High risk",
    }
    if choices is WELCOME_CALL_RISKS:
        return aliases.get(folded, "")
    return ""


def normalize_welcome_outcome(value: Any) -> str:
    if isinstance(value, (dict, list)):
        raise ValueError("outcome must be a welcome call outcome")
    outcome = match_welcome_choice(value, WELCOME_CALL_OUTCOMES)
    if not outcome:
        allowed = ", ".join(WELCOME_CALL_OUTCOMES)
        raise ValueError(f"outcome must be one of: {allowed}")
    return outcome


def normalize_welcome_risk(value: Any) -> str:
    if isinstance(value, (dict, list)):
        raise ValueError("risk must be a cancel sentiment")
    risk = match_welcome_choice(value, WELCOME_CALL_RISKS)
    if not risk:
        allowed = ", ".join(WELCOME_CALL_RISKS)
        raise ValueError(f"risk must be one of: {allowed}")
    return risk


def normalize_welcome_notes(value: Any) -> str:
    if isinstance(value, (dict, list)):
        raise ValueError("notes must be text")
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > WELCOME_CALL_NOTES_MAX:
        raise ValueError("notes must be 4000 characters or fewer")
    return text


def normalize_logged_by(value: Any) -> str:
    if isinstance(value, (dict, list)):
        raise ValueError("loggedBy must be text")
    text = compact_text(value)
    if not text:
        raise ValueError("loggedBy is required")
    if len(text) > WELCOME_CALL_LOGGED_BY_MAX:
        raise ValueError("loggedBy must be 80 characters or fewer")
    return text


def _welcome_entry_id(value: Any) -> str:
    text = compact_text(value)
    if text and len(text) <= 64 and all(ch.isalnum() or ch in "-_" for ch in text):
        return text
    return ""


def stored_welcome_calls(value: Any) -> list[dict[str, str]]:
    """Read path: drop entries that are not a known outcome and risk."""
    if not isinstance(value, list):
        return []
    calls: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        outcome = match_welcome_choice(item.get("outcome"), WELCOME_CALL_OUTCOMES)
        risk = match_welcome_choice(item.get("risk"), WELCOME_CALL_RISKS)
        if not outcome or not risk:
            continue
        notes = item.get("notes")
        if isinstance(notes, (dict, list)) or notes is None:
            notes_text = ""
        else:
            notes_text = str(notes).replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(notes_text) > WELCOME_CALL_NOTES_MAX:
            notes_text = notes_text[:WELCOME_CALL_NOTES_MAX]
        calls.append(
            {
                "id": _welcome_entry_id(item.get("id")),
                "loggedBy": compact_text(item.get("loggedBy"))[:WELCOME_CALL_LOGGED_BY_MAX],
                "loggedAt": compact_text(item.get("loggedAt"))[:40],
                "outcome": outcome,
                "notes": notes_text,
                "risk": risk,
            }
        )
    return calls


def latest_welcome_call(calls: Any) -> dict[str, str] | None:
    stored = calls if isinstance(calls, list) else stored_welcome_calls(calls)
    if not stored:
        return None
    latest = stored[-1]
    return latest if isinstance(latest, dict) else None


def _iso_date(value: Any) -> str:
    """'YYYY-MM-DD' if value is exactly a valid calendar date string, else ''."""
    text = compact_text(value)
    if len(text) != 10:
        return ""
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def welcome_call_local_date(logged_at: Any, tz: str = DEFAULT_TZ) -> str:
    """Calendar date a welcome call was logged, for comparing with the Sold Date.

    Date-only 'YYYY-MM-DD' (backfill entries) is used as-is. ISO timestamps are
    converted to the America/New_York calendar date (naive timestamps are UTC,
    matching append_welcome_call). Missing or unparseable values return ''.
    """
    text = compact_text(logged_at)
    if not text:
        return ""
    date_only = _iso_date(text)
    if date_only:
        return date_only
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
    return parsed.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d")


def current_welcome_call(calls: Any, sold_date: Any = None) -> dict[str, str] | None:
    """Welcome call that sets the row status for the current sale.

    The latest entry (stored order) whose logged date is on or after the row's
    current Sold Date. Calls clearly logged before the Sold Date belong to an
    earlier sale and are ignored, so a re-sold contact starts at "Needs call".
    Entries with a missing/unparseable loggedAt still count (we cannot show they
    predate the sale, so we do not hide a possibly real completion). With no
    usable Sold Date the plain latest entry is used (previous behavior).
    """
    stored = calls if isinstance(calls, list) else stored_welcome_calls(calls)
    sold = _iso_date(sold_date)
    if not sold:
        return latest_welcome_call(stored)
    for call in reversed(stored):
        if not isinstance(call, dict):
            continue
        logged = welcome_call_local_date(call.get("loggedAt"))
        if not logged or logged >= sold:
            return call
    return None


_SOLD_DATE_FROM_ROW = object()


def apply_welcome_call_fields(
    row: dict[str, Any],
    calls: Any,
    sold_date: Any = _SOLD_DATE_FROM_ROW,
) -> None:
    """Set the row's welcome-call status; row["welcomeCalls"] keeps full history."""
    if sold_date is _SOLD_DATE_FROM_ROW:
        sold_date = row.get("submissionDate")
    stored = stored_welcome_calls(calls)
    latest = current_welcome_call(stored, sold_date) or {}
    row["welcomeCalls"] = stored
    row["welcomeCallOutcome"] = latest.get("outcome", "")
    row["welcomeCallRisk"] = latest.get("risk", "")
    row["welcomeCallAt"] = latest.get("loggedAt", "")
    row["welcomeCallBy"] = latest.get("loggedBy", "")


def normalize_overlays(notes_by_contact: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Accept legacy {contactId: note} maps or full overlay objects."""
    overlays: dict[str, dict[str, str]] = {}
    for raw_id, value in (notes_by_contact or {}).items():
        contact_id = compact_text(raw_id)
        if not contact_id:
            continue
        if isinstance(value, dict):
            overlay: dict[str, str] = {"note": overlay_text(value.get("note"))}
            if "email" in value:
                overlay["email"] = overlay_text(value.get("email"))
            if "phone" in value:
                overlay["phone"] = overlay_text(value.get("phone"))
            if "wc" in value:
                overlay["wc"] = overlay_text(value.get("wc"))
            if "asiTyler" in value:
                overlay["asiTyler"] = stored_asi_tyler(value.get("asiTyler"))
            if "welcomeCalls" in value:
                overlay["welcomeCalls"] = stored_welcome_calls(value.get("welcomeCalls"))
            overlays[contact_id] = overlay
        else:
            overlays[contact_id] = {"note": overlay_text(value)}
    return overlays


def merge_dashboard_notes(
    rows: Iterable[dict[str, Any]],
    notes_by_contact: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    return merge_contact_overlays(rows, notes_by_contact)


def merge_contact_overlays(
    rows: Iterable[dict[str, Any]],
    notes_by_contact: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    stored = normalize_overlays(notes_by_contact)
    merged: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        contact_id = compact_text(item.get("contactId"))
        overlay = stored.get(contact_id) or {}
        item["dashboardNote"] = overlay.get("note", "")
        if "email" in overlay:
            item["email"] = overlay["email"]
        if "phone" in overlay:
            item["phone"] = overlay["phone"]
        if "wc" in overlay:
            item["wc"] = overlay["wc"]
        item["asiTyler"] = overlay.get("asiTyler", item.get("asiTyler") or "")
        apply_welcome_call_fields(item, overlay.get("welcomeCalls"))
        merged.append(item)
    return merged


def _overlay_from_snap(snap: Any) -> tuple[str, dict[str, Any]] | None:
    if snap is None or not getattr(snap, "exists", False):
        return None
    data = snap.to_dict() if hasattr(snap, "to_dict") else None
    data = data if isinstance(data, dict) else {}
    contact_id = compact_text(data.get("contactId") or getattr(snap, "id", ""))
    if not contact_id:
        return None
    overlay: dict[str, str] = {"note": overlay_text(data.get("note"))}
    if "email" in data:
        overlay["email"] = overlay_text(data.get("email"))
    if "phone" in data:
        overlay["phone"] = overlay_text(data.get("phone"))
    if "wc" in data:
        overlay["wc"] = overlay_text(data.get("wc"))
    if "asiTyler" in data:
        overlay["asiTyler"] = stored_asi_tyler(data.get("asiTyler"))
    overlay["welcomeCalls"] = stored_welcome_calls(data.get("welcomeCalls"))
    return contact_id, overlay


def load_overlays_by_contact_ids(db: Any, contact_ids: Iterable[Any]) -> dict[str, dict[str, Any]]:
    ids = [compact_text(cid) for cid in contact_ids]
    unique_ids = [cid for cid in dict.fromkeys(ids) if cid]
    overlays: dict[str, dict[str, str]] = {}
    if not unique_ids or db is None:
        return overlays
    refs = [db.collection(NOTES_COLLECTION).document(cid) for cid in unique_ids]
    snaps: list[Any]
    if hasattr(db, "get_all"):
        snaps = []
        for idx in range(0, len(refs), 100):
            snaps.extend(list(db.get_all(refs[idx : idx + 100])))
    else:
        snaps = [ref.get() for ref in refs]
    for snap in snaps:
        parsed = _overlay_from_snap(snap)
        if parsed is None:
            continue
        contact_id, overlay = parsed
        overlays[contact_id] = overlay
    return overlays


def load_notes_by_contact_ids(db: Any, contact_ids: Iterable[Any]) -> dict[str, str]:
    overlays = load_overlays_by_contact_ids(db, contact_ids)
    return {cid: overlay.get("note", "") for cid, overlay in overlays.items()}


def upsert_sales_list_overlay(
    db: Any,
    *,
    contact_id: Any,
    note: Any = OVERLAY_UNSET,
    email: Any = OVERLAY_UNSET,
    phone: Any = OVERLAY_UNSET,
    wc: Any = OVERLAY_UNSET,
    asi_tyler: Any = OVERLAY_UNSET,
) -> dict[str, str]:
    cid = compact_text(contact_id)
    if not cid:
        raise ValueError("contactId is required")
    if (
        note is OVERLAY_UNSET
        and email is OVERLAY_UNSET
        and phone is OVERLAY_UNSET
        and wc is OVERLAY_UNSET
        and asi_tyler is OVERLAY_UNSET
    ):
        raise ValueError("note, email, phone, wc, or asiTyler is required")
    payload: dict[str, str] = {
        "contactId": cid,
        "updated_at": datetime.utcnow().isoformat() + "Z",
    }
    if note is not OVERLAY_UNSET:
        payload["note"] = overlay_text(note)
    if email is not OVERLAY_UNSET:
        payload["email"] = compact_text(email)
    if phone is not OVERLAY_UNSET:
        payload["phone"] = compact_text(phone)
    if wc is not OVERLAY_UNSET:
        payload["wc"] = normalize_wc(wc)
    if asi_tyler is not OVERLAY_UNSET:
        payload["asiTyler"] = normalize_asi_tyler(asi_tyler)
    db.collection(NOTES_COLLECTION).document(cid).set(payload, merge=True)
    return dict(payload)


def upsert_sales_list_note(db: Any, *, contact_id: Any, note: Any) -> dict[str, str]:
    return upsert_sales_list_overlay(db, contact_id=contact_id, note=note)


def append_welcome_call(
    db: Any,
    *,
    contact_id: Any,
    outcome: Any,
    risk: Any,
    logged_by: Any,
    notes: Any = "",
    logged_at: str | None = None,
) -> dict[str, Any]:
    """Append one welcome-call log entry. Does not write to GHL.

    History stays on sales_list_notes_v1/{contactId}.welcomeCalls, oldest
    first. Other overlay fields are left unchanged.
    """
    cid = compact_text(contact_id)
    if not cid:
        raise ValueError("contactId is required")
    when = compact_text(logged_at) if logged_at is not None else ""
    if not when:
        when = datetime.utcnow().isoformat() + "Z"
    entry = {
        "id": uuid.uuid4().hex,
        "loggedBy": normalize_logged_by(logged_by),
        "loggedAt": when,
        "outcome": normalize_welcome_outcome(outcome),
        "notes": normalize_welcome_notes(notes),
        "risk": normalize_welcome_risk(risk),
    }
    ref = db.collection(NOTES_COLLECTION).document(cid)
    snap = ref.get()
    existing: list[dict[str, str]] = []
    if snap is not None and getattr(snap, "exists", False):
        data = snap.to_dict() if hasattr(snap, "to_dict") else None
        data = data if isinstance(data, dict) else {}
        existing = stored_welcome_calls(data.get("welcomeCalls"))
    existing.append(entry)
    ref.set(
        {
            "contactId": cid,
            "updated_at": when,
            "welcomeCalls": existing,
        },
        merge=True,
    )
    return {
        "contactId": cid,
        "welcomeCalls": existing,
        "latest": entry,
    }


def digits_only(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def row_matches_search(row: dict[str, Any] | None, query: Any) -> bool:
    q = compact_text(query).casefold()
    if not q:
        return True
    item = row if isinstance(row, dict) else {}
    for field in SEARCH_FIELDS:
        if q in compact_text(item.get(field)).casefold():
            return True
    for call in item.get("welcomeCalls") or []:
        if not isinstance(call, dict):
            continue
        blob = " ".join(
            compact_text(call.get(key))
            for key in ("outcome", "risk", "loggedBy", "notes")
        )
        if q in blob.casefold():
            return True
    q_digits = digits_only(query)
    if len(q_digits) >= 4 and q_digits in digits_only(item.get("phone")):
        return True
    return False


def search_sales_list_rows(rows: Iterable[dict[str, Any]], query: Any) -> list[dict[str, Any]]:
    if not compact_text(query):
        return list(rows)
    return [row for row in rows if row_matches_search(row, query)]


def parse_sort_order(value: Any, *, default: str = "asc") -> str:
    text = compact_text(value).lower()
    if text in {"desc", "descending", "newest", "newest-first", "newest_first"}:
        return "desc"
    if text in {"asc", "ascending", "oldest", "oldest-first", "oldest_first"}:
        return "asc"
    return "asc" if default == "asc" else "desc"


def sort_sales_list_rows(
    rows: Iterable[dict[str, Any]],
    *,
    order: str = "asc",
) -> list[dict[str, Any]]:
    descending = parse_sort_order(order) == "desc"

    def sort_key(row: dict[str, Any]) -> tuple[str, str, str]:
        return (
            compact_text(row.get("submissionDate")),
            compact_text(row.get("client")).casefold(),
            compact_text(row.get("contactId")),
        )

    return sorted(rows, key=sort_key, reverse=descending)


def compute_sales_list(
    db,
    contract: SalesMetricContract,
    *,
    tz: str = DEFAULT_TZ,
    year: int | None = None,
    month: int | None = None,
    quarter: int | None = None,
    timeframe: str = "all",
    start: str | None = None,
    end: str | None = None,
    installer: str = "all",
    salesperson: str = "",
    query: str = "",
    sort_order: str = "asc",
    notes_by_contact: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    installer_key = parse_installer_filter(installer)
    salesperson_key = parse_salesperson_filter(salesperson)
    search_query = compact_text(query)
    order_key = parse_sort_order(sort_order)
    window = resolve_sales_list_window(
        timeframe=timeframe,
        year=year,
        month=month,
        quarter=quarter,
        start=start,
        end=end,
        tz=tz,
        now=now,
    )

    base = compute_essential_sales(
        db,
        contract,
        year=window["year"],
        month=window["month"],
        tz=tz,
        start=window["start"],
        end=window["end"],
    )
    base_rows = list(base.get("rows") or [])
    stored_overlays = (
        normalize_overlays(notes_by_contact)
        if notes_by_contact is not None
        else load_overlays_by_contact_ids(db, (row.get("contactId") for row in base_rows))
    )
    rows_with_notes = attach_ghl_contact_urls(merge_contact_overlays(base_rows, stored_overlays))
    salespeople = unique_salespeople(rows_with_notes)
    location_key = ghl_location_id()
    filtered = apply_sales_list_filters(
        rows_with_notes,
        installer=installer_key,
        salesperson=salesperson_key,
    )
    tab_filtered_count = len(filtered)
    if search_query:
        filtered = search_sales_list_rows(filtered, search_query)
    filtered = sort_sales_list_rows(filtered, order=order_key)
    locked_result = base.get("result")
    sales_count = tab_filtered_count
    unfiltered = installer_key == "all" and not salesperson_key
    return {
        "metric": "Sales List",
        "unit": "count",
        "timeframe": window["timeframe"],
        "year": base.get("year"),
        "month": base.get("month"),
        "quarter": window["quarter"] if window["timeframe"] == "quarter" else None,
        "timezone": base.get("timezone"),
        "window_start_local": base.get("window_start_local"),
        "window_end_local": base.get("window_end_local"),
        "result": locked_result if unfiltered else sales_count,
        "sales_count": sales_count,
        "filtered_row_count": len(filtered),
        "count_method": base.get("count_method"),
        "filters": {
            "installer": installer_key,
            "salesperson": salesperson_key,
            "timeframe": window["timeframe"],
            "start": window["start"],
            "end": window["end"],
            "q": search_query,
            "sort": "submissionDate",
            "order": order_key,
        },
        "installer_tabs": [{"key": key, "label": label} for key, label in INSTALLER_TABS],
        "salespeople": salespeople,
        "ghl_location_id": location_key,
        "columns": [{"key": key, "label": label} for key, label in SALES_LIST_COLUMNS],
        "rows": filtered,
        "debug": {
            **(base.get("debug") or {}),
            "sales_result": locked_result,
            "unfiltered_row_count": len(rows_with_notes),
            "filtered_row_count": len(filtered),
            "installer_filter": installer_key,
            "salesperson_filter": salesperson_key,
            "timeframe": window["timeframe"],
            "resolved_start": window["start"],
            "resolved_end": window["end"],
            "search_query": search_query,
            "sort": "submissionDate",
            "order": order_key,
            "notes_collection": NOTES_COLLECTION,
            "notes_loaded": len(stored_overlays),
            "ghl_location_id": location_key,
        },
        "contract": {
            **(base.get("contract") or {}),
            "layout": "Yadmada Job Tracker columns: date sold, client, installer, then remaining Essential fields plus Dashboard notes",
            "ghl_contact_url": f"{GHL_APP_ORIGIN}/v2/location/{{locationId}}/contacts/detail/{{contactId}}",
            "installer_filter": None if installer_key == "all" else installer_key,
            "salesperson_filter": salesperson_key or None,
            "dashboard_notes": {
                "collection": NOTES_COLLECTION,
                "database": "happy-solar",
                "key": "contactId",
                "ghl_writeback": False,
                "fields": ["note", "email", "phone", "wc", "asiTyler"],
            },
            "welcome_calls": {
                "collection": NOTES_COLLECTION,
                "database": "happy-solar",
                "key": "contactId",
                "field": "welcomeCalls",
                "order": "oldest_first",
                "ghl_writeback": False,
                "entry": list(WELCOME_CALL_ENTRY_KEYS),
                "outcomes": list(WELCOME_CALL_OUTCOMES),
                "risks": list(WELCOME_CALL_RISKS),
            },
            "fields": {
                **((base.get("contract") or {}).get("fields") or {}),
                "notes": ((base.get("contract") or {}).get("fields") or {}).get(
                    "notes",
                    "ghl_contacts_v2.customFields[Q2NUde7fCBQWp7GU76ca] Appointment Notes only",
                ),
                "dashboardNote": f"firestore {NOTES_COLLECTION}/{{contactId}}.note (dashboard only; never GHL)",
                "welcomeCall": (
                    f"latest firestore {NOTES_COLLECTION}/{{contactId}}.welcomeCalls entry "
                    "logged on or after the current submissionDate (America/New_York date); "
                    "earlier calls are history only, so a re-sold row shows Needs call. "
                    "outcome and cancel sentiment. History is welcomeCalls, oldest first"
                ),
                "email": (
                    "ghl_contacts_v2.email, overlaid by "
                    f"firestore {NOTES_COLLECTION}/{{contactId}}.email when set"
                ),
                "phone": (
                    "ghl_contacts_v2.phone, overlaid by "
                    f"firestore {NOTES_COLLECTION}/{{contactId}}.phone when set"
                ),
                "wc": (
                    "essential sales WC, overlaid by "
                    f"firestore {NOTES_COLLECTION}/{{contactId}}.wc when set"
                ),
                "asiTyler": (
                    f"firestore {NOTES_COLLECTION}/{{contactId}}.asiTyler; "
                    "Yes, No, or blank"
                ),
                "ghlContactUrl": (
                    f"{GHL_APP_ORIGIN}/v2/location/{{locationId}}/contacts/detail/{{contactId}} "
                    "when contactId is present; empty otherwise"
                ),
            },
        },
        "generated_at": datetime.utcnow().isoformat() + "Z",
    }


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            tz = DEFAULT_TZ
            now = datetime.now(ZoneInfo(tz))
            timeframe = parse_timeframe(qs.get("timeframe", ["all"])[0])
            year_raw = compact_text(qs.get("year", [""])[0])
            month_raw = compact_text(qs.get("month", [""])[0])
            year = int(year_raw) if year_raw else None
            month = int(month_raw) if month_raw else None
            quarter = parse_quarter(qs.get("quarter", [""])[0], default=None) if compact_text(qs.get("quarter", [""])[0]) else None
            start = compact_text(qs.get("start", [""])[0]) or None
            end = compact_text(qs.get("end", [""])[0]) or None
            installer = parse_installer_filter(qs.get("installer", ["all"])[0])
            salesperson = parse_salesperson_filter(qs.get("salesperson", [""])[0])
            query = compact_text(qs.get("q", [""])[0])
            sort_order = parse_sort_order(qs.get("order", ["asc"])[0])

            contract = SalesMetricContract()
            payload = compute_sales_list(
                get_db(),
                contract,
                tz=tz,
                year=year,
                month=month,
                quarter=quarter,
                timeframe=timeframe,
                start=start,
                end=end,
                installer=installer,
                salesperson=salesperson,
                query=query,
                sort_order=sort_order,
                now=now,
            )
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            body = json.dumps({"error": str(e)}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
