# -*- coding: utf-8 -*-
"""Website-funnel test traffic lock (Evan 2026-08-26 / 2026-08-30). Reason test_address.

Event-row matcher is defense in depth. Named fills the rollup can see
(web_funnel_named_fills_v1 / leads@) are the path that zeros a day when
GA4 rows have no address/name/email.
"""
from __future__ import annotations
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

def compact_str(value):
    return " ".join(str(value or "").split())

TEST_ADDRESS_STREET = "24 hawkstone way"
TEST_ADDRESS_LOCK_DATE = "2026-08-30"
TEST_ADDRESS_PATTERN = re.compile(r"(?<!\d)24 hawkstone way")
STONEBRIDGE_PATTERN = re.compile(r"(?<!\d)313 (e|east) stonebridge (dr|drive)")
TEST_NAME_PATTERNS = (
    re.compile(r"(?<![a-z0-9])test test(?![a-z0-9])"),
    re.compile(r"(?<![a-z0-9])evan day(?![a-z0-9])"),
)
TEST_EMAILS = frozenset({"adchday@gmail.com", "evanrday23@gmail.com"})
NAMED_FILLS_COLLECTION = "web_funnel_named_fills_v1"
NAMED_FILLS_QUERY_LIMIT = 50
ROW_KEYS = (
    "address",
    "estimate_address",
    "customEvent:address",
    "custom_event_address",
    "page_location",
    "page_path",
    "name",
    "estimate_name",
    "email",
    "user_email",
    "contact_email",
    "estimate_email",
    "customEvent:email",
    "customEvent:name",
)
FILL_KEYS = ("name", "email", "address", "estimate_address")

def _normalize_haystack(value: Any) -> str:
    """Collapse whitespace/punctuation and URL encoding for address/name matching."""
    text = compact_str(value)
    if not text:
        return ""
    try:
        text = unquote(text.replace("+", " "))
    except Exception:
        text = text.replace("+", " ")
    cleaned = []
    for ch in text:
        cleaned.append(ch if ch.isalnum() or ch.isspace() else " ")
    return compact_str("".join(cleaned)).casefold()


def is_test_address(value: Any) -> bool:
    """True for locked test addresses, names, or emails. 124 Hawkstone Way is not a match."""
    raw = compact_str(value).casefold()
    if any(email in raw for email in TEST_EMAILS):
        return True
    haystack = _normalize_haystack(value)
    if not haystack:
        return False
    if TEST_ADDRESS_PATTERN.search(haystack):
        return True
    if STONEBRIDGE_PATTERN.search(haystack):
        return True
    if any(pat.search(haystack) for pat in TEST_NAME_PATTERNS):
        return True
    return False


def row_has_test_address(row):
    row = row or {}
    return any(is_test_address(row.get(k)) for k in ROW_KEYS)


def fill_is_test(fill: dict[str, Any] | None) -> bool:
    fill = fill or {}
    return any(is_test_address(fill.get(k)) for k in FILL_KEYS)


def fetch_named_fills(db: Any, date_ymd: str) -> list[dict[str, Any]]:
    """Bounded date query. Not a collection stream. Empty on missing/broken db."""
    if db is None or not date_ymd:
        return []
    try:
        col = db.collection(NAMED_FILLS_COLLECTION)
        if not hasattr(col, "where"):
            return []
        try:
            from google.cloud.firestore_v1.base_query import FieldFilter

            query = col.where(filter=FieldFilter("date", "==", date_ymd))
        except Exception:
            query = col.where("date", "==", date_ymd)
        if hasattr(query, "limit"):
            query = query.limit(NAMED_FILLS_QUERY_LIMIT)
        if hasattr(query, "stream"):
            snaps = list(query.stream())
        elif hasattr(query, "get"):
            snaps = list(query.get())
        else:
            return []
    except Exception:
        return []
    fills: list[dict[str, Any]] = []
    for snap in snaps:
        data = snap.to_dict() if hasattr(snap, "to_dict") else None
        if isinstance(data, dict) and data:
            fills.append(data)
        elif isinstance(snap, dict):
            fills.append(snap)
    return fills[:NAMED_FILLS_QUERY_LIMIT]


def live_named_fills(fills: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Named fills that are not test-address / test-name / test-email."""
    return [fill for fill in list(fills or []) if isinstance(fill, dict) and not fill_is_test(fill)]


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except Exception:
        return None


def apply_named_fill_test_day(ga4: dict[str, Any] | None, fills: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Zero a day when every named fill is a test. Count live named fills that are not.

    Tests (Hawkstone, Stonebridge / Gilbert AZ, Test Test, Evan Day, the two
    test emails) stay excluded. Live leads@ calculator fills are counted so
    completed_forms is not left at 0 when GA4 rows have no name/email/address.
    Does not invent fills. Does not add the test rows on top of the live ones.
    """
    out = dict(ga4 or {})
    dropped = dict(out.get("dropped") or {})
    filters = dict(out.get("filters") or {})
    fills = [fill for fill in list(fills or []) if isinstance(fill, dict)]
    live = live_named_fills(fills)
    filters["named_fills_collection"] = NAMED_FILLS_COLLECTION
    filters["named_fills_count"] = len(fills)
    filters["named_fills_live_count"] = len(live)
    filters["named_fill_zeroed"] = False
    filters["named_fill_counted"] = False
    if not fills:
        out["filters"] = filters
        out["dropped"] = dropped
        return out
    all_test = len(live) == 0
    filters["named_fills_all_test"] = all_test
    if all_test:
        try:
            prev = int(out.get("estimate_submit") or 0)
        except Exception:
            prev = 0
        dropped["test_address"] = dropped.get("test_address", 0) + prev
        out["estimate_submit"] = 0
        try:
            wix = int(out.get("wix_form_submits") or 0)
        except Exception:
            wix = 0
        out["completed_forms"] = wix
        filters["named_fill_zeroed"] = True
        filters["named_fill_zeroed_reason"] = "all_named_fills_are_test"
        out["filters"] = filters
        out["dropped"] = dropped
        return out
    # Evan 2026-12-09: leads = server-side named fills (leads_named_fills).
    # The GA4 form count stays a separate GA4 metric (ga4_form_submits) and is
    # never raised to the lead count.
    filters["named_fill_counted"] = True
    filters["named_fill_counted_reason"] = "live_named_fills"
    out["filters"] = filters
    out["dropped"] = dropped
    return out


def label_lead_and_ga4_counts(doc: dict[str, Any], ga4_raw: dict[str, Any] | None, fills: list[dict[str, Any]] | None, ga4_adjusted: dict[str, Any] | None = None) -> dict[str, Any]:
    """Add ga4_form_submits (pure GA4) and leads_named_fills (server-side leads)."""
    raw = ga4_raw or {}
    est = _optional_int(raw.get("estimate_submit"))
    wix = _optional_int(raw.get("wix_form_submits"))
    value = None if est is None and wix is None else (est or 0) + (wix or 0)
    # Test-traffic lock: when every named fill that day is a test, the day is
    # zeroed for GA4 too, so ga4_form_submits follows the zeroed completed_forms.
    filters = ga4_adjusted.get("filters") if isinstance(ga4_adjusted, dict) else None
    if isinstance(filters, dict) and filters.get("named_fill_zeroed") and value is not None:
        value = _optional_int(ga4_adjusted.get("completed_forms")) or 0
    doc["ga4_form_submits"] = value
    if fills is None:
        doc["leads_named_fills"] = None
    else:
        doc["leads_named_fills"] = len(live_named_fills([f for f in fills if isinstance(f, dict)]))
    return doc


NAMED_FILLS_RANGE_LIMIT = 2000


def live_named_fill_counts_by_day(
    db: Any, start_ymd: str, end_ymd: str
) -> tuple[dict[str, int], bool]:
    """Live (non-test) web_funnel_named_fills_v1 count per NY date in [start, end].

    One bounded range query on the date field. Returns (counts, ok). ok=False when
    the read failed or hit the limit, so callers keep the lead count null instead
    of showing a wrong number. Days with no fills are absent from counts (= 0).
    """
    if db is None or not start_ymd or not end_ymd:
        return {}, False
    try:
        col = db.collection(NAMED_FILLS_COLLECTION)
        try:
            from google.cloud.firestore_v1.base_query import FieldFilter

            query = col.where(filter=FieldFilter("date", ">=", start_ymd))
            query = query.where(filter=FieldFilter("date", "<=", end_ymd))
        except Exception:
            query = col.where("date", ">=", start_ymd).where("date", "<=", end_ymd)
        if hasattr(query, "limit"):
            query = query.limit(NAMED_FILLS_RANGE_LIMIT)
        snaps = list(query.stream())
    except Exception:
        return {}, False
    if len(snaps) >= NAMED_FILLS_RANGE_LIMIT:
        return {}, False
    counts: dict[str, int] = {}
    for snap in snaps:
        data = snap.to_dict() if hasattr(snap, "to_dict") else None
        if not isinstance(data, dict) or not data:
            continue
        day = str(data.get("date") or "")[:10]
        if not day:
            continue
        counts.setdefault(day, 0)
        if not fill_is_test(data):
            counts[day] += 1
    return counts, True


def leads_for_day(
    doc: dict[str, Any] | None, day: str, fallback_counts: dict[str, int] | None, fallback_ok: bool
) -> tuple[int | None, str]:
    """Lead count for one NY day: stored leads_named_fills, else live named fills.

    Never falls back to GA4 forms (completed_forms / estimate_submit).
    """
    if isinstance(doc, dict) and doc.get("leads_named_fills") is not None:
        try:
            return int(doc.get("leads_named_fills")), "leads_named_fills"
        except (TypeError, ValueError):
            pass
    if not fallback_ok:
        return None, "named_fills_unavailable"
    return int((fallback_counts or {}).get(day, 0)), "live_named_fills_fallback"


def install(module):
    if getattr(module, "_hawkstone_installed", False):
        return module
    orig_reason = module.exclusion_reason
    orig_summarize = module.summarize_ga4_event_rows
    orig_rollup = module.rollup_day
    extra_keys = (
        "address",
        "estimate_address",
        "custom_event_address",
        "page_path",
        "name",
        "estimate_name",
        "email",
        "user_email",
        "contact_email",
        "estimate_email",
    )
    def exclusion_reason(**kwargs):
        extra = {k: kwargs.pop(k, None) for k in extra_keys}
        reason = orig_reason(**kwargs)
        if reason:
            return reason
        candidates = list(extra.values()) + [kwargs.get("page_location")]
        for candidate in candidates:
            if is_test_address(candidate):
                return "test_address"
        return None
    def summarize_ga4_event_rows(rows):
        kept, extra_dropped = [], 0
        for row in rows or []:
            if row_has_test_address(row):
                try:
                    extra_dropped += int(row.get("count") or 0)
                except Exception:
                    pass
                continue
            kept.append(row)
        out = orig_summarize(kept)
        dropped = dict(out.get("dropped") or {})
        dropped["test_address"] = dropped.get("test_address", 0) + extra_dropped
        out["dropped"] = dropped
        filters = dict(out.get("filters") or {})
        filters.update({
            "test_address": TEST_ADDRESS_STREET,
            "test_address_lock_date": TEST_ADDRESS_LOCK_DATE,
            "test_address_grain": "event",
            "test_traffic": [
                "24 Hawkstone Way",
                "313 E Stonebridge Dr / 313 East Stonebridge Drive, Gilbert AZ",
                "Test Test",
                "Evan Day",
                "adchday@gmail.com",
                "evanrday23@gmail.com",
            ],
        })
        out["filters"] = filters
        return out
    def rollup_day(db, date_ymd=None):
        date_key = date_ymd or module.yesterday_ny_date()
        if not module.parse_date_ymd(date_key):
            raise ValueError("Invalid date; expected YYYY-MM-DD")
        ingest_info = {"attempted": False, "wrote": 0, "reason": "gmail_not_configured"}
        try:
            import importlib.util
            import sys
            ingest_path = Path(__file__).resolve().parent / "funnel_named_fills_ingest.py"
            cached = sys.modules.get("hs_funnel_named_fills_ingest")
            if cached is not None:
                ingest_mod = cached
            else:
                ispec = importlib.util.spec_from_file_location(
                    "hs_funnel_named_fills_ingest", ingest_path
                )
                ingest_mod = importlib.util.module_from_spec(ispec)
                sys.modules["hs_funnel_named_fills_ingest"] = ingest_mod
                ispec.loader.exec_module(ingest_mod)
            if ingest_mod.gmail_configured():
                ingest_info = ingest_mod.ingest_leads_at(db, date_ymd=date_key)
        except Exception:
            ingest_info = {"attempted": True, "wrote": 0, "reason": "ingest_failed"}
        ga4 = module.fetch_ga4_event_counts(date_key)
        ga4_raw = dict(ga4)
        if compact_str(ga4.get("ga4")) != "ok":
            # A failed GA4 fetch must not overwrite or create a partial day.
            error = compact_str(ga4.get("error")) or "ga4_not_ok"
            print(f"web_funnel_rollup_skipped date={date_key} reason={error.split(':')[0]}", flush=True)
            return {
                "wrote": False,
                "skipped": "ga4_not_ok",
                "collection": module.DAILY_COLLECTION,
                "id": date_key,
                "ga4": compact_str(ga4.get("ga4")) or "not_configured",
                "named_fills": None,
                "ingest": ingest_info,
            }
        fills = fetch_named_fills(db, date_key)
        ga4 = apply_named_fill_test_day(ga4, fills)
        doc = module.build_daily_doc(date_key, ga4)
        label_lead_and_ga4_counts(doc, ga4_raw, fills, ga4)
        db.collection(module.DAILY_COLLECTION).document(date_key).set(doc, merge=True)
        return {
            "wrote": True,
            "collection": module.DAILY_COLLECTION,
            "id": date_key,
            "doc": doc,
            "named_fills": len(fills),
            "ingest": ingest_info,
        }
    orig_compute_day_snapshot = module.compute_day_snapshot

    def compute_day_snapshot(db, date_ymd=None):
        """Yesterday snapshot: submits from the server-side lead store on the
        America/Phoenix day; sessions/starts stay GA4 (web_funnel_daily_v1)."""
        import importlib.util
        import sys

        sub_mod = sys.modules.get("hs_estimate_submits")
        if sub_mod is None:
            sub_path = Path(__file__).resolve().parent / "estimate_submits.py"
            sspec = importlib.util.spec_from_file_location("hs_estimate_submits", sub_path)
            sub_mod = importlib.util.module_from_spec(sspec)
            sys.modules["hs_estimate_submits"] = sub_mod
            sspec.loader.exec_module(sub_mod)
        date_key = sub_mod.resolve_phoenix_date(date_ymd)
        if date_key >= module.ny_now().date().isoformat():
            # The NY day is not over. A rollup now would freeze a partial day
            # as ga4=ok and later reads would never refresh it. Read-only.
            doc = module.read_daily_doc(db, date_key)
            payload = module.build_day_snapshot(doc, date_key)
            payload["auto_rollup"] = False
            payload["auto_rollup_reason"] = (
                "day_not_over" if module.autorollup_reason_for_doc(doc) else None
            )
            payload["auto_rollup_wrote"] = False
        else:
            payload = orig_compute_day_snapshot(db, date_key)
        submits = sub_mod.count_estimate_submits(db, date_key, fill_is_test)
        count = submits.get("count")
        payload["ga4_estimate_submit"] = payload.get("estimate_submit")
        payload["ga4_window"] = payload.get("window")
        payload["estimate_submit"] = count
        payload["lead"] = count
        payload["lead_source"] = sub_mod.SUBMITS_SOURCE if submits.get("ok") else "unavailable"
        payload["timezone"] = sub_mod.SUBMITS_TIMEZONE
        payload["window"] = submits.get("window")
        payload["submits"] = submits
        payload["session_to_submit"] = module.ratio(count, payload.get("sessions"))
        payload["start_to_submit"] = module.ratio(count, payload.get("estimate_start"))
        payload["session→submit"] = payload["session_to_submit"]
        payload["start→submit"] = payload["start_to_submit"]
        contract = dict(payload.get("contract") or {})
        contract["lead_definition"] = (
            "Calculator submits from the server-side lead record "
            "(web_funnel_named_fills_v1, written by the site when it sends the leads@ email), "
            "one per person per America/Phoenix day. Tests excluded. Not GA4, not the inbox."
        )
        contract["window"] = (
            "Submits: America/Phoenix 00:00-23:59 calendar day on received_at. "
            "Sessions/starts: GA4 daily doc for the same calendar date (America/New_York)."
        )
        payload["contract"] = contract
        return payload

    module.exclusion_reason = exclusion_reason
    module.summarize_ga4_event_rows = summarize_ga4_event_rows
    module.rollup_day = rollup_day
    module.compute_day_snapshot = compute_day_snapshot
    module._orig_compute_day_snapshot = orig_compute_day_snapshot
    module.is_test_address = is_test_address
    module.fill_is_test = fill_is_test
    module.live_named_fills = live_named_fills
    module.fetch_named_fills = fetch_named_fills
    module.apply_named_fill_test_day = apply_named_fill_test_day
    module.NAMED_FILLS_COLLECTION = NAMED_FILLS_COLLECTION
    module._orig_rollup_day = orig_rollup
    module._hawkstone_installed = True
    return module
