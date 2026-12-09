# -*- coding: utf-8 -*-

"""Daily Meta ads warehouse sync. Read-only Graph API.

Collections (named Firestore database happy-solar, project gemini-assistant-bot):
- meta_ads_insights_daily_v1: one ad x one account-time day. Doc id {date}_{ad_id}.
- meta_ads_entities_v1: one campaign, ad set, or ad. Doc id {level}_{id}.
- meta_ads_sync_v1/latest: the last run's window, counts, and error.

Graph daily rows are cut in the ad account timezone, America/Phoenix.
`date` is date_start. It is not relabeled as Eastern.

A failed or unfinished page writes nothing for the requested dates.
Entity docs are the ads/ad sets/campaigns that appear in the written
insight rows, plus every entity whose effective_status is ACTIVE.
Nothing is deleted. Reruns overwrite the same doc ids.

GET /api/meta_ads_warehouse_sync
Authorization: Bearer $CRON_SECRET
Optional since/until (inclusive, max 120 days) and dry_run=1.
"""

from __future__ import annotations

import hmac
import importlib.util
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from google.cloud import firestore

API_DIR = Path(__file__).resolve().parent
METRICS_DIR = API_DIR / "metrics"
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

INSIGHTS_COLLECTION = "meta_ads_insights_daily_v1"
ENTITIES_COLLECTION = "meta_ads_entities_v1"
STATUS_COLLECTION = "meta_ads_sync_v1"
STATUS_DOC_ID = "latest"

META_ACCOUNT_ID = "act_1624979685613708"
ACCOUNT_TIMEZONE = "America/Phoenix"
ACCOUNT_TZ = ZoneInfo(ACCOUNT_TIMEZONE)
SOURCE = "meta_graph_insights"
DEC26_CAMPAIGN_ID = "120252808250900744"

DEFAULT_LOOKBACK_DAYS = 7
MAX_WINDOW_DAYS = 120
WRITE_BATCH_LIMIT = 500
INSIGHT_PAGE_LIMIT = 500
ENTITY_PAGE_LIMIT = 100
MAX_INSIGHT_PAGES = 15
MAX_ENTITY_PAGES = 20
GRAPH_HOST = "https://graph.facebook.com"

INSIGHT_FIELDS = (
    "date_start,campaign_id,campaign_name,adset_id,adset_name,ad_id,ad_name,"
    "spend,impressions,reach,clicks,inline_link_clicks,outbound_clicks,actions,"
    "cost_per_action_type"
)
CAMPAIGN_FIELDS = (
    "id,name,objective,effective_status,start_time,stop_time,daily_budget,"
    "lifetime_budget,created_time,updated_time"
)
ADSET_FIELDS = (
    "id,name,campaign_id,effective_status,optimization_goal,daily_budget,"
    "daily_min_spend_target,daily_spend_cap,created_time,updated_time"
)
AD_FIELDS = (
    "id,name,adset_id,campaign_id,effective_status,created_time,updated_time,"
    "creative{id,object_type,url_tags}"
)

# DELETED is not listed. Graph rejects effective_status containing DELETED
# on these edges (error 1815001). A deleted object can only be read by id.
CAMPAIGN_STATUSES = (
    "ACTIVE",
    "PAUSED",
    "ARCHIVED",
    "IN_PROCESS",
    "WITH_ISSUES",
)
ADSET_STATUSES = (
    "ACTIVE",
    "PAUSED",
    "ARCHIVED",
    "CAMPAIGN_PAUSED",
    "IN_PROCESS",
    "WITH_ISSUES",
)
AD_STATUSES = (
    "ACTIVE",
    "PAUSED",
    "PENDING_REVIEW",
    "DISAPPROVED",
    "PREAPPROVED",
    "PENDING_BILLING_INFO",
    "CAMPAIGN_PAUSED",
    "ARCHIVED",
    "ADSET_PAUSED",
    "IN_PROCESS",
    "WITH_ISSUES",
)

# (level, edge, fields, statuses)
ENTITY_EDGES = (
    ("campaign", "campaigns", CAMPAIGN_FIELDS, CAMPAIGN_STATUSES),
    ("adset", "adsets", ADSET_FIELDS, ADSET_STATUSES),
    ("ad", "ads", AD_FIELDS, AD_STATUSES),
)

ACTION_ALLOWLIST = (
    "lead",
    "onsite_conversion.lead_grouped",
    "offsite_conversion.fb_pixel_lead",
    "onsite_web_lead",
    "link_click",
    "landing_page_view",
    "video_view",
    "post_engagement",
)
ACTION_ALLOWSET = set(ACTION_ALLOWLIST)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TOKEN_QUERY_RE = re.compile(r"access_token=[^&\s\"']+", re.IGNORECASE)
BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)

_CAC: Any = None


class GraphReadError(Exception):
    """A Graph read failed. The message is a short code, never a URL or token."""

    def __init__(self, code: str):
        self.code = seal(code, None) or "graph_request_failed"
        super().__init__(self.code)


def seal(message: str | None, token: str | None) -> str:
    """Strip tokens so a status doc, response, or log line cannot carry one."""
    text = "" if message is None else str(message)
    if token:
        text = text.replace(token, "[redacted]")
    text = TOKEN_QUERY_RE.sub("access_token=[redacted]", text)
    text = BEARER_RE.sub("Bearer [redacted]", text)
    return text[:500]


def _load_inbound_cac() -> Any:
    """Reuse META_GRAPH_API_VERSION from api/metrics/inbound_cac.py."""
    global _CAC
    if _CAC is not None:
        return _CAC
    name = "hs_meta_ads_warehouse_inbound_cac"
    existing = sys.modules.get(name)
    if existing is not None:
        _CAC = existing
        return existing
    spec = importlib.util.spec_from_file_location(name, METRICS_DIR / "inbound_cac.py")
    if spec is None or spec.loader is None:
        raise ImportError("Cannot load inbound CAC metric")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    _CAC = module
    return module


def api_version() -> str:
    return str(_load_inbound_cac().META_GRAPH_API_VERSION)


def graph_host() -> str:
    return str(_load_inbound_cac().META_GRAPH_API_HOST)


def _credentials(token: str | None, account_id: str | None) -> tuple[str | None, str | None, str | None]:
    cac = _load_inbound_cac()
    if not token or not account_id:
        env_token, env_account, reason = cac.read_meta_ads_credentials()
        token = token or env_token
        account_id = account_id or env_account
        if not token or not account_id:
            return None, None, reason or "missing_env"
    account_id = cac.meta_ads_account_id(account_id)
    if account_id != META_ACCOUNT_ID:
        return None, None, "account_mismatch"
    return token, account_id, None


def default_window(now: datetime | None = None) -> tuple[str, str]:
    """Seven complete account-time days before today. Today is excluded."""
    if now is None:
        now = datetime.now(ACCOUNT_TZ)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=ACCOUNT_TZ)
    today = now.astimezone(ACCOUNT_TZ).date()
    until = today - timedelta(days=1)
    since = today - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    return since.isoformat(), until.isoformat()


def window_dates(since: str, until: str) -> list[str]:
    start = date.fromisoformat(since)
    end = date.fromisoformat(until)
    days: list[str] = []
    cursor = start
    while cursor <= end:
        days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


def validate_window(since: str, until: str) -> str | None:
    if not DATE_RE.match(since or "") or not DATE_RE.match(until or ""):
        return "bad_date"
    try:
        start = date.fromisoformat(since)
        end = date.fromisoformat(until)
    except ValueError:
        return "bad_date"
    if end < start:
        return "until_before_since"
    if (end - start).days + 1 > MAX_WINDOW_DAYS:
        return "window_exceeds_120_days"
    return None


def resolve_window(
    since: str | None,
    until: str | None,
    *,
    now: datetime | None = None,
) -> tuple[str, str, str | None]:
    raw_since = (since or "").strip()
    raw_until = (until or "").strip()
    if not raw_since and not raw_until:
        default_since, default_until = default_window(now)
        return default_since, default_until, None
    if not raw_since or not raw_until:
        return "", "", "since_and_until_required"
    error = validate_window(raw_since, raw_until)
    if error:
        return "", "", error
    return raw_since, raw_until, None


def as_int(value: Any) -> int:
    if value is None or value is False or value == "":
        return 0
    if value is True:
        return 1
    try:
        return int(Decimal(str(value).strip()))
    except Exception:
        return 0


def as_money(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    try:
        quantized = Decimal(str(value).strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except Exception:
        return 0.0
    return float(quantized)


def cents_to_dollars(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        dollars = (Decimal(str(value).strip()) / Decimal(100)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except Exception:
        return None
    return float(dollars)


def _ratio(numer: Decimal, denom: int) -> float | None:
    if denom == 0:
        return None
    value = (numer / Decimal(denom)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return float(value)


def text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def parse_actions(actions: Any) -> dict[str, int]:
    """Allowlisted action_type → int. Other action types are dropped."""
    totals: dict[str, int] = {}
    if not isinstance(actions, list):
        return totals
    for item in actions:
        if not isinstance(item, dict):
            continue
        action_type = text(item.get("action_type"))
        if action_type not in ACTION_ALLOWSET:
            continue
        totals[action_type] = totals.get(action_type, 0) + as_int(item.get("value"))
    return totals


def sum_outbound_clicks(value: Any) -> int:
    """outbound_clicks is a list of action stats. Sum every value in it."""
    if isinstance(value, list):
        total = 0
        for item in value:
            if isinstance(item, dict):
                total += as_int(item.get("value"))
            else:
                total += as_int(item)
        return total
    return as_int(value)


def insight_doc_id(day: str, ad_id: str) -> str:
    return f"{day}_{ad_id}"


def entity_doc_id(level: str, entity_id: str) -> str:
    return f"{level}_{entity_id}"


def build_insight_doc(
    row: dict[str, Any],
    *,
    account_id: str,
    api_version_value: str,
    synced_at: Any,
) -> dict[str, Any] | None:
    """One ad-day doc, or None when the row cannot be stored (missing ad id)."""
    day = text(row.get("date_start"))[:10]
    ad_id = text(row.get("ad_id"))
    if not DATE_RE.match(day) or not ad_id or "/" in ad_id:
        return None
    actions = parse_actions(row.get("actions"))
    spend = as_money(row.get("spend"))
    impressions = as_int(row.get("impressions"))
    clicks = as_int(row.get("clicks"))
    inline_link_clicks = as_int(row.get("inline_link_clicks"))
    leads_meta_total = actions.get("lead", 0)
    spend_dec = Decimal(str(spend))
    cpl = _ratio(spend_dec, leads_meta_total)
    ctr = _ratio(Decimal(clicks), impressions)
    cpm = None if impressions == 0 else _ratio(spend_dec * Decimal(1000), impressions)
    cpc_link = _ratio(spend_dec, inline_link_clicks)
    return {
        "date": day,
        "account_id": account_id,
        "account_timezone": ACCOUNT_TIMEZONE,
        "campaign_id": text(row.get("campaign_id")),
        "campaign_name": text(row.get("campaign_name")),
        "adset_id": text(row.get("adset_id")),
        "adset_name": text(row.get("adset_name")),
        "ad_id": ad_id,
        "ad_name": text(row.get("ad_name")),
        "spend": spend,
        "impressions": impressions,
        "reach": as_int(row.get("reach")),
        "clicks": clicks,
        "inline_link_clicks": inline_link_clicks,
        "outbound_clicks": sum_outbound_clicks(row.get("outbound_clicks")),
        "leads_quick_form": actions.get("onsite_conversion.lead_grouped", 0),
        "leads_pixel": actions.get("offsite_conversion.fb_pixel_lead", 0),
        "leads_meta_total": leads_meta_total,
        "landing_page_views": actions.get("landing_page_view", 0),
        "cpl_meta": cpl,
        "ctr": ctr,
        "cpm": cpm,
        "cpc_link": cpc_link,
        "actions": actions,
        "source": SOURCE,
        "api_version": api_version_value,
        "synced_at": synced_at,
    }


def group_insight_docs(
    rows: list[dict[str, Any]],
    window: list[str],
    *,
    account_id: str,
    api_version_value: str,
    synced_at: Any,
) -> tuple[dict[str, dict[str, Any]], list[str], str | None]:
    """Docs keyed by id. A date with any unusable row is omitted entirely."""
    allowed = set(window)
    bad_dates: set[str] = set()
    unattributed = False
    grouped: dict[str, dict[str, dict[str, Any]]] = {day: {} for day in window}
    for row in rows:
        if not isinstance(row, dict):
            unattributed = True
            continue
        day = text(row.get("date_start"))[:10]
        if day not in allowed:
            if not DATE_RE.match(day):
                unattributed = True
            continue
        doc = build_insight_doc(
            row,
            account_id=account_id,
            api_version_value=api_version_value,
            synced_at=synced_at,
        )
        if doc is None:
            bad_dates.add(day)
            continue
        grouped[day][insight_doc_id(day, doc["ad_id"])] = doc
    if unattributed:
        return {}, list(window), "malformed_insight_row"
    docs: dict[str, dict[str, Any]] = {}
    for day, bucket in grouped.items():
        if day in bad_dates:
            continue
        docs.update(bucket)
    error = "malformed_insight_row" if bad_dates else None
    return docs, sorted(bad_dates), error


def build_entity_doc(level: str, row: dict[str, Any], *, synced_at: Any) -> dict[str, Any] | None:
    entity_id = text(row.get("id"))
    if not entity_id or "/" in entity_id:
        return None
    creative = row.get("creative") if isinstance(row.get("creative"), dict) else {}
    if level == "campaign":
        campaign_id = entity_id
        adset_id = None
        objective = text(row.get("objective")) or None
        optimization_goal = None
        creative_id = None
        creative_object_type = None
        url_tags = None
    elif level == "adset":
        campaign_id = text(row.get("campaign_id"))
        adset_id = entity_id
        objective = None
        optimization_goal = text(row.get("optimization_goal")) or None
        creative_id = None
        creative_object_type = None
        url_tags = None
    else:
        campaign_id = text(row.get("campaign_id"))
        adset_id = text(row.get("adset_id"))
        objective = None
        optimization_goal = None
        creative_id = text(creative.get("id")) or None
        creative_object_type = text(creative.get("object_type")) or None
        url_tags = text(creative.get("url_tags")) or None
    return {
        "level": level,
        "id": entity_id,
        "name": text(row.get("name")),
        "campaign_id": campaign_id,
        "adset_id": adset_id,
        "effective_status": text(row.get("effective_status")),
        "objective": objective,
        "optimization_goal": optimization_goal,
        "daily_budget": cents_to_dollars(row.get("daily_budget")),
        "lifetime_budget": cents_to_dollars(row.get("lifetime_budget")),
        "start_time": text(row.get("start_time")) or None,
        "stop_time": text(row.get("stop_time")) or None,
        "created_time": text(row.get("created_time")) or None,
        "updated_time": text(row.get("updated_time")) or None,
        "creative_id": creative_id,
        "creative_object_type": creative_object_type,
        "url_tags": url_tags,
        "synced_at": synced_at,
    }


def select_entity_docs(
    by_level: dict[str, list[dict[str, Any]]],
    insight_docs: dict[str, dict[str, Any]],
    *,
    synced_at: Any,
    insights_complete: bool,
) -> dict[str, dict[str, Any]]:
    """ACTIVE entities, plus entities that appear on a written insight row.

    Spend ids are used only when the insight pull finished. A partial pull
    must not decide which paused entities get a doc.
    """
    spend_ids = {"campaign": set(), "adset": set(), "ad": set()}
    if insights_complete:
        for doc in insight_docs.values():
            spend_ids["campaign"].add(doc.get("campaign_id") or "")
            spend_ids["adset"].add(doc.get("adset_id") or "")
            spend_ids["ad"].add(doc.get("ad_id") or "")
    chosen: dict[str, dict[str, Any]] = {}
    for level, _edge, _fields, _statuses in ENTITY_EDGES:
        for row in by_level.get(level) or []:
            if not isinstance(row, dict):
                continue
            entity_id = text(row.get("id"))
            status = text(row.get("effective_status"))
            in_window = insights_complete and entity_id in spend_ids[level]
            if status != "ACTIVE" and not in_window:
                continue
            doc = build_entity_doc(level, row, synced_at=synced_at)
            if doc is None:
                continue
            chosen[entity_doc_id(level, entity_id)] = doc
    return chosen


def _graph_url_ok(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme == "https" and parsed.netloc == "graph.facebook.com"


def _query(params: dict[str, str]) -> str:
    return urllib.parse.urlencode(params)


def insights_url(account_id: str, token: str, since: str, until: str) -> str:
    version = api_version()
    host = graph_host()
    params = {
        "fields": INSIGHT_FIELDS,
        "level": "ad",
        "time_increment": "1",
        "time_range": json.dumps({"since": since, "until": until}, separators=(",", ":")),
        "use_account_attribution_setting": "true",
        "limit": str(INSIGHT_PAGE_LIMIT),
        "access_token": token,
    }
    return f"{host}/{version}/{urllib.parse.quote(account_id)}/insights?{_query(params)}"


def entity_url(account_id: str, token: str, edge: str, fields: str, statuses: tuple[str, ...]) -> str:
    version = api_version()
    host = graph_host()
    params = {
        "fields": fields,
        "effective_status": json.dumps(list(statuses), separators=(",", ":")),
        "limit": str(ENTITY_PAGE_LIMIT),
        "access_token": token,
    }
    return f"{host}/{version}/{urllib.parse.quote(account_id)}/{edge}?{_query(params)}"


def account_insights_url(
    path_id: str,
    token: str,
    since: str,
    until: str,
    *,
    time_increment: str | None = None,
    level: str | None = "account",
) -> str:
    version = api_version()
    host = graph_host()
    params = {
        "fields": "spend,date_start,date_stop",
        "time_range": json.dumps({"since": since, "until": until}, separators=(",", ":")),
        "use_account_attribution_setting": "true",
        "limit": str(INSIGHT_PAGE_LIMIT),
        "access_token": token,
    }
    if level:
        params["level"] = level
    if time_increment:
        params["time_increment"] = time_increment
    return f"{host}/{version}/{urllib.parse.quote(path_id, safe='')}/insights?{_query(params)}"


def account_timezone_url(account_id: str, token: str) -> str:
    version = api_version()
    host = graph_host()
    params = {"fields": "timezone_name", "access_token": token}
    return f"{host}/{version}/{urllib.parse.quote(account_id)}?{_query(params)}"


def _call_opener(opener: Any, req: urllib.request.Request) -> Any:
    fn = opener or urllib.request.urlopen
    return fn(req, timeout=25)


def graph_get(url: str, opener: Any) -> dict[str, Any]:
    if not _graph_url_ok(url):
        raise GraphReadError("graph_offhost")
    req = urllib.request.Request(url, method="GET")
    try:
        with _call_opener(opener, req) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        http_code = getattr(exc, "code", "error")
        try:
            raw = exc.read()
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                raise GraphReadError(_graph_error_code(err, http_code=http_code)) from None
        except GraphReadError:
            raise
        except Exception:
            pass
        raise GraphReadError(f"graph_http_{http_code}") from None
    except GraphReadError:
        raise
    except Exception:
        raise GraphReadError("graph_request_failed") from None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise GraphReadError("graph_bad_payload") from None
    if not isinstance(payload, dict):
        raise GraphReadError("graph_bad_payload")
    error = payload.get("error")
    if error:
        raise GraphReadError(_graph_error_code(error))
    return payload


def _graph_error_code(error: Any, *, http_code: Any = None) -> str:
    """Short code plus a sealed Graph message. Never the request URL."""
    code = error.get("code") if isinstance(error, dict) else None
    sub = error.get("error_subcode") if isinstance(error, dict) else None
    if http_code is not None:
        label = f"graph_http_{http_code}"
        if code is not None:
            label = f"{label}_{code}"
    else:
        label = f"graph_error_{code}" if code is not None else "graph_error"
    if sub is not None:
        label = f"{label}_{sub}"
    message = ""
    if isinstance(error, dict):
        message = text(error.get("error_user_msg")) or text(error.get("message"))
    if message:
        label = f"{label}: {seal(message[:180], None)}"
    return label


def paginate(url: str, opener: Any, *, max_pages: int) -> tuple[list[dict[str, Any]], str | None]:
    """Follow paging.next. On any failure, return no rows.

    A later page can contain more rows for a date already seen, so a short
    read is not a complete day. Callers write nothing for that window.
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    pages = 0
    while url:
        if pages >= max_pages:
            return [], "graph_paging_incomplete"
        if url in seen:
            return [], "graph_paging_loop"
        if not _graph_url_ok(url):
            return [], "graph_offhost"
        seen.add(url)
        pages += 1
        try:
            payload = graph_get(url, opener)
        except GraphReadError as exc:
            return [], exc.code
        data = payload.get("data")
        if not isinstance(data, list):
            return [], "graph_bad_payload"
        for item in data:
            if isinstance(item, dict):
                rows.append(item)
        paging = payload.get("paging") if isinstance(payload.get("paging"), dict) else {}
        url = str(paging.get("next") or "")
    return rows, None


def _get_db() -> Any:
    from appointment_outcomes import get_db

    return get_db()


def write_upserts(db: Any, items: list[tuple[str, str, dict[str, Any]]]) -> int:
    """Full-document upserts, at most WRITE_BATCH_LIMIT per batch."""
    if not items:
        return 0
    allowed = {INSIGHTS_COLLECTION, ENTITIES_COLLECTION, STATUS_COLLECTION}
    batch = db.batch()
    pending = 0
    written = 0
    for collection, doc_id, payload in items:
        if collection not in allowed:
            raise GraphReadError("unexpected_collection")
        if not doc_id or "/" in doc_id:
            raise GraphReadError("bad_doc_id")
        ref = db.collection(collection).document(doc_id)
        batch.set(ref, payload)
        pending += 1
        written += 1
        if pending >= WRITE_BATCH_LIMIT:
            batch.commit()
            batch = db.batch()
            pending = 0
    if pending:
        batch.commit()
    return written


def sum_spend(docs: dict[str, dict[str, Any]]) -> float:
    total = Decimal("0")
    for doc in docs.values():
        total += Decimal(str(doc.get("spend") or 0))
    return float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def spend_by_month(docs: dict[str, dict[str, Any]]) -> dict[str, float]:
    totals: dict[str, Decimal] = {}
    for doc in docs.values():
        day = text(doc.get("date"))
        if len(day) < 7:
            continue
        key = day[:7]
        totals[key] = totals.get(key, Decimal("0")) + Decimal(str(doc.get("spend") or 0))
    return {
        key: float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        for key, value in sorted(totals.items())
    }


def campaign_spend(docs: dict[str, dict[str, Any]], campaign_id: str) -> float:
    total = Decimal("0")
    for doc in docs.values():
        if doc.get("campaign_id") == campaign_id:
            total += Decimal(str(doc.get("spend") or 0))
    return float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _rows_spend(rows: list[dict[str, Any]]) -> float:
    total = Decimal("0")
    for row in rows:
        total += Decimal(str(as_money(row.get("spend"))))
    return float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _month_key(row: dict[str, Any]) -> str:
    return text(row.get("date_start"))[:7]


def money_equal(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return False
    a = Decimal(str(left)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    b = Decimal(str(right)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return a == b


def dry_run_checks(
    *,
    token: str,
    account_id: str,
    since: str,
    until: str,
    insight_docs: dict[str, dict[str, Any]],
    opener: Any,
) -> dict[str, Any]:
    """Cross-check ad-level sums against account and Dec26 campaign insights."""
    checks: dict[str, Any] = {
        "sum_spend": sum_spend(insight_docs),
        "spend_by_month": spend_by_month(insight_docs),
        "ad_day_rows": len(insight_docs),
        "dec26_campaign_id": DEC26_CAMPAIGN_ID,
        "dec26_spend": campaign_spend(insight_docs, DEC26_CAMPAIGN_ID),
    }
    try:
        tz_payload = graph_get(account_timezone_url(account_id, token), opener)
        checks["reported_timezone"] = text(tz_payload.get("timezone_name")) or None
    except GraphReadError as exc:
        checks["reported_timezone"] = None
        checks["timezone_error"] = exc.code
    try:
        account_rows, account_error = paginate(
            account_insights_url(account_id, token, since, until),
            opener,
            max_pages=5,
        )
        checks["account_spend_error"] = account_error
        checks["account_spend"] = None if account_error else _rows_spend(account_rows)
        checks["account_spend_matches"] = money_equal(checks["sum_spend"], checks["account_spend"])
    except GraphReadError as exc:
        checks["account_spend"] = None
        checks["account_spend_error"] = exc.code
        checks["account_spend_matches"] = False
    try:
        monthly_rows, monthly_error = paginate(
            account_insights_url(account_id, token, since, until, time_increment="monthly"),
            opener,
            max_pages=5,
        )
        buckets: dict[str, Decimal] = {}
        if not monthly_error:
            for row in monthly_rows:
                key = _month_key(row)
                if not key:
                    continue
                raw = row.get("spend")
                if raw is None or raw == "":
                    continue
                buckets[key] = buckets.get(key, Decimal("0")) + Decimal(str(raw).strip())
        by_month = {
            key: float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            for key, value in sorted(buckets.items())
        }
        checks["account_spend_by_month"] = by_month
        checks["account_monthly_error"] = monthly_error
        ours = checks["spend_by_month"]
        checks["monthly_matches"] = {
            key: money_equal(ours.get(key, 0.0), by_month.get(key))
            for key in sorted(set(ours) | set(by_month))
        }
    except GraphReadError as exc:
        checks["account_spend_by_month"] = {}
        checks["account_monthly_error"] = exc.code
        checks["monthly_matches"] = {}
    try:
        campaign_rows, campaign_error = paginate(
            account_insights_url(DEC26_CAMPAIGN_ID, token, since, until, level=None),
            opener,
            max_pages=5,
        )
        checks["dec26_campaign_insights_error"] = campaign_error
        checks["dec26_campaign_insights_spend"] = None if campaign_error else _rows_spend(campaign_rows)
        checks["dec26_matches"] = money_equal(checks["dec26_spend"], checks["dec26_campaign_insights_spend"])
    except GraphReadError as exc:
        checks["dec26_campaign_insights_spend"] = None
        checks["dec26_campaign_insights_error"] = exc.code
        checks["dec26_matches"] = False
    return checks


def _empty_result(
    *,
    dry_run: bool,
    since: str,
    until: str,
    error: str,
    version: str,
    dates_skipped: list[str] | None = None,
) -> dict[str, Any]:
    skipped = dates_skipped if dates_skipped is not None else (window_dates(since, until) if since and until else [])
    return {
        "ok": False,
        "dry_run": dry_run,
        "api_version": version,
        "account_id": META_ACCOUNT_ID,
        "account_timezone": ACCOUNT_TIMEZONE,
        "window_since": since,
        "window_until": until,
        "rows_written": 0,
        "entity_docs_written": 0,
        "dates_skipped": skipped,
        "error": error,
        "sum_spend": 0.0,
    }


def log_run(result: dict[str, Any], token: str | None) -> None:
    skipped = result.get("dates_skipped") or []
    line = (
        "meta_ads_sync "
        f"since={result.get('window_since')} "
        f"until={result.get('window_until')} "
        f"rows={result.get('rows_written')} "
        f"entities={result.get('entity_docs_written')} "
        f"skipped={len(skipped)} "
        f"sum_spend={result.get('sum_spend')} "
        f"dry_run={1 if result.get('dry_run') else 0} "
        f"error={seal(result.get('error') or '', token)}"
    )
    if token and token in line:
        line = line.replace(token, "[redacted]")
    print(line)


def run_sync(
    *,
    since: str | None = None,
    until: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    token: str | None = None,
    account_id: str | None = None,
    opener: Any = None,
    db: Any = None,
    synced_at: Any = None,
    with_checks: bool | None = None,
) -> dict[str, Any]:
    window_since, window_until, window_error = resolve_window(since, until, now=now)
    version = ""
    try:
        version = api_version()
    except Exception:
        version = ""
    if window_error:
        result = _empty_result(
            dry_run=dry_run,
            since=window_since,
            until=window_until,
            error=window_error,
            version=version,
            dates_skipped=[],
        )
        log_run(result, token)
        return result

    token, account_id, cred_error = _credentials(token, account_id)
    if cred_error or not token or not account_id:
        result = _empty_result(
            dry_run=dry_run,
            since=window_since,
            until=window_until,
            error=seal(cred_error or "missing_env", token),
            version=version or api_version(),
        )
        log_run(result, token)
        return result

    version = version or api_version()
    stamp = synced_at if synced_at is not None else firestore.SERVER_TIMESTAMP
    days = window_dates(window_since, window_until)
    errors: list[str] = []

    raw_rows, insight_error = paginate(
        insights_url(account_id, token, window_since, window_until),
        opener,
        max_pages=MAX_INSIGHT_PAGES,
    )
    insights_complete = insight_error is None
    if insight_error:
        insight_docs: dict[str, dict[str, Any]] = {}
        dates_skipped = list(days)
        errors.append(insight_error)
    else:
        insight_docs, dates_skipped, row_error = group_insight_docs(
            raw_rows,
            days,
            account_id=account_id,
            api_version_value=version,
            synced_at=stamp,
        )
        if row_error:
            errors.append(row_error)

    by_level: dict[str, list[dict[str, Any]]] = {}
    entity_error: str | None = None
    for level, edge, fields, statuses in ENTITY_EDGES:
        entity_rows, edge_error = paginate(
            entity_url(account_id, token, edge, fields, statuses),
            opener,
            max_pages=MAX_ENTITY_PAGES,
        )
        if edge_error:
            entity_error = f"{edge}:{edge_error}"
            by_level = {}
            break
        by_level[level] = entity_rows
    if entity_error:
        entity_docs: dict[str, dict[str, Any]] = {}
        errors.append(f"entities:{entity_error}")
    else:
        entity_docs = select_entity_docs(
            by_level,
            insight_docs,
            synced_at=stamp,
            insights_complete=insights_complete,
        )

    error = seal("; ".join(errors), token)
    result = {
        "ok": not error,
        "dry_run": dry_run,
        "api_version": version,
        "account_id": account_id,
        "account_timezone": ACCOUNT_TIMEZONE,
        "window_since": window_since,
        "window_until": window_until,
        "rows_written": len(insight_docs),
        "entity_docs_written": len(entity_docs),
        "dates_skipped": dates_skipped,
        "error": error,
        "sum_spend": sum_spend(insight_docs),
        "spend_by_month": spend_by_month(insight_docs),
    }
    run_checks = dry_run if with_checks is None else with_checks
    if run_checks and insights_complete:
        result["checks"] = dry_run_checks(
            token=token,
            account_id=account_id,
            since=window_since,
            until=window_until,
            insight_docs=insight_docs,
            opener=opener,
        )

    if dry_run:
        log_run(result, token)
        return result

    status = {
        "last_run_at": stamp,
        "window_since": window_since,
        "window_until": window_until,
        "rows_written": len(insight_docs),
        "entity_docs_written": len(entity_docs),
        "dates_skipped": dates_skipped,
        "error": error,
        "api_version": version,
    }
    items: list[tuple[str, str, dict[str, Any]]] = []
    for doc_id in sorted(insight_docs):
        items.append((INSIGHTS_COLLECTION, doc_id, insight_docs[doc_id]))
    for doc_id in sorted(entity_docs):
        items.append((ENTITIES_COLLECTION, doc_id, entity_docs[doc_id]))
    items.append((STATUS_COLLECTION, STATUS_DOC_ID, status))
    try:
        database = db if db is not None else _get_db()
        write_upserts(database, items)
    except Exception:
        result["ok"] = False
        result["error"] = "firestore_unavailable"
        log_run(result, token)
        return result
    log_run(result, token)
    return result


def _header(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    return str(getter(name) or getter(name.lower()) or "")


def authorized(headers: Any) -> bool:
    secret = os.environ.get("CRON_SECRET") or ""
    if not secret:
        return False
    auth = _header(headers, "Authorization")
    if not auth.lower().startswith("bearer "):
        return False
    presented = auth.split(" ", 1)[1].strip()
    if not presented:
        return False
    try:
        return hmac.compare_digest(presented.encode("utf-8"), secret.encode("utf-8"))
    except Exception:
        return False


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes"}


def send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if not authorized(self.headers):
            send_json(self, 401, {"error": "unauthorized"})
            return
        try:
            qs = parse_qs(urlparse(self.path).query)
            since = (qs.get("since") or [""])[0]
            until = (qs.get("until") or [""])[0]
            dry_run = _truthy((qs.get("dry_run") or [""])[0])
            window_since, window_until, window_error = resolve_window(since, until)
            if window_error:
                send_json(self, 400, {"error": window_error})
                return
            result = run_sync(since=window_since, until=window_until, dry_run=dry_run)
        except Exception:
            send_json(self, 500, {"error": "sync_failed"})
            return
        status = 200 if result.get("ok") else 500
        send_json(self, status, result)

    def log_message(self, fmt: str, *args: Any) -> None:
        """Skip the default access log. It can echo the query string."""
        return
