# -*- coding: utf-8 -*-

"""Website Funnel metric family.

Lead = a completed form submit (America/New_York):
- Calculator: estimate_submit (name/phone/email in contact-complete)
- /contact-me: wix_form_submit (complete Submit)
- /contact-me counts as a completed form.
- Not a CRM contact. Not a pageview.

Scoreboard: sessions → start → completed form.

Primary:
1. Completed form — volume. Goal: baseline pending (14-day).
2. Sessions → completed form — completed_forms / sessions. Goal 2%.
3. Start → completed form — calculator-only:
   estimate_submit / estimate_start. Goal 25%.
   contact-me has no start; it is in volume and sessions→completed form only.
4. Page contribution — share of completed forms by first page_group.
   No % goal.

Secondary (diagnostic only, not scored this week):
- address-complete and bill-complete drop-off
- sessions → start by surface (site 8%, home 6%, city 12%,
  ny-incentives 10%, calculator-direct 70%)

Warehouse: FIRESTORE_DATABASE_ID collection web_funnel_daily_v1,
one doc per America/New_York date (id YYYY-MM-DD).

Yesterday snapshot (8:00 America/New_York routine):
- GET /api/website_funnel_yesterday reads one daily doc.
- Prefer write first: GET /api/web_funnel_rollup (yesterday NY).
- Safety net: if the daily doc is missing or ga4 is not "ok",
  yesterday auto-calls the same in-process rollup_day as
  /api/web_funnel_rollup, then re-reads. It does not invent counts.
  auto_rollup / auto_rollup_reason / auto_rollup_wrote report that.
- Lead for that payload is estimate_submit only (calculator / wny).
- Monthly scoreboard still includes /contact-me wix_form_submit.
- Missing doc or ga4 not_configured/failed after that attempt →
  ready=false and nulls. Do not invent counts. Do not treat a
  missing source as 0 traffic.

Cost rules:
- Dashboard month view reads ≤31 daily docs.
- Yesterday read is one document get / get_all. No collection stream.
- Rollup pulls optional GA4 event counts for one NY day.
- Does not read CRM opportunity or contact collections.
- Not on warm_cache. Not hourly.

GA4 (optional):
- Measurement ID G-V02RZFR4SZ (locked). Property 408492342 / stream G-V02RZFR4SZ.
- Yadmada G-VTL7ZW6NPN is on the same property; host allowlist drops it.
- Env GA4_PROPERTY_ID = numeric property id (required to pull traffic).
- Env GA4_SERVICE_ACCOUNT_JSON optional; else FIREBASE_SERVICE_ACCOUNT_JSON.
- If creds/property are missing, write nulls and set ga4="not_configured".
  Do not fake traffic.
- Hold page_view (do not switch sessions to session_start).
- One runReport per day. Dimensions: eventName + pagePath + hostName only.
  Do not request pageLocation (pagePath + pageLocation together zeros some days).

Host / QA exclusions (lock):
- Allowlist only: www.happyslr.com, happyslr.com, wny.happyslr.com.
  Drop Vercel preview hosts, localhost, yadmada.com, gtm-msr.appspot.com,
  everything else.
- Drop events where debug_mode is true (dimension or pageLocation).
- Drop events where traffic_type=internal or URL/session flag internal=1
  (pageLocation query or dimension, if present).
- debug_mode and traffic_type are not standard Data API dimensions.
  pageLocation can see ?internal=1 when Designer adds that live flag.
  Do not invent a tester IP list.
- visits_total = page_view on www.happyslr.com + happyslr.com.
- visits_wny = page_view on wny.happyslr.com (kept for older days).
- visits_calculator = page_view. Before CALCULATOR_CUTOVER_DATE this
  equals visits_wny. On and after that date it is page_view on
  www.happyslr.com with pagePath /estimate. Same unit every day
  (visits_calculator_unit = page_views). Not the GA4 sessions metric.
- sessions is kept equal to visits_total (scoreboard / yesterday).
- completed_forms = estimate_submit + wix_form_submit after those filters.
  Preview-host QA forms (Aug 19 estimate_* on *.vercel.app) do not count.
"""

from __future__ import annotations

import json
import os
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from google.cloud import firestore
from google.oauth2 import service_account

METRIC_NAME = "Website Funnel"
TIMEZONE_NAME = "America/New_York"
DAILY_COLLECTION = "web_funnel_daily_v1"

GA4_MEASUREMENT_ID = "G-V02RZFR4SZ"
GA4_PROPERTY_ID = "408492342"
GA4_PROPERTY_ID_ENV = "GA4_PROPERTY_ID"
GA4_SERVICE_ACCOUNT_JSON_ENV = "GA4_SERVICE_ACCOUNT_JSON"
FIREBASE_SERVICE_ACCOUNT_JSON_ENV = "FIREBASE_SERVICE_ACCOUNT_JSON"

HOST_WWW = "www.happyslr.com"
HOST_APEX = "happyslr.com"
HOST_WNY = "wny.happyslr.com"
LIVE_TOTAL_HOSTS = frozenset({HOST_WWW, HOST_APEX})
LIVE_WNY_HOSTS = frozenset({HOST_WNY})
LIVE_FORM_HOSTS = LIVE_TOTAL_HOSTS | LIVE_WNY_HOSTS
EXCLUDED_HOST_EXAMPLES = (
    "yadmada.com",
    "www.yadmada.com",
    "vercel.app",
    "localhost",
    "gtm-msr.appspot.com",
)
GA4_REPORT_DIMENSIONS = ("eventName", "pagePath", "hostName")
# Not standard Data API dimensions today. pageLocation is not requested
# (pagePath + pageLocation together zeros some days). Parser may still
# read pageLocation if a row carries it, including ?internal=1.
GA4_MISSING_EXCLUSION_DIMENSIONS = ("debug_mode", "traffic_type")

PAGE_GROUPS: tuple[str, ...] = (
    "home",
    "city_buffalo",
    "city_rochester",
    "city_syracuse",
    "ny_incentives",
    "calculator",
    "contact_me",
    "other",
)

CITY_LANDER_GROUPS = frozenset({"city_buffalo", "city_rochester", "city_syracuse"})

GA4_EVENT_NAMES: tuple[str, ...] = (
    "page_view",
    "estimate_cta_click",
    "estimate_start",
    "estimate_address_complete",
    "estimate_bill_complete",
    "estimate_submit",
    "wix_form_submit",
)

EVENT_COUNT_FIELDS = {
    "page_view": "sessions",
    "estimate_cta_click": "cta_clicks",
    "estimate_start": "starts",
    "estimate_address_complete": "address_complete",
    "estimate_bill_complete": "bill_complete",
    "estimate_submit": "estimate_submit",
    "wix_form_submit": "wix_form_submits",
}

YESTERDAY_NOT_READY_REASON = "source isn't ready"
YESTERDAY_LEAD_FIELD = "estimate_submit"
YESTERDAY_SCOPE = "calculator"
# wny.happyslr.com started 301-redirecting to www.happyslr.com/estimate
# on 2026-09-09 at 2:32 PM America/New_York. Full ET days on and after
# this date count calculator traffic from www /estimate. Earlier days
# stay on the wny host so pre-cutover rollups do not move.
CALCULATOR_CUTOVER_DATE = "2026-09-10"
CALCULATOR_SITE_BEFORE = "wny.happyslr.com"
CALCULATOR_SITE_AFTER = "www.happyslr.com/estimate"
# page_view eventCount, same grain as visits_wny / visits_total.
# Not the GA4 sessions metric and not session_start.
VISITS_CALCULATOR_UNIT = "page_views"
YESTERDAY_SITE = CALCULATOR_SITE_BEFORE
YESTERDAY_METRIC_FIELDS = (
    "sessions",
    "estimate_start",
    "address_complete",
    "bill_complete",
    "estimate_submit",
    "session_to_submit",
    "start_to_submit",
)
YESTERDAY_READY_GA4 = frozenset({"ok"})
AUTO_ROLLUP_REASON_MISSING_DAILY = "missing_daily"
AUTO_ROLLUP_REASON_GA4_NOT_OK = "ga4_not_ok"

GOAL_SESSION_TO_FORM = 0.02
GOAL_START_TO_FORM = 0.25
GOAL_SESSION_TO_START_SITE = 0.08
GOAL_SESSION_TO_START_HOME = 0.06
GOAL_SESSION_TO_START_CITY = 0.12
GOAL_SESSION_TO_START_NY_INCENTIVES = 0.10
GOAL_SESSION_TO_START_CALCULATOR = 0.70

KPI_NAMES: tuple[str, ...] = (
    "Completed form",
    "Sessions → completed form",
    "Start → completed form",
    "Page contribution",
)
SCOREBOARD = "sessions → start → completed form"

EMPTY_PAGE_BUCKET = {
    "sessions": 0,
    "starts": 0,
    "completed_forms": 0,
}


def get_db() -> firestore.Client:
    creds_json = os.environ.get(FIREBASE_SERVICE_ACCOUNT_JSON_ENV)
    project_id = os.environ.get("GCP_PROJECT_ID")
    database_id = os.environ.get("FIRESTORE_DATABASE_ID")

    if not (creds_json and project_id and database_id):
        missing = [
            k
            for k in (FIREBASE_SERVICE_ACCOUNT_JSON_ENV, "GCP_PROJECT_ID", "FIRESTORE_DATABASE_ID")
            if not os.environ.get(k)
        ]
        raise RuntimeError(f"Missing required env vars: {', '.join(missing)}")

    creds_dict = json.loads(creds_json)
    creds = service_account.Credentials.from_service_account_info(creds_dict)
    return firestore.Client(project=project_id, database=database_id, credentials=creds)


def ny_now() -> datetime:
    return datetime.now(ZoneInfo(TIMEZONE_NAME))


def yesterday_ny_date() -> str:
    return (ny_now().date() - timedelta(days=1)).isoformat()


def parse_date_ymd(value: str | None) -> tuple[int, int, int] | None:
    if not value or not isinstance(value, str):
        return None
    try:
        year, month, day = [int(part) for part in value.strip().split("-")]
        datetime(year, month, day)
        return year, month, day
    except Exception:
        return None


def resolve_query_date(value: str | None) -> str:
    text = compact_str(value).casefold()
    if not text or text == "yesterday":
        return yesterday_ny_date()
    parsed = parse_date_ymd(value)
    if not parsed:
        raise ValueError("Invalid date; expected YYYY-MM-DD or yesterday")
    year, month, day = parsed
    return f"{year:04d}-{month:02d}-{day:02d}"


def ny_calendar_day_window(date_ymd: str) -> dict[str, str]:
    parsed = parse_date_ymd(date_ymd)
    if not parsed:
        raise ValueError("Invalid date; expected YYYY-MM-DD")
    year, month, day = parsed
    tz = ZoneInfo(TIMEZONE_NAME)
    start = datetime(year, month, day, 0, 0, 0, tzinfo=tz)
    end = datetime(year, month, day, 23, 59, 59, 999999, tzinfo=tz)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "timezone": TIMEZONE_NAME,
        "kind": "calendar_day",
    }


def month_dates(year: int, month: int) -> list[str]:
    last = monthrange(year, month)[1]
    return [f"{year:04d}-{month:02d}-{day:02d}" for day in range(1, last + 1)]


def compact_str(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def normalize_host_name(raw: Any) -> str:
    text = compact_str(raw).casefold()
    if not text:
        return ""
    if "://" in text or text.startswith("//"):
        try:
            parsed = urlparse(text if "://" in text else f"https:{text}")
            text = compact_str(parsed.hostname).casefold()
        except Exception:
            text = text.split("/")[0]
    text = text.split("/")[0]
    if "@" in text:
        text = text.split("@")[-1]
    if text.startswith("[") and "]" in text:
        text = text[1 : text.index("]")]
    else:
        text = text.split(":")[0]
    if text.startswith("www.") and text not in LIVE_TOTAL_HOSTS:
        # keep www.happyslr.com as-is; do not promote other www hosts
        pass
    return text.rstrip(".")


def classify_host(raw: Any) -> str:
    """Return total | wny | excluded. Allowlist only — everything else is dropped."""
    host = normalize_host_name(raw)
    if host in LIVE_TOTAL_HOSTS:
        return "total"
    if host in LIVE_WNY_HOSTS:
        return "wny"
    return "excluded"


def _flag_true(values: Any) -> bool:
    if values is None:
        return False
    if isinstance(values, (list, tuple)):
        parts = values
    else:
        parts = [values]
    for raw in parts:
        text = compact_str(raw).casefold()
        if text in {"1", "true", "yes", "on"}:
            return True
    return False


def _is_internal_traffic_type(value: Any) -> bool:
    return compact_str(value).casefold() == "internal"


def path_from_page_location(raw: Any) -> str:
    text = compact_str(raw)
    if not text:
        return ""
    try:
        parsed = urlparse(text if "://" in text else f"https://dummy{text if text.startswith('/') else '/' + text}")
        return parsed.path or "/"
    except Exception:
        return text


def page_location_flags(raw: Any) -> dict[str, bool]:
    """Read URL/session flags from pageLocation. Missing param is not a flag."""
    text = compact_str(raw)
    out = {"internal": False, "debug_mode": False, "traffic_type_internal": False}
    if not text:
        return out
    try:
        parsed = urlparse(text if "://" in text else f"https://dummy{text if text.startswith('/') else '/' + text}")
        query = parse_qs(parsed.query, keep_blank_values=True)
    except Exception:
        return out
    if _flag_true(query.get("internal")):
        out["internal"] = True
    if _flag_true(query.get("debug_mode")) or _flag_true(query.get("debugMode")):
        out["debug_mode"] = True
    traffic = compact_str((query.get("traffic_type") or query.get("trafficType") or [""])[0])
    if _is_internal_traffic_type(traffic):
        out["traffic_type_internal"] = True
    return out


def exclusion_reason(
    *,
    host_name: Any,
    page_location: Any = None,
    debug_mode: Any = None,
    traffic_type: Any = None,
    internal: Any = None,
) -> str | None:
    """Why a row is dropped. Host allowlist first (drops the known Aug 19 preview form)."""
    if classify_host(host_name) == "excluded":
        return "host"
    if _flag_true(debug_mode):
        return "debug_mode"
    if _is_internal_traffic_type(traffic_type) or _flag_true(internal):
        return "internal"
    flags = page_location_flags(page_location)
    if flags["debug_mode"]:
        return "debug_mode"
    if flags["internal"] or flags["traffic_type_internal"]:
        return "internal"
    return None


def empty_by_page() -> dict[str, dict[str, int]]:
    return {group: dict(EMPTY_PAGE_BUCKET) for group in PAGE_GROUPS}


def normalize_page_group(raw: Any) -> str:
    text = compact_str(raw).casefold().replace(" ", "_").replace("-", "_")
    aliases = {
        "home": "home",
        "/": "home",
        "city_buffalo": "city_buffalo",
        "buffalo": "city_buffalo",
        "city_rochester": "city_rochester",
        "rochester": "city_rochester",
        "city_syracuse": "city_syracuse",
        "syracuse": "city_syracuse",
        "ny_incentives": "ny_incentives",
        "nyincentives": "ny_incentives",
        "calculator": "calculator",
        "calculator_direct": "calculator",
        "contact_me": "contact_me",
        "contactme": "contact_me",
        "other": "other",
    }
    if text in aliases:
        return aliases[text]
    return page_group_from_landing(raw)


def landing_path(raw: Any) -> str:
    """Path only, casefolded, query stripped, trailing slash stripped."""
    text = compact_str(raw)
    if not text:
        return ""
    try:
        parsed = urlparse(text if "://" in text else f"https://x{text if text.startswith('/') else '/' + text}")
        path = (parsed.path or "/").casefold()
    except Exception:
        path = text.casefold()
    return path.split("?")[0].rstrip("/") or "/"


def is_estimate_landing_path(raw: Any) -> bool:
    """/estimate, case-insensitive, with a query string or a trailing slash."""
    return landing_path(raw) == "/estimate"


def calculator_cutover_active(date_ymd: str | None) -> bool:
    text = compact_str(date_ymd)
    return bool(text) and text >= CALCULATOR_CUTOVER_DATE


def calculator_site_label(date_ymd: str | None) -> str:
    if calculator_cutover_active(date_ymd):
        return CALCULATOR_SITE_AFTER
    return CALCULATOR_SITE_BEFORE


def month_calculator_site_mode(year: int, month: int) -> str:
    dates = month_dates(year, month)
    before = dates[0] < CALCULATOR_CUTOVER_DATE
    after = dates[-1] >= CALCULATOR_CUTOVER_DATE
    if before and after:
        return "mixed"
    if after:
        return "after"
    return "before"


def calculator_visits_legend(mode: str) -> str:
    if mode == "after":
        return f"{CALCULATOR_SITE_AFTER} visits"
    if mode == "mixed":
        return (
            f"{CALCULATOR_SITE_BEFORE} visits before {CALCULATOR_CUTOVER_DATE}; "
            f"{CALCULATOR_SITE_AFTER} visits after"
        )
    return f"{CALCULATOR_SITE_BEFORE} visits"


def calculator_rate_legend(mode: str) -> str:
    if mode == "after":
        return f"forms completed / {CALCULATOR_SITE_AFTER} visits"
    if mode == "mixed":
        return (
            f"forms completed / calculator visits "
            f"({CALCULATOR_SITE_BEFORE} before {CALCULATOR_CUTOVER_DATE}, "
            f"{CALCULATOR_SITE_AFTER} after)"
        )
    return f"forms completed / {CALCULATOR_SITE_BEFORE} visits"


def visits_chart_meta(mode: str) -> str:
    head = "Total site visits = www.happyslr.com + happyslr.com page views."
    tail = " Forms completed = live-host completed forms. Missing or not-configured days are gaps, not zeros."
    if mode == "after":
        mid = f" {CALCULATOR_SITE_AFTER} visits are the calculator series (page views)."
    elif mode == "mixed":
        mid = (
            f" Calculator visits are {CALCULATOR_SITE_BEFORE} page views before {CALCULATOR_CUTOVER_DATE}"
            f" and {CALCULATOR_SITE_AFTER} page views on and after that date."
        )
    else:
        mid = f" {CALCULATOR_SITE_BEFORE} visits are a separate series."
    return head + mid + tail


def page_group_from_landing(raw: Any) -> str:
    path = landing_path(raw)
    if not path:
        return "other"
    if path in {"/", "/home", "/index", "/index.html"}:
        return "home"
    if "buffalo" in path:
        return "city_buffalo"
    if "rochester" in path:
        return "city_rochester"
    if "syracuse" in path:
        return "city_syracuse"
    if "ny-incentives" in path or "ny_incentives" in path or "nyincentives" in path:
        return "ny_incentives"
    if "contact-me" in path or "contact_me" in path or path.endswith("/contact"):
        return "contact_me"
    if "calculator" in path:
        return "calculator"
    if path == "/estimate":
        return "calculator"
    return "other"


def ratio(numerator: int | None, denominator: int | None) -> float | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return float(numerator) / float(denominator)


def score_vs_goal(value: float | None, goal: float | None, *, higher_is_better: bool = True) -> str:
    if value is None or goal is None:
        return "unknown"
    if higher_is_better:
        return "hit" if value + 1e-12 >= goal else "miss"
    return "hit" if value - 1e-12 <= goal else "miss"


def drop_off(from_count: int | None, to_count: int | None) -> float | None:
    if from_count is None or to_count is None or from_count <= 0:
        return None
    return max(float(from_count - to_count) / float(from_count), 0.0)


def sum_completed_forms(estimate_submit: int | None, wix_form_submits: int | None) -> int | None:
    if estimate_submit is None and wix_form_submits is None:
        return None
    return int(estimate_submit or 0) + int(wix_form_submits or 0)


def ga4_credentials_available() -> bool:
    property_id = compact_str(os.environ.get(GA4_PROPERTY_ID_ENV))
    creds_json = os.environ.get(GA4_SERVICE_ACCOUNT_JSON_ENV) or os.environ.get(FIREBASE_SERVICE_ACCOUNT_JSON_ENV)
    return bool(property_id and creds_json)


def _ga4_not_configured(error: str | None = None) -> dict[str, Any]:
    return {
        "ga4": "not_configured",
        "sessions": None,
        "visits_total": None,
        "visits_wny": None,
        "visits_www_estimate": None,
        "visits_calculator": None,
        "visits_calculator_unit": VISITS_CALCULATOR_UNIT,
        "cta_clicks": None,
        "starts": None,
        "address_complete": None,
        "bill_complete": None,
        "estimate_submit": None,
        "wix_form_submits": None,
        "completed_forms": None,
        "by_page": empty_by_page(),
        "error": error,
        "filters": {
            "hosts": sorted(LIVE_FORM_HOSTS),
            "data_api_missing": list(GA4_MISSING_EXCLUSION_DIMENSIONS),
        },
        "env": {
            "property_id_env": GA4_PROPERTY_ID_ENV,
            "service_account_env": GA4_SERVICE_ACCOUNT_JSON_ENV,
            "service_account_fallback_env": FIREBASE_SERVICE_ACCOUNT_JSON_ENV,
            "measurement_id": GA4_MEASUREMENT_ID,
        },
    }


def _ga4_access_token() -> str | None:
    creds_json = os.environ.get(GA4_SERVICE_ACCOUNT_JSON_ENV) or os.environ.get(FIREBASE_SERVICE_ACCOUNT_JSON_ENV)
    if not creds_json:
        return None
    info = json.loads(creds_json)
    creds = service_account.Credentials.from_service_account_info(
        info,
        scopes=["https://www.googleapis.com/auth/analytics.readonly"],
    )
    try:
        from google.auth.transport.requests import Request

        creds.refresh(Request())
        return creds.token
    except Exception:
        pass
    try:
        import urllib3
        from google.auth.transport.urllib3 import Request as Urllib3Request

        creds.refresh(Urllib3Request(urllib3.PoolManager()))
        return creds.token
    except Exception:
        return None


def fetch_ga4_event_counts(date_ymd: str) -> dict[str, Any]:
    """Pull one NY day's event counts. Never invent traffic if GA4 is missing."""
    if not ga4_credentials_available():
        return _ga4_not_configured()

    property_id = compact_str(os.environ.get(GA4_PROPERTY_ID_ENV))
    token = _ga4_access_token()
    if not token:
        return _ga4_not_configured("ga4_token_refresh_failed")

    import urllib.request

    body = {
        "dateRanges": [{"startDate": date_ymd, "endDate": date_ymd}],
        "dimensions": [{"name": name} for name in GA4_REPORT_DIMENSIONS],
        "metrics": [{"name": "eventCount"}],
        "limit": "100000",
        "dimensionFilter": {
            "filter": {
                "fieldName": "eventName",
                "inListFilter": {"values": list(GA4_EVENT_NAMES)},
            }
        },
    }
    req = urllib.request.Request(
        f"https://analyticsdata.googleapis.com/v1beta/properties/{property_id}:runReport",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            report = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return _ga4_not_configured(f"ga4_run_report_failed: {exc}")

    parsed_rows = parse_ga4_report_rows(report, GA4_REPORT_DIMENSIONS)
    out = summarize_ga4_event_rows(parsed_rows)
    out["env"] = {
        "property_id_env": GA4_PROPERTY_ID_ENV,
        "service_account_env": GA4_SERVICE_ACCOUNT_JSON_ENV,
        "service_account_fallback_env": FIREBASE_SERVICE_ACCOUNT_JSON_ENV,
        "measurement_id": GA4_MEASUREMENT_ID,
        "property_id_set": True,
    }
    return out


def parse_ga4_report_rows(report: dict[str, Any] | None, dimension_names: tuple[str, ...] | list[str]) -> list[dict[str, Any]]:
    names = [compact_str(name) for name in dimension_names]
    rows: list[dict[str, Any]] = []
    for row in (report or {}).get("rows") or []:
        dims = [cell.get("value") for cell in (row.get("dimensionValues") or [])]
        mets = [cell.get("value") for cell in (row.get("metricValues") or [])]
        values = {names[i]: compact_str(dims[i]) for i in range(min(len(names), len(dims)))}
        try:
            count = int(float(mets[0] if mets else 0))
        except Exception:
            count = 0
        rows.append(
            {
                "event_name": values.get("eventName", ""),
                "page_path": values.get("pagePath", ""),
                "host_name": values.get("hostName", ""),
                "page_location": values.get("pageLocation", ""),
                "debug_mode": values.get("debug_mode") or values.get("customEvent:debug_mode"),
                "traffic_type": values.get("traffic_type") or values.get("customEvent:traffic_type"),
                "internal": values.get("internal") or values.get("customEvent:internal"),
                "count": count,
            }
        )
    return rows


def summarize_ga4_event_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply host allowlist + debug/internal flags. Never invent traffic."""
    totals = {field: 0 for field in EVENT_COUNT_FIELDS.values()}
    visits_total = 0
    visits_wny = 0
    visits_www_estimate = 0
    by_page = empty_by_page()
    dropped = {"host": 0, "debug_mode": 0, "internal": 0}

    for row in rows or []:
        event_name = compact_str(row.get("event_name"))
        page_path = compact_str(row.get("page_path"))
        host_name = compact_str(row.get("host_name"))
        page_location = compact_str(row.get("page_location"))
        if not page_path:
            page_path = path_from_page_location(page_location)
        try:
            count = int(row.get("count") or 0)
        except Exception:
            count = 0
        reason = exclusion_reason(
            host_name=host_name,
            page_location=page_location,
            debug_mode=row.get("debug_mode"),
            traffic_type=row.get("traffic_type"),
            internal=row.get("internal"),
        )
        if reason:
            dropped[reason] = dropped.get(reason, 0) + count
            continue
        field = EVENT_COUNT_FIELDS.get(event_name)
        if not field:
            continue
        host_kind = classify_host(host_name)
        if event_name == "page_view":
            if host_kind == "total":
                visits_total += count
                totals["sessions"] += count
                if normalize_host_name(host_name) == HOST_WWW and is_estimate_landing_path(page_path):
                    visits_www_estimate += count
            elif host_kind == "wny":
                visits_wny += count
        else:
            totals[field] = totals.get(field, 0) + count
        group = page_group_from_landing(page_path)
        bucket = by_page.setdefault(group, dict(EMPTY_PAGE_BUCKET))
        if event_name == "page_view" and host_kind == "total":
            bucket["sessions"] += count
        elif field == "starts":
            bucket["starts"] += count
        elif field in {"estimate_submit", "wix_form_submits"}:
            bucket["completed_forms"] += count

    estimate_submit = totals.get("estimate_submit", 0)
    wix_form_submits = totals.get("wix_form_submits", 0)
    return {
        "ga4": "ok",
        "sessions": visits_total,
        "visits_total": visits_total,
        "visits_wny": visits_wny,
        "visits_www_estimate": visits_www_estimate,
        "visits_calculator_unit": VISITS_CALCULATOR_UNIT,
        "cta_clicks": totals.get("cta_clicks", 0),
        "starts": totals.get("starts", 0),
        "address_complete": totals.get("address_complete", 0),
        "bill_complete": totals.get("bill_complete", 0),
        "estimate_submit": estimate_submit,
        "wix_form_submits": wix_form_submits,
        "completed_forms": sum_completed_forms(estimate_submit, wix_form_submits),
        "by_page": by_page,
        "dropped": dropped,
        "error": None,
        "filters": {
            "hosts": sorted(LIVE_FORM_HOSTS),
            "visits_total_hosts": sorted(LIVE_TOTAL_HOSTS),
            "visits_wny_hosts": sorted(LIVE_WNY_HOSTS),
            "data_api_dimensions": list(GA4_REPORT_DIMENSIONS),
            "data_api_missing": list(GA4_MISSING_EXCLUSION_DIMENSIONS),
            "page_view_held": True,
        },
    }


def normalize_by_page(raw: dict[str, Any] | None) -> dict[str, dict[str, int | None]]:
    out = empty_by_page()
    for group in PAGE_GROUPS:
        bucket = (raw or {}).get(group) or {}
        completed = bucket.get("completed_forms")
        if completed is None:
            completed = bucket.get("estimate_submit")
            if completed is None:
                completed = 0
                if bucket.get("wix_form_submits") is not None:
                    completed += int(bucket.get("wix_form_submits") or 0)
        out[group] = {
            "sessions": bucket.get("sessions"),
            "starts": bucket.get("starts"),
            "completed_forms": completed,
        }
        for key in ("sessions", "starts", "completed_forms"):
            if out[group][key] is None:
                continue
            out[group][key] = int(out[group][key] or 0)
    return out


def resolve_visits_calculator(date_ymd: str, ga4: dict[str, Any]) -> int | None:
    """Combined calculator page views. Pre-cutover = visits_wny. After = www /estimate."""
    if compact_str(ga4.get("ga4")) != "ok":
        return None
    if calculator_cutover_active(date_ymd):
        if "visits_www_estimate" not in ga4 or ga4.get("visits_www_estimate") is None:
            return None
        return int(ga4.get("visits_www_estimate") or 0)
    if ga4.get("visits_wny") is None:
        return None
    return int(ga4.get("visits_wny") or 0)


def visits_calculator_from_doc(doc: dict[str, Any] | None, date_ymd: str) -> int | None:
    """Read the stored field. Pre-cutover docs written before the field existed use visits_wny."""
    if not doc:
        return None
    if doc.get("visits_calculator") is not None:
        return _optional_int(doc.get("visits_calculator"))
    if date_ymd < CALCULATOR_CUTOVER_DATE:
        return _optional_int(doc.get("visits_wny"))
    return None


def build_daily_doc(date_ymd: str, ga4: dict[str, Any]) -> dict[str, Any]:
    ga4_status = compact_str(ga4.get("ga4")) or "not_configured"
    estimate_submit = ga4.get("estimate_submit")
    wix_form_submits = ga4.get("wix_form_submits")
    completed = ga4.get("completed_forms")
    if completed is None:
        completed = sum_completed_forms(estimate_submit, wix_form_submits)
    visits_total = ga4.get("visits_total")
    visits_wny = ga4.get("visits_wny")
    sessions = visits_total if visits_total is not None else ga4.get("sessions")
    return {
        "date": date_ymd,
        "sessions": sessions,
        "visits_total": visits_total,
        "visits_wny": visits_wny,
        "visits_calculator": resolve_visits_calculator(date_ymd, ga4),
        "visits_calculator_unit": VISITS_CALCULATOR_UNIT,
        "cta_clicks": ga4.get("cta_clicks"),
        "starts": ga4.get("starts"),
        "address_complete": ga4.get("address_complete"),
        "bill_complete": ga4.get("bill_complete"),
        "estimate_submit": estimate_submit,
        "wix_form_submits": wix_form_submits,
        "completed_forms": completed,
        "by_page": normalize_by_page(ga4.get("by_page")),
        "ga4": ga4_status,
        "ga4_error": ga4.get("error"),
        "measurement_id": GA4_MEASUREMENT_ID,
        "filters": ga4.get("filters"),
        "dropped": ga4.get("dropped"),
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def rollup_day(db: firestore.Client, date_ymd: str | None = None) -> dict[str, Any]:
    date_key = date_ymd or yesterday_ny_date()
    if not parse_date_ymd(date_key):
        raise ValueError("Invalid date; expected YYYY-MM-DD")
    ga4 = fetch_ga4_event_counts(date_key)
    doc = build_daily_doc(date_key, ga4)
    db.collection(DAILY_COLLECTION).document(date_key).set(doc, merge=True)
    return {"wrote": True, "collection": DAILY_COLLECTION, "id": date_key, "doc": doc}


def read_month_docs(db: firestore.Client, year: int, month: int) -> list[dict[str, Any]]:
    dates = month_dates(year, month)
    refs = [db.collection(DAILY_COLLECTION).document(day) for day in dates]
    docs: list[dict[str, Any]] = []
    for i in range(0, len(refs), 300):
        for snap in db.get_all(refs[i : i + 300]):
            if not snap.exists:
                continue
            data = snap.to_dict() or {}
            data["date"] = compact_str(data.get("date") or snap.id)
            docs.append(data)
    docs.sort(key=lambda row: row.get("date") or "")
    return docs


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def read_daily_doc(db: firestore.Client, date_ymd: str) -> dict[str, Any] | None:
    """Read exactly one web_funnel_daily_v1 doc. No collection stream."""
    date_key = resolve_query_date(date_ymd)
    ref = db.collection(DAILY_COLLECTION).document(date_key)
    snaps = list(db.get_all([ref]))
    if not snaps:
        return None
    snap = snaps[0]
    if not snap.exists:
        return None
    data = snap.to_dict() or {}
    data["date"] = compact_str(data.get("date") or snap.id or date_key)
    return data


def daily_doc_is_ready(doc: dict[str, Any] | None) -> bool:
    if not doc:
        return False
    ga4 = compact_str(doc.get("ga4")).casefold()
    return ga4 in YESTERDAY_READY_GA4


def autorollup_reason_for_doc(doc: dict[str, Any] | None) -> str | None:
    """Why yesterday should call rollup_day. None when daily ga4 is already ok."""
    if not doc:
        return AUTO_ROLLUP_REASON_MISSING_DAILY
    if not daily_doc_is_ready(doc):
        return AUTO_ROLLUP_REASON_GA4_NOT_OK
    return None


def empty_yesterday_metrics() -> dict[str, None]:
    return {field: None for field in YESTERDAY_METRIC_FIELDS}


def build_day_snapshot(doc: dict[str, Any] | None, date_ymd: str) -> dict[str, Any]:
    date_key = resolve_query_date(date_ymd)
    window = ny_calendar_day_window(date_key)
    ga4 = compact_str((doc or {}).get("ga4")) or ("missing" if not doc else "unknown")
    ready = daily_doc_is_ready(doc)
    metrics = empty_yesterday_metrics()
    if ready and doc is not None:
        sessions = _optional_int(doc.get("sessions"))
        estimate_start = _optional_int(doc.get("estimate_start"))
        if estimate_start is None:
            estimate_start = _optional_int(doc.get("starts"))
        address_complete = _optional_int(doc.get("address_complete"))
        bill_complete = _optional_int(doc.get("bill_complete"))
        estimate_submit = _optional_int(doc.get("estimate_submit"))
        metrics.update(
            {
                "sessions": sessions,
                "estimate_start": estimate_start,
                "address_complete": address_complete,
                "bill_complete": bill_complete,
                "estimate_submit": estimate_submit,
                "session_to_submit": ratio(estimate_submit, sessions),
                "start_to_submit": ratio(estimate_submit, estimate_start),
            }
        )
    payload = {
        "ready": ready,
        "reason": None if ready else YESTERDAY_NOT_READY_REASON,
        "metric": METRIC_NAME,
        "scope": YESTERDAY_SCOPE,
        "site": calculator_site_label(date_key),
        "timezone": TIMEZONE_NAME,
        "date": date_key,
        "window": window,
        "lead": metrics["estimate_submit"],
        "lead_field": YESTERDAY_LEAD_FIELD,
        "ga4": ga4 if doc else "missing",
        "collection": DAILY_COLLECTION,
        "reads": {"collection": DAILY_COLLECTION, "ids": [date_key], "method": "get_all", "count": 1},
        "auto_rollup": False,
        "auto_rollup_reason": None,
        "auto_rollup_wrote": False,
        "routine": {
            "when": "08:00 America/New_York",
            "write": "/api/web_funnel_rollup",
            "read": "/api/website_funnel_yesterday",
            "note": "8am should hit rollup for yesterday first. This read auto-rollups when the daily doc is missing or ga4 is not ok, then re-reads. Counts are never invented.",
        },
        "contract": {
            "lead": YESTERDAY_LEAD_FIELD,
            "lead_definition": "Calculator contact-complete only (estimate_submit). Monthly scoreboard still counts /contact-me wix_form_submit.",
            "window": "America/New_York 00:00–23:59 calendar day, not rolling 24h, not UTC day.",
            "not_ready": "Missing daily doc or ga4 not_configured/failed returns HTTP 200, ready=false, null metrics. Counts are never invented.",
        },
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    payload.update(metrics)
    payload["starts"] = metrics["estimate_start"]
    payload["session→submit"] = metrics["session_to_submit"]
    payload["start→submit"] = metrics["start_to_submit"]
    return payload


def compute_day_snapshot(db: firestore.Client, date_ymd: str | None = None) -> dict[str, Any]:
    date_key = resolve_query_date(date_ymd)
    doc = read_daily_doc(db, date_key)
    reason = autorollup_reason_for_doc(doc)
    auto_rollup = False
    auto_rollup_wrote = False
    if reason:
        auto_rollup = True
        try:
            rollup = rollup_day(db, date_key)
            auto_rollup_wrote = bool((rollup or {}).get("wrote"))
        except Exception:
            auto_rollup_wrote = False
        doc = read_daily_doc(db, date_key)
    payload = build_day_snapshot(doc, date_key)
    payload["auto_rollup"] = auto_rollup
    payload["auto_rollup_reason"] = reason
    payload["auto_rollup_wrote"] = auto_rollup_wrote
    return payload


def _sum_optional(values: list[Any]) -> int | None:
    present = [int(v) for v in values if v is not None]
    if not present and all(v is None for v in values):
        return None
    return sum(present)


def chart_day_from_doc(doc: dict[str, Any] | None, date_ymd: str) -> dict[str, Any]:
    """Host-split chart row. Missing/not_configured/pre-split docs are nulls, not zeros."""
    date_key = compact_str((doc or {}).get("date") or date_ymd)
    empty = {
        "date": date_key,
        "visits_total": None,
        "visits_wny": None,
        "visits_calculator": None,
        "completed_forms": None,
    }
    if not doc:
        return empty
    ga4 = compact_str(doc.get("ga4")).casefold()
    if ga4 != "ok":
        return empty
    if doc.get("visits_total") is None and doc.get("visits_wny") is None:
        return empty
    return {
        "date": date_key,
        "visits_total": _optional_int(doc.get("visits_total")),
        "visits_wny": _optional_int(doc.get("visits_wny")),
        "visits_calculator": visits_calculator_from_doc(doc, date_key),
        "completed_forms": _optional_int(doc.get("completed_forms")),
    }


def month_chart_days(docs: list[dict[str, Any]], *, year: int, month: int) -> list[dict[str, Any]]:
    by_date = {compact_str(row.get("date")): row for row in docs if compact_str(row.get("date"))}
    return [chart_day_from_doc(by_date.get(day), day) for day in month_dates(year, month)]


def cumulative_form_ratios(days: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Running month ratios. Divide-by-zero is null. Null days stay gaps and do not add 0 traffic."""
    cum_forms = 0
    cum_total = 0
    cum_wny = 0
    cum_calc = 0
    out: list[dict[str, Any]] = []
    for row in days or []:
        date_key = compact_str(row.get("date"))
        visits_total = row.get("visits_total")
        visits_wny = row.get("visits_wny")
        visits_calc = row.get("visits_calculator")
        if visits_calc is None and date_key < CALCULATOR_CUTOVER_DATE:
            visits_calc = visits_wny
        completed = row.get("completed_forms")
        if visits_total is None and visits_wny is None:
            out.append(
                {
                    "date": date_key,
                    "forms_over_wny": None,
                    "forms_over_calculator": None,
                    "forms_over_total": None,
                }
            )
            continue
        if completed is not None:
            cum_forms += int(completed)
        if visits_total is not None:
            cum_total += int(visits_total)
        if visits_wny is not None:
            cum_wny += int(visits_wny)
        if visits_calc is not None:
            cum_calc += int(visits_calc)
        out.append(
            {
                "date": date_key,
                "forms_over_wny": ratio(cum_forms, cum_wny),
                "forms_over_calculator": ratio(cum_forms, cum_calc),
                "forms_over_total": ratio(cum_forms, cum_total),
            }
        )
    return out


def _funnel_patch_module():
    import importlib.util
    import sys

    name = "hs_funnel_test_address_for_website_funnel"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / "funnel_test_address.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def lead_counts_for_docs(
    db: Any, docs: list[dict[str, Any]], dates: list[str], today: str
) -> tuple[dict[str, int | None], dict[str, str]]:
    """Lead count per elapsed NY day: stored leads_named_fills, else live named fills.

    One bounded range query for the days missing the stored field. Never GA4 forms.
    """
    patch = _funnel_patch_module()
    by_date = {compact_str(row.get("date")): row for row in docs if compact_str(row.get("date"))}
    elapsed = [day for day in dates if day <= today]
    missing = [day for day in elapsed if (by_date.get(day) or {}).get("leads_named_fills") is None]
    counts: dict[str, int] = {}
    ok = not missing
    if missing and db is not None:
        counts, ok = patch.live_named_fill_counts_by_day(db, min(missing), max(missing))
    leads: dict[str, int | None] = {}
    sources: dict[str, str] = {}
    for day in elapsed:
        leads[day], sources[day] = patch.leads_for_day(by_date.get(day), day, counts, ok)
    return leads, sources


def aggregate_daily_docs(
    docs: list[dict[str, Any]],
    *,
    year: int,
    month: int,
    as_of: date | None = None,
    leads_by_day: dict[str, int | None] | None = None,
    lead_sources: dict[str, str] | None = None,
) -> dict[str, Any]:
    dates = month_dates(year, month)
    present = {compact_str(row.get("date")) for row in docs if compact_str(row.get("date"))}
    today = (as_of or datetime.now(ZoneInfo(TIMEZONE_NAME)).date()).isoformat()
    missing = [day for day in dates if day not in present and day <= today]
    future = [day for day in dates if day > today]
    ga4_statuses = [compact_str(row.get("ga4")) or "unknown" for row in docs]
    if not docs:
        ga4_status = "missing_docs"
    elif all(status == "not_configured" for status in ga4_statuses):
        ga4_status = "not_configured"
    elif any(status == "not_configured" for status in ga4_statuses) or any(status != "ok" for status in ga4_statuses):
        ga4_status = "partial"
    else:
        ga4_status = "ok"

    estimate_submit = _sum_optional([row.get("estimate_submit") for row in docs])
    wix_form_submits = _sum_optional([row.get("wix_form_submits") for row in docs])
    completed_forms = _sum_optional([row.get("completed_forms") for row in docs])
    if completed_forms is None:
        completed_forms = sum_completed_forms(estimate_submit, wix_form_submits)

    visits_total = _sum_optional([row.get("visits_total") for row in docs])
    visits_wny = _sum_optional([row.get("visits_wny") for row in docs])
    visits_calculator = _sum_optional(
        [visits_calculator_from_doc(row, compact_str(row.get("date"))) for row in docs]
    )
    sessions = _sum_optional([row.get("sessions") for row in docs])
    totals = {
        "sessions": sessions,
        "visits_total": visits_total,
        "visits_wny": visits_wny,
        "visits_calculator": visits_calculator,
        "visits_calculator_unit": VISITS_CALCULATOR_UNIT,
        "cta_clicks": _sum_optional([row.get("cta_clicks") for row in docs]),
        "starts": _sum_optional([row.get("starts") for row in docs]),
        "address_complete": _sum_optional([row.get("address_complete") for row in docs]),
        "bill_complete": _sum_optional([row.get("bill_complete") for row in docs]),
        "estimate_submit": estimate_submit,
        "wix_form_submits": wix_form_submits,
        "completed_forms": completed_forms,
    }
    days = month_chart_days(docs, year=year, month=month)
    running = cumulative_form_ratios(days)

    by_page = empty_by_page()
    for row in docs:
        page_map = normalize_by_page(row.get("by_page"))
        for group in PAGE_GROUPS:
            bucket = page_map.get(group) or {}
            for key in ("sessions", "starts", "completed_forms"):
                if bucket.get(key) is None:
                    continue
                by_page[group][key] += int(bucket.get(key) or 0)

    session_to_form = ratio(totals["completed_forms"], totals["sessions"])
    start_to_form = ratio(totals["estimate_submit"], totals["starts"])
    session_to_start = ratio(totals["starts"], totals["sessions"])

    def group_rate(group: str) -> float | None:
        bucket = by_page.get(group) or {}
        return ratio(bucket.get("starts"), bucket.get("sessions"))

    city_starts = sum(int((by_page[g].get("starts") or 0)) for g in CITY_LANDER_GROUPS)
    city_sessions = sum(int((by_page[g].get("sessions") or 0)) for g in CITY_LANDER_GROUPS)
    city_rate = ratio(city_starts, city_sessions)

    page_share: dict[str, float | None] = {}
    form_total = totals["completed_forms"] or 0
    for group in PAGE_GROUPS:
        count = int((by_page[group].get("completed_forms") or 0))
        page_share[group] = (count / form_total) if form_total > 0 else None

    lead_values = list((leads_by_day or {}).values())
    if leads_by_day is not None and lead_values and all(v is not None for v in lead_values):
        leads_total = sum(int(v) for v in lead_values)
    else:
        leads_total = None
    for row in days:
        if leads_by_day is not None and row.get("date") in leads_by_day:
            row["leads_named_fills"] = leads_by_day.get(row.get("date"))
    totals["leads_named_fills"] = leads_total

    notes = [
        "Lead = server-side named fills (web_funnel_named_fills_v1). Older daily docs without "
        "leads_named_fills count live named fills for that day. GA4 completed forms are a separate GA4 metric.",
        "Scoreboard is sessions → start → completed form.",
        "/contact-me completed submits are GA4 form submits; leads are server-side named fills.",
        "Start → completed form is calculator-only (estimate_submit / estimate_start). contact-me has no start.",
        "Volume goal for completed form is baseline pending until a 14-day baseline exists.",
        "Sessions → start by surface and address/bill drop-off are diagnostic only and are not scored this week.",
    ]
    if not docs:
        notes.append("No daily warehouse docs for this month. Run /api/web_funnel_rollup.")
    elif missing:
        notes.append(
            f"Missing {len(missing)} daily warehouse doc(s): {', '.join(missing[:8])}{'…' if len(missing) > 8 else ''}."
        )
    if future:
        notes.append(
            f"{len(future)} later day(s) in this month have not happened yet and are not missing warehouse docs."
        )
    if ga4_status == "not_configured":
        notes.append("GA4 is not_configured. Session/start/completed-form counts are null — traffic was not faked.")
    elif ga4_status == "partial":
        notes.append("Some daily docs have ga4=not_configured or are incomplete.")
    if any(day.get("visits_total") is None and day.get("visits_wny") is None for day in days):
        notes.append(
            "Charts use host-split daily fields (visits_total / visits_wny / completed_forms). "
            "Days without a host-split rollup are gaps, not zeros. Re-run /api/web_funnel_rollup?date=YYYY-MM-DD."
        )

    kpis = {
        "leads_named_fills": {
            "name": "Leads (named fills)",
            "value": leads_total,
            "goal": None,
            "goal_label": "baseline pending",
            "status": "baseline_pending",
        },
        "completed_form": {
            "name": "Completed form",
            "value": totals["completed_forms"],
            "goal": None,
            "goal_label": "baseline pending",
            "status": "baseline_pending",
        },
        "sessions_to_completed_form": {
            "name": "Sessions → completed form",
            "value": session_to_form,
            "goal": GOAL_SESSION_TO_FORM,
            "goal_label": "2%",
            "status": score_vs_goal(session_to_form, GOAL_SESSION_TO_FORM),
        },
        "start_to_completed_form": {
            "name": "Start → completed form",
            "value": start_to_form,
            "goal": GOAL_START_TO_FORM,
            "goal_label": "25%",
            "status": score_vs_goal(start_to_form, GOAL_START_TO_FORM),
            "scope": "calculator_only",
            "formula": "estimate_submit / estimate_start",
        },
        "page_contribution": {
            "name": "Page contribution",
            "value": page_share,
            "goal": None,
            "goal_label": "no % goal",
            "status": "informational",
        },
    }

    secondary = {
        "address_complete": {
            "name": "Address complete",
            "value": totals["address_complete"],
            "rate_from_start": ratio(totals["address_complete"], totals["starts"]),
            "drop_off_from_start": drop_off(totals["starts"], totals["address_complete"]),
            "scored": False,
        },
        "bill_complete": {
            "name": "Bill complete",
            "value": totals["bill_complete"],
            "rate_from_start": ratio(totals["bill_complete"], totals["starts"]),
            "drop_off_from_address": drop_off(totals["address_complete"], totals["bill_complete"]),
            "scored": False,
        },
        "sessions_to_start": {
            "name": "Sessions → start",
            "value": session_to_start,
            "scored": False,
            "note": "Diagnostic only. Not scored this week.",
            "by_surface": {
                "site": {"value": session_to_start, "goal": GOAL_SESSION_TO_START_SITE, "goal_label": "8%"},
                "home": {"value": group_rate("home"), "goal": GOAL_SESSION_TO_START_HOME, "goal_label": "6%"},
                "city_landers": {"value": city_rate, "goal": GOAL_SESSION_TO_START_CITY, "goal_label": "12%"},
                "ny_incentives": {
                    "value": group_rate("ny_incentives"),
                    "goal": GOAL_SESSION_TO_START_NY_INCENTIVES,
                    "goal_label": "10%",
                },
                "calculator_direct": {
                    "value": group_rate("calculator"),
                    "goal": GOAL_SESSION_TO_START_CALCULATOR,
                    "goal_label": "70%",
                },
            },
        },
    }

    return {
        "metric": METRIC_NAME,
        "timezone": TIMEZONE_NAME,
        "year": year,
        "month": month,
        "collection": DAILY_COLLECTION,
        "days_requested": len(dates),
        "days_present": len(present),
        "missing_dates": missing,
        "future_dates": future,
        "ga4": ga4_status,
        "totals": totals,
        "days": days,
        "running": running,
        "kpis": kpis,
        "secondary": secondary,
        "by_page": by_page,
        "notes": notes,
        "scoreboard": SCOREBOARD,
        "goals": {
            "completed_form": "baseline pending",
            "sessions_to_completed_form": "2%",
            "start_to_completed_form": "25%",
            "page_contribution": "no % goal",
            "sessions_to_start_diagnostic": {
                "site": "8%",
                "home": "6%",
                "city_landers": "12%",
                "ny_incentives": "10%",
                "calculator_direct": "70%",
            },
        },
        "contract": {
            "lead_definition": (
                "Completed form submit: estimate_submit (calculator contact-complete) "
                "plus wix_form_submit (/contact-me complete Submit)."
            ),
            "contact_me": "Counts as a completed form in volume and sessions → completed form.",
            "scoreboard": SCOREBOARD,
            "start_to_form": "Calculator-only: estimate_submit / estimate_start. contact-me excluded from numerator.",
            "warehouse": DAILY_COLLECTION,
            "ga4_measurement_id": GA4_MEASUREMENT_ID,
            "ga4_property_id": GA4_PROPERTY_ID,
            "ga4_env": [GA4_PROPERTY_ID_ENV, GA4_SERVICE_ACCOUNT_JSON_ENV, FIREBASE_SERVICE_ACCOUNT_JSON_ENV],
            "visits_total": "page_view on www.happyslr.com + happyslr.com after host allowlist",
            "visits_wny": "page_view on wny.happyslr.com after host allowlist",
            "visits_calculator": (
                "page_view eventCount. Before "
                + CALCULATOR_CUTOVER_DATE
                + " ET this equals visits_wny. On and after that date it is page_view on www.happyslr.com "
                "with pagePath /estimate (case-insensitive, optional trailing slash or query string)."
            ),
            "visits_calculator_unit": VISITS_CALCULATOR_UNIT,
            "calculator_cutover_date": CALCULATOR_CUTOVER_DATE,
            "calculator_site_before": CALCULATOR_SITE_BEFORE,
            "calculator_site_after": CALCULATOR_SITE_AFTER,
            "sessions": "Same as visits_total. page_view eventCount held; not session_start.",
            "completed_forms": "estimate_submit + wix_form_submit on live hosts only, after debug/internal filters.",
            "exclusions": {
                "hosts": sorted(LIVE_FORM_HOSTS),
                "drop": ["*.vercel.app", "localhost", "yadmada.com", "gtm-msr.appspot.com", "everything else"],
                "debug_mode": "Dropped when present on the row or pageLocation. Not a standard Data API dimension.",
                "internal": "Dropped when traffic_type=internal or internal=1. pageLocation can see ?internal=1. traffic_type is not a standard Data API dimension.",
                "data_api_missing": list(GA4_MISSING_EXCLUSION_DIMENSIONS),
                "no_tester_ip_list": True,
            },
        },
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def backfill_elapsed_days(db: firestore.Client, dates: list[str], present: set[str], *, today: str, limit: int = 3) -> list[str]:
    """Write the existing daily rollup for elapsed days that have no doc yet."""
    filled: list[str] = []
    for day in dates:
        if day in present or day > today:
            continue
        if len(filled) >= limit:
            break
        rollup_day(db, day)
        filled.append(day)
    return filled


def compute_month(db: firestore.Client, *, year: int, month: int, backfill: bool = False) -> dict[str, Any]:
    docs = read_month_docs(db, year, month)
    today = datetime.now(ZoneInfo(TIMEZONE_NAME)).date().isoformat()
    if backfill:
        present = {compact_str(row.get("date")) for row in docs if compact_str(row.get("date"))}
        try:
            filled = backfill_elapsed_days(db, month_dates(year, month), present, today=today)
        except Exception:
            filled = []
        if filled:
            docs = read_month_docs(db, year, month)
    leads_by_day, lead_sources = lead_counts_for_docs(db, docs, month_dates(year, month), today)
    return aggregate_daily_docs(
        docs,
        year=year,
        month=month,
        as_of=date.fromisoformat(today),
        leads_by_day=leads_by_day,
        lead_sources=lead_sources,
    )


def render_html(year: int, month: int, nav_css: str = "", nav_html: str = "") -> str:
    html = r"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Happy Solar — Website Funnel</title>
  <style>
    :root {
      --bg:#f5f7fa; --card:#fff; --border:#e8ecf0; --text:#111827; --muted:#6b7280; --muted2:#9ca3af;
      --green:#00C853; --blue:#2196F3; --red:#dc2626; --amber:#d97706;
    }
    body { font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; margin:0; background:var(--bg); color:var(--text); }
    .wrap { padding:22px; max-width:1180px; margin:0 auto; }
    .topbar { display:flex; align-items:flex-start; justify-content:space-between; gap:18px; flex-wrap:wrap; padding:18px 20px; border-radius:14px; background:var(--card); border:1px solid var(--border); box-shadow:0 1px 3px rgba(17,24,39,.05); }
    .title { font-size:22px; font-weight:900; color:#1a2b4a; letter-spacing:-.02em; }
    .subtitle { margin-top:4px; color:var(--muted); font-size:13px; max-width:820px; }
    .accentline { height:3px; width:220px; border-radius:999px; background:linear-gradient(90deg,var(--green) 0%, var(--blue) 55%, rgba(33,150,243,0) 100%); margin-top:10px; }
__DASHBOARD_NAV_CSS__
    .navbtn { display:inline-flex; align-items:center; padding:9px 12px; border-radius:12px; border:1px solid var(--border); background:#fff; color:#1f2937; font-size:13px; font-weight:800; text-decoration:none; }
    .navbtn.active { background:rgba(0,200,83,.10); border-color:rgba(0,200,83,.45); color:#0a7a34; }
    .filters { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
    .filter { display:flex; align-items:center; gap:8px; }
    .filter-label { font-size:12px; color:var(--muted); background:#f0f2f5; padding:9px 10px; border-radius:10px; border:1px solid var(--border); }
    select, button { background:var(--card); color:var(--text); border:1px solid var(--border); border-radius:10px; padding:9px 12px; font-size:13px; }
    button { background:var(--green); border-color:var(--green); color:#fff; font-weight:900; cursor:pointer; }
    .grid { display:grid; grid-template-columns:repeat(12,1fr); gap:14px; margin-top:14px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:16px 18px; box-shadow:0 1px 3px rgba(17,24,39,.06); }
    .span-3 { grid-column:span 3; } .span-4 { grid-column:span 4; } .span-6 { grid-column:span 6; } .span-12 { grid-column:span 12; }
    .card-title { font-size:13px; font-weight:800; color:var(--muted); }
    .kpi { font-size:36px; font-weight:950; margin-top:8px; letter-spacing:-.02em; }
    .meta { margin-top:6px; color:var(--muted2); font-size:12px; }
    .goal { margin-top:6px; font-size:12px; font-weight:800; color:#334155; }
    .status-hit { color:#047857; }
    .status-miss { color:var(--red); }
    .status-baseline_pending, .status-informational, .status-unknown { color:var(--amber); }
    .banner { grid-column:span 12; padding:12px 14px; border-radius:12px; border:1px solid #fde68a; background:#fffbeb; color:#92400e; font-size:13px; font-weight:700; }
    .banner.hidden { display:none; }
    table { width:100%; border-collapse:collapse; }
    .table-scroll { width:100%; max-width:100%; overflow-x:auto; -webkit-overflow-scrolling:touch; }
    .grid > * { min-width:0; }
    th, td { border-bottom:1px solid var(--border); padding:9px 10px; text-align:left; font-size:13px; }
    th { color:#64748b; font-weight:900; background:#fafbfc; }
    .jsonlink { color:#0a7a34; font-weight:800; text-decoration:none; }
    .section-label { grid-column:span 12; margin-top:4px; font-size:12px; font-weight:900; letter-spacing:.04em; text-transform:uppercase; color:#64748b; }
    .legend { display:flex; align-items:center; gap:14px; flex-wrap:wrap; margin:10px 0 6px; font-size:12px; font-weight:800; color:#334155; }
    .swatch { display:inline-block; width:10px; height:10px; border-radius:999px; margin-right:6px; vertical-align:middle; }
    .chartBox { width:100%; min-height:240px; }
    .chartBox svg { width:100%; height:240px; display:block; }
    .chartEmpty { color:var(--muted); font-size:13px; font-weight:700; padding:18px 0; }
    @media (max-width:980px) { .span-3,.span-4,.span-6,.span-12 { grid-column:span 12; } }
    @media (max-width:640px) { .wrap { padding:12px; } .topbar { padding:12px; } .title { font-size:20px; } .kpi { font-size:28px; } }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div>
        <div class="title">Website Funnel</div>
        <div class="subtitle">Scoreboard: sessions → start → completed form. A lead is a server-side named fill (web_funnel_named_fills_v1); GA4 completed forms are separate. Calculator contact-complete and /contact-me Submit both count. Sessions → completed form is site-wide. Start → completed form is calculator-only so /contact-me does not distort it. Daily charts use live happyslr hosts only (www + apex + wny). Preview / localhost / yadmada traffic is excluded.</div>
        <div class="accentline"></div>
__DASHBOARD_NAV_HTML__
      </div>
      <div class="filters">
        <div class="filter"><div class="filter-label">Year</div><select id="year"></select></div>
        <div class="filter"><div class="filter-label">Month</div><select id="month"></select></div>
        <button id="apply">Apply</button>
      </div>
    </div>

    <div class="grid">
      <div id="statusBanner" class="banner hidden"></div>

      <div class="section-label">Primary — sessions → start → completed form</div>
      <div class="card span-3">
        <div class="card-title">Leads (named fills)</div>
        <div class="kpi" id="kpiLeads">—</div>
        <div class="goal">Server-side web_funnel_named_fills_v1. Tests excluded.</div>
        <div class="meta">Lead count. Older days without leads_named_fills count live named fills directly. Never GA4.</div>
      </div>
      <div class="card span-3">
        <div class="card-title">Completed form (GA4)</div>
        <div class="kpi" id="kpiForms">—</div>
        <div class="goal">Volume goal: baseline pending</div>
        <div class="meta">Calculator + /contact-me completed forms. 14-day baseline pending.</div>
      </div>
      <div class="card span-3">
        <div class="card-title">Sessions → completed form</div>
        <div class="kpi" id="kpiSessionForm">—</div>
        <div class="goal">Goal 2%</div>
        <div class="meta" id="kpiSessionFormStatus">completed form / sessions</div>
      </div>
      <div class="card span-3">
        <div class="card-title">Start → completed form</div>
        <div class="kpi" id="kpiStartForm">—</div>
        <div class="goal">Goal 25%</div>
        <div class="meta" id="kpiStartFormStatus">Calculator-only: start → completed form (estimate_submit / estimate_start)</div>
      </div>
      <div class="card span-3">
        <div class="card-title">Page contribution</div>
        <div class="kpi" id="kpiPageShare">—</div>
        <div class="goal">No % goal</div>
        <div class="meta">Share of completed forms by first page_group</div>
      </div>

      <div class="card span-12">
        <div class="card-title">Page contribution</div>
        <div class="meta" style="margin-bottom:10px">Share of completed forms by first page_group. /contact-me counts. Rows: home / buffalo / rochester / syracuse / ny-incentives / calculator / contact-me. <a class="jsonlink" id="jsonLink" href="#">JSON</a></div>
        <div class="table-scroll"><table id="pageTable">
          <thead>
            <tr><th>Page</th><th>Sessions</th><th>Starts</th><th>Completed forms</th><th>Form share</th></tr>
          </thead>
          <tbody></tbody>
        </table></div>
      </div>

      <div class="section-label">Daily — live hosts only</div>
      <div class="card span-12">
        <div class="card-title">Daily visits and forms</div>
        <div class="meta" id="visitsMeta">__VISITS_META__</div>
        <div class="legend">
          <span><span class="swatch" style="background:#2196F3"></span>Total site visits</span>
          <span id="calcVisitsLegend"><span class="swatch" style="background:#00C853"></span>__CALC_VISITS_LABEL__</span>
          <span><span class="swatch" style="background:#d97706"></span>Forms completed</span>
        </div>
        <div class="chartBox" id="visitsChart"></div>
      </div>
      <div class="card span-12">
        <div class="card-title">Running conversion this month</div>
        <div class="meta">Cumulative in the selected month: sum of forms so far / sum of visits so far. Divide-by-zero is blank, not 0%. Null days stay gaps.</div>
        <div class="legend">
          <span id="calcRateLegend"><span class="swatch" style="background:#00C853"></span>__CALC_RATE_LABEL__</span>
          <span><span class="swatch" style="background:#2196F3"></span>forms completed / total site visits</span>
        </div>
        <div class="chartBox" id="rateChart"></div>
      </div>

      <div class="section-label">Secondary — diagnostic only, not scored this week</div>
      <div class="card span-4">
        <div class="card-title">Address complete</div>
        <div class="kpi" id="kpiAddress">—</div>
        <div class="meta" id="kpiAddressMeta">Drop-off from start. Not scored.</div>
      </div>
      <div class="card span-4">
        <div class="card-title">Bill complete</div>
        <div class="kpi" id="kpiBill">—</div>
        <div class="meta" id="kpiBillMeta">Drop-off from address complete. Not scored.</div>
      </div>
      <div class="card span-4">
        <div class="card-title">Sessions → start</div>
        <div class="kpi" id="kpiSessionStart">—</div>
        <div class="goal">Diagnostic goals: site 8%, home 6%, city 12%, ny-incentives 10%, calculator-direct 70%</div>
        <div class="meta" id="kpiSessionStartDetail">Not scored this week.</div>
      </div>
    </div>
  </div>
<script>
var defaultYear = __YEAR__;
var defaultMonth = __MONTH__;
var CALCULATOR_CUTOVER = "__CALCULATOR_CUTOVER__";
var SITE_BEFORE = "__SITE_BEFORE__";
var SITE_AFTER = "__SITE_AFTER__";
function calculatorSite(date) {
  if (date && String(date) >= CALCULATOR_CUTOVER) return SITE_AFTER;
  return SITE_BEFORE;
}
function monthSiteMode(days) {
  var before = false, after = false;
  (days || []).forEach(function(row) {
    if (!row || !row.date) return;
    if (String(row.date) >= CALCULATOR_CUTOVER) after = true;
    else before = true;
  });
  if (before && after) return 'mixed';
  if (after) return 'after';
  return 'before';
}
function calculatorVisitsLegend(mode) {
  if (mode === 'after') return SITE_AFTER + ' visits';
  if (mode === 'mixed') return SITE_BEFORE + ' visits before ' + CALCULATOR_CUTOVER + '; ' + SITE_AFTER + ' visits after';
  return SITE_BEFORE + ' visits';
}
function calculatorRateLegend(mode) {
  if (mode === 'after') return 'forms completed / ' + SITE_AFTER + ' visits';
  if (mode === 'mixed') {
    return 'forms completed / calculator visits (' + SITE_BEFORE + ' before ' + CALCULATOR_CUTOVER + ', ' + SITE_AFTER + ' after)';
  }
  return 'forms completed / ' + SITE_BEFORE + ' visits';
}
function visitsChartMeta(mode) {
  var head = 'Total site visits = www.happyslr.com + happyslr.com page views.';
  var tail = ' Forms completed = live-host completed forms. Missing or not-configured days are gaps, not zeros.';
  var mid;
  if (mode === 'after') mid = ' ' + SITE_AFTER + ' visits are the calculator series (page views).';
  else if (mode === 'mixed') {
    mid = ' Calculator visits are ' + SITE_BEFORE + ' page views before ' + CALCULATOR_CUTOVER + ' and ' + SITE_AFTER + ' page views on and after that date.';
  } else mid = ' ' + SITE_BEFORE + ' visits are a separate series.';
  return head + mid + tail;
}
var yearSel = document.getElementById('year');
var monthSel = document.getElementById('month');
function setOptions(sel, options, value) {
  sel.innerHTML = '';
  options.forEach(function(opt) {
    var o = document.createElement('option');
    o.value = String(opt.value);
    o.textContent = opt.label;
    if (String(opt.value) === String(value)) o.selected = true;
    sel.appendChild(o);
  });
}
var years = [];
for (var y = defaultYear - 2; y <= defaultYear + 1; y++) years.push({value: y, label: y});
var months = [];
for (var i = 0; i < 12; i++) months.push({value: i + 1, label: new Date(2000, i, 1).toLocaleString('en-US', {month: 'long'})});
setOptions(yearSel, years, defaultYear);
setOptions(monthSel, months, defaultMonth);
function query() {
  return new URLSearchParams({ year: yearSel.value, month: monthSel.value, format: 'json' }).toString();
}
function pct(v) {
  if (v == null || v === '') return '—';
  return (Number(v) * 100).toFixed(1) + '%';
}
function num(v) {
  if (v == null || v === '') return '—';
  return String(v);
}
function setStatus(el, status, fallback) {
  if (!el) return;
  el.className = 'meta status-' + (status || 'unknown');
  el.textContent = fallback || status || '';
}
function paintKpi(id, text, status) {
  var el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = 'kpi status-' + (status || 'unknown');
}
async function load() {
  try {
  var q = query();
  document.getElementById('jsonLink').href = '/api/website_funnel?' + q;
  var banner = document.getElementById('statusBanner');
  var res = await fetch('/api/website_funnel?' + q);
  if (!res) return;
  var data = await res.json();
  if (!res.ok) {
    banner.classList.remove('hidden');
    banner.textContent = data.error || 'Failed to load Website Funnel.';
    return;
  }
  var notes = data.notes || [];
  if (!data.days_present || data.ga4 === 'not_configured' || data.ga4 === 'missing_docs' || (data.missing_dates || []).length) {
    banner.classList.remove('hidden');
    banner.textContent = notes.join(' ');
  } else {
    banner.classList.add('hidden');
  }
  var k = data.kpis || {};
  var secondary = data.secondary || {};
  var share = ((k.page_contribution || {}).value) || {};
  paintKpi('kpiForms', num((k.completed_form || {}).value), 'baseline_pending');
  paintKpi('kpiLeads', num((k.leads_named_fills || {}).value), 'baseline_pending');
  paintKpi('kpiSessionForm', pct((k.sessions_to_completed_form || {}).value), (k.sessions_to_completed_form || {}).status);
  setStatus(document.getElementById('kpiSessionFormStatus'), (k.sessions_to_completed_form || {}).status, 'Goal 2% · completed form / sessions');
  paintKpi('kpiStartForm', pct((k.start_to_completed_form || {}).value), (k.start_to_completed_form || {}).status);
  setStatus(document.getElementById('kpiStartFormStatus'), (k.start_to_completed_form || {}).status, 'Goal 25% · start → completed form');
  var topShare = null;
  Object.keys(share).forEach(function(key) {
    if (share[key] == null) return;
    if (topShare == null || share[key] > topShare) topShare = share[key];
  });
  var formCount = (k.completed_form || {}).value;
  paintKpi('kpiPageShare', topShare == null && formCount === 0 ? '0%' : pct(topShare), 'informational');

  paintKpi('kpiAddress', num(((secondary.address_complete || {}).value)), 'informational');
  document.getElementById('kpiAddressMeta').textContent =
    'From start: ' + pct((secondary.address_complete || {}).rate_from_start) +
    ' · drop-off ' + pct((secondary.address_complete || {}).drop_off_from_start) + ' · not scored';
  paintKpi('kpiBill', num(((secondary.bill_complete || {}).value)), 'informational');
  document.getElementById('kpiBillMeta').textContent =
    'From start: ' + pct((secondary.bill_complete || {}).rate_from_start) +
    ' · drop-off from address ' + pct((secondary.bill_complete || {}).drop_off_from_address) + ' · not scored';
  var surfaces = ((secondary.sessions_to_start || {}).by_surface) || {};
  paintKpi('kpiSessionStart', pct((secondary.sessions_to_start || {}).value), 'informational');
  document.getElementById('kpiSessionStartDetail').textContent =
    'site ' + pct((surfaces.site || {}).value) +
    ' · home ' + pct((surfaces.home || {}).value) +
    ' · city ' + pct((surfaces.city_landers || {}).value) +
    ' · ny-incentives ' + pct((surfaces.ny_incentives || {}).value) +
    ' · calculator-direct ' + pct((surfaces.calculator_direct || {}).value) +
    ' · not scored';

  var rows = [
    ['home', 'home'],
    ['city_buffalo', 'buffalo'],
    ['city_rochester', 'rochester'],
    ['city_syracuse', 'syracuse'],
    ['ny_incentives', 'ny-incentives'],
    ['calculator', 'calculator'],
    ['contact_me', 'contact-me']
  ];
  var byPage = data.by_page || {};
  var tbody = document.querySelector('#pageTable tbody');
  tbody.innerHTML = rows.map(function(pair) {
    var g = pair[0], label = pair[1], b = byPage[g] || {};
    var shareText = share[g] == null && formCount === 0 ? '0%' : pct(share[g]);
    return '<tr><td>' + label + '</td><td>' + num(b.sessions) + '</td><td>' + num(b.starts) +
      '</td><td>' + num(b.completed_forms) + '</td><td>' + shareText + '</td></tr>';
  }).join('');

  var days = data.days || [];
  var siteMode = monthSiteMode(days);
  var visitsLegend = document.getElementById('calcVisitsLegend');
  var rateLegend = document.getElementById('calcRateLegend');
  var visitsMeta = document.getElementById('visitsMeta');
  if (visitsLegend) {
    visitsLegend.innerHTML = '<span class="swatch" style="background:#00C853"></span>' + calculatorVisitsLegend(siteMode);
  }
  if (rateLegend) {
    rateLegend.innerHTML = '<span class="swatch" style="background:#00C853"></span>' + calculatorRateLegend(siteMode);
  }
  if (visitsMeta) visitsMeta.textContent = visitsChartMeta(siteMode);
  var running = data.running || runningFromDays(days);
  drawLineChart('visitsChart', days, [
    {key: 'visits_total', label: 'Total site visits', color: '#2196F3'},
    {key: 'visits_calculator', label: calculatorVisitsLegend(siteMode), color: '#00C853', labelFor: function(row) {
      return calculatorSite(row && row.date) + ' visits';
    }},
    {key: 'completed_forms', label: 'Forms completed', color: '#d97706'}
  ], {kind: 'count', empty: 'No host-split warehouse days yet. Re-rollup to draw this chart. Gaps are not zeros.'});
  drawLineChart('rateChart', running, [
    {key: 'forms_over_calculator', label: calculatorRateLegend(siteMode), color: '#00C853', labelFor: function(row) {
      return 'forms completed / ' + calculatorSite(row && row.date) + ' visits';
    }},
    {key: 'forms_over_total', label: 'forms completed / total site visits', color: '#2196F3'}
  ], {kind: 'pct', empty: 'No running conversion yet. Calculator or total visits must be greater than zero.'});
  } catch (err) {
    if (err && (err.name === 'AbortError' || err.name === 'TimeoutError')) return;
    throw err;
  }
}
function runningFromDays(days) {
  var cumForms = 0, cumTotal = 0, cumWny = 0, cumCalc = 0;
  return (days || []).map(function(row) {
    var out = {date: row.date, forms_over_wny: null, forms_over_calculator: null, forms_over_total: null};
    var visitsCalc = row.visits_calculator;
    if (visitsCalc == null && row.date && String(row.date) < CALCULATOR_CUTOVER) visitsCalc = row.visits_wny;
    if (row.visits_total == null && row.visits_wny == null) return out;
    if (row.completed_forms != null) cumForms += Number(row.completed_forms);
    if (row.visits_total != null) cumTotal += Number(row.visits_total);
    if (row.visits_wny != null) cumWny += Number(row.visits_wny);
    if (visitsCalc != null) cumCalc += Number(visitsCalc);
    out.forms_over_wny = cumWny > 0 ? cumForms / cumWny : null;
    out.forms_over_calculator = cumCalc > 0 ? cumForms / cumCalc : null;
    out.forms_over_total = cumTotal > 0 ? cumForms / cumTotal : null;
    return out;
  });
}
function drawLineChart(id, rows, series, opt) {
  var el = document.getElementById(id);
  if (!el) return;
  opt = opt || {};
  var hasPoint = false;
  var values = (series || []).map(function(s) {
    return (rows || []).map(function(row) {
      var v = row ? row[s.key] : null;
      if (v == null || v === '') return null;
      hasPoint = true;
      return Number(v);
    });
  });
  if (!hasPoint) {
    el.innerHTML = '<div class="chartEmpty">' + (opt.empty || 'No data.') + '</div>';
    return;
  }
  var W = Math.max(320, el.clientWidth || 760);
  var H = 240;
  var m = {l: 48, r: 14, t: 16, b: 32};
  var iw = W - m.l - m.r;
  var ih = H - m.t - m.b;
  var n = (rows || []).length || 1;
  var max = 0;
  values.forEach(function(vals) {
    vals.forEach(function(v) {
      if (v == null) return;
      if (v > max) max = v;
    });
  });
  if (opt.kind === 'pct') max = Math.max(max, 0.01);
  else max = Math.max(max, 1);
  function x(i) {
    return m.l + (n <= 1 ? iw / 2 : (i / (n - 1)) * iw);
  }
  function y(v) {
    return m.t + ih - (v / max) * ih;
  }
  var grid = '';
  for (var g = 0; g <= 4; g++) {
    var gv = (max / 4) * g;
    var gy = y(gv);
    var glabel = opt.kind === 'pct' ? ((gv * 100).toFixed(1) + '%') : String(Math.round(gv));
    grid += '<line x1="' + m.l + '" y1="' + gy.toFixed(1) + '" x2="' + (W - m.r) + '" y2="' + gy.toFixed(1) + '" stroke="#eef2f7" />';
    grid += '<text x="' + (m.l - 6) + '" y="' + (gy + 3).toFixed(1) + '" text-anchor="end" font-size="10" fill="#94a3b8">' + glabel + '</text>';
  }
  var xlabels = '';
  var step = Math.max(1, Math.floor(n / 8));
  for (var i = 0; i < n; i += step) {
    var label = String((rows[i] || {}).date || '').slice(8);
    xlabels += '<text x="' + x(i).toFixed(1) + '" y="' + (H - 10) + '" text-anchor="middle" font-size="10" fill="#64748b">' + label + '</text>';
  }
  if ((n - 1) % step !== 0) {
    var last = String((rows[n - 1] || {}).date || '').slice(8);
    xlabels += '<text x="' + x(n - 1).toFixed(1) + '" y="' + (H - 10) + '" text-anchor="middle" font-size="10" fill="#64748b">' + last + '</text>';
  }
  var paths = '';
  series.forEach(function(s, si) {
    var d = '';
    var drawing = false;
    var dots = '';
    values[si].forEach(function(v, i) {
      if (v == null) {
        drawing = false;
        return;
      }
      var px = x(i).toFixed(1);
      var py = y(v).toFixed(1);
      d += (drawing ? ' L' : 'M') + px + ' ' + py;
      drawing = true;
      var pointLabel = (typeof s.labelFor === 'function') ? s.labelFor(rows[i] || {}) : s.label;
      var tip = String((rows[i] || {}).date || '') + ' — ' + pointLabel + ' ' + (opt.kind === 'pct' ? pct(v) : num(v));
      dots += '<circle cx="' + px + '" cy="' + py + '" r="3" fill="' + s.color + '"><title>' + tip + '</title></circle>';
    });
    if (d) {
      paths += '<path d="' + d + '" fill="none" stroke="' + s.color + '" stroke-width="2.5" />' + dots;
    }
  });
  el.innerHTML = '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" height="240" role="img" aria-label="Website Funnel chart">' + grid + paths + xlabels + '</svg>';
}
document.getElementById('apply').addEventListener('click', load);
load();
</script>
</body>
</html>
"""
    mode = month_calculator_site_mode(year, month)
    return (
        html.replace("__YEAR__", str(year))
        .replace("__MONTH__", str(month))
        .replace("__CALCULATOR_CUTOVER__", CALCULATOR_CUTOVER_DATE)
        .replace("__SITE_BEFORE__", CALCULATOR_SITE_BEFORE)
        .replace("__SITE_AFTER__", CALCULATOR_SITE_AFTER)
        .replace("__VISITS_META__", visits_chart_meta(mode))
        .replace("__CALC_VISITS_LABEL__", calculator_visits_legend(mode))
        .replace("__CALC_RATE_LABEL__", calculator_rate_legend(mode))
        .replace("__DASHBOARD_NAV_CSS__", nav_css)
        .replace("__DASHBOARD_NAV_HTML__", nav_html)
    )
