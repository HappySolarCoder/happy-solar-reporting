# -*- coding: utf-8 -*-

"""GET /api/metrics/buffalo_override_draft

Read-only draft for ticket 86bcf5fke. Rules are not confirmed. The JSON
always says so. This file does not write, and it does not import or extend
api/buffalo_overrides.py.

One compute_sales call covers the whole window (Buffalo, America/New_York,
Sold Date custom field, distinct contactId). The on_sale hook fires once
per counted sale. Bloom territory goals are one scope-document read, then
build_payload per month in memory. Missing Buffalo goals stay null.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

_METRICS_DIR = Path(__file__).resolve().parent
_API_DIR = _METRICS_DIR.parent
for _path in (_METRICS_DIR, _API_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from bloom_goals import build_payload, database_url, fetch_scope_documents
from closer_exclusions import assigned_user_id
from query_result_cache import QueryCache
from sales import (
    INVALID_PRIMARY_SETTERS,
    SalesMetricContract,
    compute_sales,
    get_db,
    normalize_sales_lead_source,
)

TZ_NAME = "America/New_York"
TOKEN_ENV = "BUFFALO_DRAFT_TOKEN"
EARLIEST_START = "2026-04-01"
DRAFT_LABEL = "Draft — rules unconfirmed"
CACHE_SECONDS = 600
BUFFALO_TERRITORY = "Buffalo"
BUFFALO_SOLD_STAGE_ID = "7981f111-73f2-4593-9662-6b95d99bf51a"
BUFFALO_CANCELLED_STAGE_ID = "adf3106e-d371-47ff-ab9e-6f7f33ecf415"
STAGE_LABELS = {
    BUFFALO_SOLD_STAGE_ID: "Sold",
    BUFFALO_CANCELLED_STAGE_ID: "Sale Cancelled",
}
WATTS_PER_KW = Decimal("1000")
WATTS_UNIT_LIMIT = Decimal("100000")
ROW_KEYS = (
    "oppId",
    "contactId",
    "stage",
    "soldDate",
    "closer",
    "closerUserId",
    "setterLastName",
    "channel",
    "systemSizeRaw",
    "watts",
    "sizeFlag",
)
RESPONSE_KEYS = (
    "draft",
    "label",
    "contract",
    "rows",
    "goals",
    "officeSalesByMonth",
    "debug",
)
GOAL_KEYS = ("target", "stored")

_CACHE = QueryCache()
_NY = ZoneInfo(TZ_NAME)


def today_ymd() -> str:
    return datetime.now(_NY).date().isoformat()


def parse_ymd(value: str) -> date | None:
    text = value.strip()
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return None
    try:
        year, month, day = (int(text[0:4]), int(text[5:7]), int(text[8:10]))
        return date(year, month, day)
    except ValueError:
        return None


def months_in_range(start: date, end: date) -> list[str]:
    months: list[str] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month == 13:
            year += 1
            month = 1
    return months


def _json_number(value: Decimal) -> int | float:
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def normalize_watts(raw: Any) -> tuple[int | float | None, str | None]:
    """Contact system_size to watts.

    Commas are stripped. A value under 100 is kilowatts and is multiplied
    by 1000. A value over 100,000 is a unit error. Anything that is not a
    finite number is missing. The raw field is not rewritten.
    """
    if raw is None or isinstance(raw, bool):
        return None, "missing"
    if isinstance(raw, (int, float)):
        if isinstance(raw, float) and (raw != raw or raw in (float("inf"), float("-inf"))):
            return None, "missing"
        text = format(raw, "f")
    elif isinstance(raw, str):
        text = raw.strip().replace(",", "")
        if not text:
            return None, "missing"
    else:
        return None, "missing"
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None, "missing"
    if not value.is_finite() or value < 0:
        return None, "missing"
    if value > WATTS_UNIT_LIMIT:
        return None, "unit error"
    if value < 100:
        value *= WATTS_PER_KW
    if value > WATTS_UNIT_LIMIT:
        return None, "unit error"
    return _json_number(value), None


def system_size_raw(contact: dict[str, Any]) -> Any:
    value = contact.get("system_size")
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    if isinstance(value, (int, float, str)):
        return value
    return None


def custom_field_value(contact: dict[str, Any], field_id: str, *, string_fallback: bool) -> Any:
    if not field_id:
        return None
    for field in contact.get("customFields") or []:
        if not isinstance(field, dict) or str(field.get("id") or "") != field_id:
            continue
        value = field.get("value")
        if string_fallback and value in (None, ""):
            value = field.get("fieldValueString")
        return value
    return None


def setter_last_name(contact: dict[str, Any], contract: SalesMetricContract) -> str:
    """Same primary/fallback choice as compute_sales, including INVALID_PRIMARY_SETTERS."""
    primary = custom_field_value(contact, contract.setter_last_name_custom_field_id, string_fallback=True)
    fallback = custom_field_value(
        contact, contract.setter_last_name_fallback_custom_field_id, string_fallback=True
    )
    primary_s = str(primary).strip() if primary not in (None, "") else ""
    fallback_s = str(fallback).strip() if fallback not in (None, "") else ""
    setter_name = primary_s
    if (not setter_name) or (setter_name.strip().lower() in INVALID_PRIMARY_SETTERS and fallback_s):
        setter_name = fallback_s or setter_name
    return setter_name


def channel_label(contact: dict[str, Any], contract: SalesMetricContract) -> str:
    """Lead Gen Source custom field only, then normalize_sales_lead_source."""
    lead = custom_field_value(contact, contract.lead_gen_source_custom_field_id, string_fallback=False)
    return normalize_sales_lead_source(lead)


def allow_row(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in ROW_KEYS}


def sale_row(
    contract: SalesMetricContract,
    *,
    opp: dict[str, Any],
    contact: dict[str, Any],
    contact_id: str,
    sold_date: str,
    salesperson: str,
) -> dict[str, Any]:
    opp = opp if isinstance(opp, dict) else {}
    contact = contact if isinstance(contact, dict) else {}
    raw_size = system_size_raw(contact)
    watts, size_flag = normalize_watts(raw_size)
    return allow_row(
        {
            "oppId": str(opp.get("id") or ""),
            "contactId": str(contact_id or ""),
            "stage": STAGE_LABELS.get(str(opp.get("pipelineStageId") or ""), ""),
            "soldDate": str(sold_date or "")[:10],
            "closer": str(salesperson or ""),
            "closerUserId": assigned_user_id(opp.get("assignedTo")),
            "setterLastName": setter_last_name(contact, contract),
            "channel": channel_label(contact, contract),
            "systemSizeRaw": raw_size,
            "watts": watts,
            "sizeFlag": size_flag,
        }
    )


def buffalo_goal(period_id: str, documents: list[tuple[str, Any]]) -> dict[str, Any]:
    payload = build_payload(period_id, documents)
    row = next(
        (item for item in payload.get("territory_sales") or [] if item.get("territory") == BUFFALO_TERRITORY),
        None,
    )
    if not row or not row.get("stored"):
        return {"target": None, "stored": False}
    return {"target": row.get("target"), "stored": True}


def goals_for_months(months: list[str], documents: list[tuple[str, Any]]) -> dict[str, dict[str, Any]]:
    goals = {}
    for period in months:
        goal = buffalo_goal(period, documents)
        goals[period] = {key: goal[key] for key in GOAL_KEYS}
    return goals


def office_sales_by_month(rows: list[dict[str, Any]], months: list[str]) -> dict[str, int]:
    counts = {period: 0 for period in months}
    for row in rows:
        period = str(row.get("soldDate") or "")[:7]
        if period in counts:
            counts[period] += 1
    return counts


def load_goal_documents() -> tuple[list[tuple[str, Any]], str | None]:
    url = database_url()
    if not url:
        return [], "database_url_unset"
    try:
        return fetch_scope_documents(url), None
    except Exception as exc:
        return [], type(exc).__name__


def collect_sales(db, start: str, end: str) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
    contract = SalesMetricContract()
    rows: list[dict[str, Any]] = []

    def on_sale(*, opp, contact, contact_id, sold_date, salesperson):
        rows.append(
            sale_row(
                contract,
                opp=opp,
                contact=contact,
                contact_id=contact_id,
                sold_date=sold_date,
                salesperson=salesperson,
            )
        )

    # year/month are required by the signature. start/end select the window,
    # so this is one call for every month in the range.
    payload = compute_sales(
        db,
        contract,
        year=int(start[0:4]),
        month=int(start[5:7]),
        tz=TZ_NAME,
        start=start,
        end=end,
        pipeline="Buffalo",
        on_sale=on_sale,
    )
    scanned = int((payload.get("debug") or {}).get("opportunities_scanned") or 0)
    return rows, dict(payload.get("contract") or {}), scanned


def build_report(db, start: str, end: str) -> dict[str, Any]:
    start_day = parse_ymd(start)
    end_day = parse_ymd(end)
    if start_day is None or end_day is None:
        raise ValueError("date")
    months = months_in_range(start_day, end_day)
    rows, contract, scanned = collect_sales(db, start, end)
    documents, goals_error = load_goal_documents()
    debug: dict[str, Any] = {"opportunities_scanned": scanned}
    if goals_error:
        debug["goals_error"] = goals_error
    return allow_response(
        {
            "draft": True,
            "label": DRAFT_LABEL,
            "contract": contract,
            "rows": rows,
            "goals": goals_for_months(months, documents),
            "officeSalesByMonth": office_sales_by_month(rows, months),
            "debug": debug,
        }
    )


def allow_response(body: dict[str, Any]) -> dict[str, Any]:
    debug_in = body.get("debug") if isinstance(body.get("debug"), dict) else {}
    debug: dict[str, Any] = {"opportunities_scanned": int(debug_in.get("opportunities_scanned") or 0)}
    goals_error = debug_in.get("goals_error")
    if isinstance(goals_error, str) and goals_error:
        debug["goals_error"] = goals_error
    goals_in = body.get("goals") if isinstance(body.get("goals"), dict) else {}
    goals = {}
    for period, goal in goals_in.items():
        goal = goal if isinstance(goal, dict) else {}
        goals[str(period)] = {
            "target": goal.get("target") if goal.get("stored") else None,
            "stored": bool(goal.get("stored")),
        }
    rows_in = body.get("rows") if isinstance(body.get("rows"), list) else []
    response = {
        "draft": True,
        "label": DRAFT_LABEL,
        "contract": body.get("contract") if isinstance(body.get("contract"), dict) else {},
        "rows": [allow_row(row) for row in rows_in if isinstance(row, dict)],
        "goals": goals,
        "officeSalesByMonth": {
            str(period): int(count)
            for period, count in (body.get("officeSalesByMonth") or {}).items()
        },
        "debug": debug,
    }
    return {key: response[key] for key in RESPONSE_KEYS}


def cache_key(start: str, end: str) -> str:
    return f"buffalo-override-draft:{start}:{end}"


def bearer_token(headers) -> str:
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    raw = getter("Authorization") if getter else None
    text = str(raw or "").strip()
    prefix = "bearer "
    if len(text) < len(prefix) or text[: len(prefix)].lower() != prefix:
        return ""
    return text[len(prefix) :].strip()


def configured_token() -> str:
    return str(os.environ.get(TOKEN_ENV) or "").strip()


def authorize(headers) -> tuple[int, dict[str, str]] | None:
    expected = configured_token()
    if not expected:
        return 503, {"error": "BUFFALO_DRAFT_TOKEN is unset"}
    presented = bearer_token(headers)
    if not presented:
        return 401, {"error": "unauthorized"}
    try:
        matches = hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))
    except Exception:
        matches = False
    if not matches:
        return 401, {"error": "unauthorized"}
    return None


def resolve_window(query: dict[str, list[str]]) -> tuple[str, str] | tuple[int, dict[str, str]]:
    start_text = (query.get("start") or [""])[0].strip() or EARLIEST_START
    end_text = (query.get("end") or [""])[0].strip() or today_ymd()
    start_day = parse_ymd(start_text)
    end_day = parse_ymd(end_text)
    if start_day is None or end_day is None:
        return 400, {"error": "start and end must be YYYY-MM-DD"}
    if start_day.isoformat() < EARLIEST_START:
        return 400, {"error": "start may not be earlier than 2026-04-01"}
    if end_day < start_day:
        return 400, {"error": "end must be on or after start"}
    return start_day.isoformat(), end_day.isoformat()


def draft_response(path: str, headers) -> tuple[int, dict[str, Any], str]:
    denied = authorize(headers)
    if denied is not None:
        status, body = denied
        return status, body, "no-store"
    query = parse_qs(urlparse(path).query, keep_blank_values=True)
    window = resolve_window(query)
    if isinstance(window[0], int):
        return int(window[0]), window[1], "no-store"
    start, end = window
    cached = _CACHE.get(cache_key(start, end))
    if isinstance(cached, dict):
        return 200, allow_response(cached), f"private, max-age={CACHE_SECONDS}"
    report = build_report(get_db(), start, end)
    _CACHE.put(cache_key(start, end), report, CACHE_SECONDS)
    return 200, report, f"private, max-age={CACHE_SECONDS}"


def write_json(req: BaseHTTPRequestHandler, status: int, payload: dict[str, Any], cache_control: str) -> None:
    body = json.dumps(payload).encode("utf-8")
    req.send_response(status)
    req.send_header("Content-Type", "application/json; charset=utf-8")
    req.send_header("Cache-Control", cache_control)
    req.send_header("Vary", "Authorization")
    req.send_header("Content-Length", str(len(body)))
    req.end_headers()
    req.wfile.write(body)


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            status, payload, cache_control = draft_response(self.path, self.headers)
        except Exception as exc:
            print(f"buffalo_override_draft_failed {type(exc).__name__}")
            status, payload, cache_control = 500, {"error": "draft report failed"}, "no-store"
        write_json(self, status, payload, cache_control)

    def do_POST(self):
        write_json(self, 405, {"error": "read only"}, "no-store")

    def do_PUT(self):
        write_json(self, 405, {"error": "read only"}, "no-store")

    def do_PATCH(self):
        write_json(self, 405, {"error": "read only"}, "no-store")

    def do_DELETE(self):
        write_json(self, 405, {"error": "read only"}, "no-store")
