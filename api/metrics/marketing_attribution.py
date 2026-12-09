# -*- coding: utf-8 -*-
"""Inbound lead -> ad attribution: marketing_lead_attribution_v1 (happy-solar only).

One non-PII doc per inbound lead contact (doc id = GHL contactId).

Evidence ONLY from:
  - fb_quick_form_processed_v1 (Quick Form leads; ad ids copied from the sheet by the website)
  - web_funnel_named_fills_v1 UTMs / click ids (stored utm* fields + landingPage query)
Never GHL Lead Gen Medium "Website Inbound", GHL source, booking-hub, or Direct session source.

Channel precedence: paid_meta > paid_google > returning > organic_utm > organic_direct > unknown.
Paid beats organic. A returning contact who arrives through a paid ad stays paid so CPL per ad
still counts them; "returning" is recorded in channel_reasons.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
ATTRIBUTION_COLLECTION = "marketing_lead_attribution_v1"
STATUS_COLLECTION = "marketing_attribution_sync_v1"
QF_COLLECTION = "fb_quick_form_processed_v1"
FILLS_COLLECTION = "web_funnel_named_fills_v1"
OPP_COLLECTION = "ghl_opportunities_v2"
CONTACTS_COLLECTION = "ghl_contacts_v2"
WINDOW_DAYS = 3
QUERY_LIMIT = 5000
BATCH_LIMIT = 400

DOC_FIELDS = (
    "contactId", "lead_kind", "first_lead_at", "lead_date_et", "channel", "channel_reasons",
    "meta_campaign_id", "meta_adset_id", "meta_ad_id",
    "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "utm_id",
    "has_fbclid", "has_gclid", "landing_path", "source_refs", "opportunityId", "synced_at",
)
CHANNELS = ("paid_meta", "paid_google", "organic_utm", "organic_direct", "returning", "unknown")
META_SOURCES = {"fb", "facebook", "ig", "instagram", "meta", "facebook_ads", "fb_ads", "an", "msg"}


def _load(name: str, filename: str):
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _cac():
    return _load("hs_inbound_cac_for_attribution", "inbound_cac.py")


def _funnel_patch():
    return _load("hs_funnel_test_address_for_attribution", "funnel_test_address.py")


def compact(value: Any) -> str:
    return str(value or "").strip()


def parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = compact(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _digits(value: Any) -> str | None:
    text = compact(value)
    for prefix in ("ag:", "as:", "c:", "f:", "l:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    return text if text.isdigit() else None


def _landing_parts(fill: dict[str, Any]) -> tuple[str, dict[str, str]]:
    lp = compact(fill.get("landingPage") or fill.get("landing_page"))
    if not lp:
        return "", {}
    try:
        parts = urlsplit(lp if "://" in lp or lp.startswith("/") else "/" + lp)
        params = {k.lower(): (v[0] if v else "") for k, v in parse_qs(parts.query).items()}
        return parts.path or "/", params
    except Exception:
        return "", {}


def _stream(query) -> list[tuple[str, dict[str, Any]]]:
    return [(snap.id, snap.to_dict() or {}) for snap in query.stream()]


def _where(col, field: str, op: str, value: Any):
    try:
        from google.cloud.firestore_v1.base_query import FieldFilter

        return col.where(filter=FieldFilter(field, op, value))
    except Exception:
        return col.where(field, op, value)


def _iso_z(dt: datetime) -> str:
    # Match JS toISOString() (milliseconds + Z) so string range bounds sort correctly.
    u = dt.astimezone(timezone.utc)
    return u.strftime("%Y-%m-%dT%H:%M:%S.") + str(u.microsecond // 1000).zfill(3) + "Z"


def read_qf_window(db, start_utc: datetime, end_utc: datetime) -> list[tuple[str, dict[str, Any]]]:
    """QF docs whose finishedAt (ISO string) is in [start, end). Bounded range query."""
    col = db.collection(QF_COLLECTION)
    q = _where(col, "finishedAt", ">=", _iso_z(start_utc))
    q = _where(q, "finishedAt", "<", _iso_z(end_utc))
    rows = _stream(q.limit(QUERY_LIMIT))
    if len(rows) >= QUERY_LIMIT:
        raise RuntimeError("qf_query_limit_reached")
    return rows


def read_fills_window(db, start_day: str, end_day: str) -> list[tuple[str, dict[str, Any]]]:
    """Named fills with date in [start_day, end_day] (NY day strings). Bounded range query."""
    col = db.collection(FILLS_COLLECTION)
    q = _where(col, "date", ">=", start_day)
    q = _where(q, "date", "<=", end_day)
    rows = _stream(q.limit(QUERY_LIMIT))
    if len(rows) >= QUERY_LIMIT:
        raise RuntimeError("fills_query_limit_reached")
    return rows


def contact_ids_by_email(db, emails: list[str]) -> dict[str, str]:
    """In-process only: fill email -> GHL contactId via bounded 'in' queries (<=30)."""
    out: dict[str, str] = {}
    clean = sorted({compact(e).lower() for e in emails if "@" in compact(e)})
    for i in range(0, len(clean), 30):
        chunk = clean[i:i + 30]
        for field in ("emailLowerCase", "email"):
            rows = _stream(_where(db.collection(CONTACTS_COLLECTION), field, "in", chunk).limit(200))
            for cid, doc in rows:
                em = compact(doc.get(field)).lower()
                if em and em not in out:
                    out[em] = compact(doc.get("id")) or cid
    return out


def opportunities_by_contact(db, contact_ids: list[str]) -> dict[str, list[tuple[datetime, str]]]:
    """Per contact: sorted (createdAt, oppId). One bounded query per contact."""
    cac = _cac()
    out: dict[str, list[tuple[datetime, str]]] = {}
    for cid in sorted(set(c for c in contact_ids if c)):
        rows = _stream(_where(db.collection(OPP_COLLECTION), "contactId", "==", cid).limit(200))
        items = []
        for oid, opp in rows:
            if hasattr(cac, "is_non_funnel_pipeline") and cac.is_non_funnel_pipeline(opp.get("pipelineId")):
                continue
            created = parse_dt(opp.get("createdAt"))
            if created is not None:
                items.append((created, oid))
        out[cid] = sorted(items)
    return out


def fill_signals(fill: dict[str, Any]) -> dict[str, Any]:
    cac = _cac()
    ev = cac.fill_event_params(fill)
    path, params = _landing_parts(fill)
    utm_id = compact(fill.get("utmId") or fill.get("utm_id") or params.get("utm_id")) or None
    google_click = bool(
        ev.get("gclid") or ev.get("gbraid") or ev.get("wbraid")
        or params.get("gad_source") or params.get("gad_campaignid") or params.get("dclid")
    )
    us = ev.get("utm_source_folded") or ""
    um = ev.get("utm_medium_folded") or ""
    paid_medium = "paid" in um or "cpc" in um or "ppc" in um or "pmax" in um
    meta_paid = bool(ev.get("fbclid")) or (us in META_SOURCES and paid_medium)
    google_paid = (not meta_paid) and (google_click or cac.is_google_paid_event(ev))
    has_utm = any(
        compact(ev.get(k)) for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
    ) or bool(utm_id)
    return {
        "meta_paid": meta_paid,
        "google_paid": google_paid,
        "has_utm": has_utm,
        "has_params": bool(params) or has_utm,
        "has_fbclid": bool(ev.get("fbclid")),
        "has_gclid": google_click,
        "utm_source": compact(ev.get("utm_source")) or None,
        "utm_medium": compact(ev.get("utm_medium")) or None,
        "utm_campaign": compact(ev.get("utm_campaign")) or None,
        "utm_content": compact(ev.get("utm_content")) or None,
        "utm_term": compact(ev.get("utm_term")) or None,
        "utm_id": utm_id,
        "landing_path": path or None,
        "us_folded": us,
        "um_folded": um,
    }


def build_docs(
    qf_rows: list[tuple[str, dict[str, Any]]],
    fill_rows: list[tuple[str, dict[str, Any]]],
    email_to_contact: dict[str, str],
    opps: dict[str, list[tuple[datetime, str]]],
    now: datetime,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    patch = _funnel_patch()
    leads: dict[str, dict[str, Any]] = {}
    stats = {"qf_docs": 0, "qf_without_contact": 0, "fills": 0, "fills_test": 0, "fills_without_contact": 0}

    def lead(cid: str) -> dict[str, Any]:
        return leads.setdefault(cid, {"contactId": cid, "events": [], "source_refs": [], "opportunityId": None})

    for doc_id, qf in qf_rows:
        if compact(qf.get("status")) and compact(qf.get("status")) != "done":
            continue
        if compact(qf.get("outcome")) == "skipped_invalid":
            continue
        stats["qf_docs"] += 1
        cid = compact(qf.get("contactId"))
        if not cid:
            stats["qf_without_contact"] += 1
            continue
        at = parse_dt(qf.get("createdTime")) or parse_dt(qf.get("finishedAt"))
        item = lead(cid)
        item["events"].append({"kind": "quick_form", "at": at, "qf": qf})
        item["source_refs"].append(QF_COLLECTION + "/" + doc_id)
        if not item["opportunityId"] and compact(qf.get("opportunityId")):
            item["opportunityId"] = compact(qf.get("opportunityId"))

    for _doc_id, fill in fill_rows:
        stats["fills"] += 1
        if patch.fill_is_test(fill):
            stats["fills_test"] += 1
            continue
        cid = compact(fill.get("ghlContactId")) or email_to_contact.get(compact(fill.get("email")).lower(), "")
        if not cid:
            stats["fills_without_contact"] += 1
            continue
        at = parse_dt(fill.get("received_at"))
        if at is None and len(compact(fill.get("date"))) >= 10:
            at = datetime.fromisoformat(compact(fill.get("date"))[:10]).replace(tzinfo=NY)
        item = lead(cid)
        item["events"].append({"kind": "website_estimate", "at": at, "fill": fill})
        # Named-fill doc ids embed the email slug, so reference by leadId instead.
        ref_id = compact(fill.get("leadId"))
        item["source_refs"].append(
            FILLS_COLLECTION + "/leadId:" + ref_id if ref_id else FILLS_COLLECTION + "/date:" + compact(fill.get("date"))[:10]
        )
        if not item["opportunityId"] and compact(fill.get("ghlOpportunityId")):
            item["opportunityId"] = compact(fill.get("ghlOpportunityId"))

    docs = []
    for cid, item in leads.items():
        far = datetime.max.replace(tzinfo=timezone.utc)
        events = sorted(item["events"], key=lambda e: e["at"] or far)
        first = events[0]
        first_at = first["at"]
        reasons: list[str] = []
        qf_events = [e for e in events if e["kind"] == "quick_form"]
        fill_events = [e for e in events if e["kind"] == "website_estimate"]
        meta_campaign = meta_adset = meta_ad = None
        utms = {k: None for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "utm_id")}
        meta_fill_utms = {k: None for k in utms}
        has_fbclid = has_gclid = False
        landing_path = None
        meta_paid = bool(qf_events)
        google_paid = organic_utm = organic_direct = False
        if qf_events:
            reasons.append("fb_quick_form")
            qf = qf_events[0]["qf"]
            meta_campaign = _digits(qf.get("campaignId"))
            meta_adset = _digits(qf.get("adsetId"))
            meta_ad = _digits(qf.get("adId"))
        for e in fill_events:
            sig = fill_signals(e["fill"])
            for k in utms:
                if utms[k] is None and sig[k]:
                    utms[k] = sig[k]
            has_fbclid = has_fbclid or sig["has_fbclid"]
            has_gclid = has_gclid or sig["has_gclid"]
            landing_path = landing_path or sig["landing_path"]
            if sig["meta_paid"]:
                for k in meta_fill_utms:
                    if meta_fill_utms[k] is None and sig[k]:
                        meta_fill_utms[k] = sig[k]
                meta_paid = True
                reasons.append("fbclid" if sig["has_fbclid"] else "utm " + (sig["us_folded"] or "facebook") + "/" + (sig["um_folded"] or "paid"))
            elif sig["google_paid"]:
                google_paid = True
                reasons.append("gclid" if sig["has_gclid"] else "utm " + (sig["us_folded"] or "google") + "/" + (sig["um_folded"] or "paid"))
            elif sig["has_utm"]:
                organic_utm = True
                reasons.append("utm " + (sig["us_folded"] or "?") + "/" + (sig["um_folded"] or "?"))
            elif sig["landing_path"] and not sig["has_params"]:
                organic_direct = True
                reasons.append("landing_no_params")
        if meta_paid:
            if meta_campaign is None:
                meta_campaign = _digits(meta_fill_utms["utm_id"])
            if meta_ad is None:
                meta_ad = _digits(meta_fill_utms["utm_content"])
            if meta_adset is None:
                meta_adset = _digits(meta_fill_utms["utm_term"])

        returning = False
        if first_at is not None:
            returning = any(o[0] < first_at - timedelta(minutes=5) for o in opps.get(cid, []))
        if returning:
            reasons.append("returning_prior_opportunity")

        if meta_paid:
            channel = "paid_meta"
        elif google_paid:
            channel = "paid_google"
        elif returning:
            channel = "returning"
        elif organic_utm:
            channel = "organic_utm"
        elif organic_direct:
            channel = "organic_direct"
        else:
            channel = "unknown"

        if not item["opportunityId"] and first_at is not None:
            after = [o for o in opps.get(cid, []) if o[0] >= first_at - timedelta(minutes=5)]
            if after:
                item["opportunityId"] = after[0][1]

        docs.append({
            "contactId": cid,
            "lead_kind": first["kind"],
            "first_lead_at": first_at,
            "lead_date_et": first_at.astimezone(NY).date().isoformat() if first_at else None,
            "channel": channel,
            "channel_reasons": list(dict.fromkeys(reasons)),
            "meta_campaign_id": meta_campaign,
            "meta_adset_id": meta_adset,
            "meta_ad_id": meta_ad,
            **utms,
            "has_fbclid": has_fbclid,
            "has_gclid": has_gclid,
            "landing_path": landing_path,
            "source_refs": sorted(set(item["source_refs"])),
            "opportunityId": item["opportunityId"],
            "synced_at": now,
        })
    return docs, stats


PAID_CHANNELS = ("paid_meta", "paid_google")


def merge_with_existing(docs: list[dict[str, Any]], existing: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """A rolling window only sees recent events. Keep the earlier first lead and keep a paid
    channel already stored, so a later organic/returning event never overwrites paid evidence."""
    out = []
    for doc in docs:
        old = existing.get(doc["contactId"])
        if not old:
            out.append(doc)
            continue
        merged = dict(doc)
        old_first = parse_dt(old.get("first_lead_at"))
        new_first = parse_dt(doc.get("first_lead_at"))
        old_is_earlier = old_first is not None and (new_first is None or old_first < new_first)
        if old_is_earlier:
            merged["first_lead_at"] = old.get("first_lead_at")
            merged["lead_date_et"] = old.get("lead_date_et")
            merged["lead_kind"] = old.get("lead_kind") or doc.get("lead_kind")
        old_ch, new_ch = old.get("channel"), doc.get("channel")
        rank = {"paid_meta": 0, "paid_google": 1, "returning": 2, "organic_utm": 3, "organic_direct": 4, "unknown": 5}
        if old_is_earlier:
            # Channel belongs to the first lead. A later paid touch only upgrades a non-paid first lead.
            if old_ch in PAID_CHANNELS or new_ch not in PAID_CHANNELS:
                merged["channel"] = old_ch or new_ch
            else:
                merged["channel"] = new_ch
        elif new_first is not None and old_first is not None and new_first < old_first:
            if new_ch in PAID_CHANNELS or old_ch not in PAID_CHANNELS:
                merged["channel"] = new_ch
            else:
                merged["channel"] = old_ch
        else:
            merged["channel"] = min((old_ch, new_ch), key=lambda c: rank.get(c, 9))
        merged["channel_reasons"] = list(dict.fromkeys(list(old.get("channel_reasons") or []) + list(doc.get("channel_reasons") or [])))
        merged["source_refs"] = sorted(set(list(old.get("source_refs") or []) + list(doc.get("source_refs") or [])))
        detail_keys = ("meta_campaign_id", "meta_adset_id", "meta_ad_id",
                       "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "utm_id", "landing_path")
        if old_is_earlier and merged.get("channel") == old_ch:
            # Details follow the first lead whose channel was kept.
            for key in detail_keys:
                merged[key] = old.get(key)
        else:
            for key in detail_keys:
                if merged.get(key) in (None, "") and old.get(key) not in (None, ""):
                    merged[key] = old.get(key)
        if old.get("opportunityId") and (old_is_earlier or not merged.get("opportunityId")):
            merged["opportunityId"] = old.get("opportunityId")
        if merged.get("channel") != "paid_meta":
            merged["meta_campaign_id"] = merged["meta_adset_id"] = merged["meta_ad_id"] = None
        merged["has_fbclid"] = bool(doc.get("has_fbclid") or old.get("has_fbclid"))
        merged["has_gclid"] = bool(doc.get("has_gclid") or old.get("has_gclid"))
        out.append(merged)
    return out


def read_existing(db, contact_ids: list[str]) -> dict[str, dict[str, Any]]:
    col = db.collection(ATTRIBUTION_COLLECTION)
    refs = [col.document(c) for c in sorted(set(contact_ids))]
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(refs), 300):
        for snap in db.get_all(refs[i:i + 300]):
            if getattr(snap, "exists", False):
                out[snap.id] = snap.to_dict() or {}
    return out


def resolve_window(since: str | None, now: datetime) -> tuple[datetime, datetime]:
    end_utc = now.astimezone(timezone.utc)
    if since:
        start_local = datetime.fromisoformat(since[:10]).replace(tzinfo=NY)
    else:
        today_ny = now.astimezone(NY).date()
        start_local = datetime.combine(today_ny - timedelta(days=WINDOW_DAYS), datetime.min.time(), tzinfo=NY)
    return start_local.astimezone(timezone.utc), end_utc


def run_sync(db, since: str | None = None, dry_run: bool = False, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    start_utc, end_utc = resolve_window(since, now)
    start_day = start_utc.astimezone(NY).date().isoformat()
    end_day = end_utc.astimezone(NY).date().isoformat()
    status_ref = db.collection(STATUS_COLLECTION).document("latest")

    def fail(error: str) -> dict[str, Any]:
        if not dry_run:
            status_ref.set({"last_run_at": now, "window_since": start_day, "docs_written": 0, "error": error}, merge=True)
        return {"ok": False, "error": error, "docs_written": 0}

    try:
        qf_rows = read_qf_window(db, start_utc, end_utc)
        fill_rows = read_fills_window(db, start_day, end_day)
    except Exception as exc:
        return fail("source_read_failed:" + type(exc).__name__)

    need_email = [compact(f.get("email")) for _, f in fill_rows if not compact(f.get("ghlContactId"))]
    try:
        email_map = contact_ids_by_email(db, need_email) if need_email else {}
        cids = [compact(q.get("contactId")) for _, q in qf_rows]
        cids += [compact(f.get("ghlContactId")) for _, f in fill_rows]
        cids += list(email_map.values())
        opps = opportunities_by_contact(db, [c for c in cids if c])
    except Exception as exc:
        return fail("join_read_failed:" + type(exc).__name__)

    try:
        docs, stats = build_docs(qf_rows, fill_rows, email_map, opps, now)
        existing = read_existing(db, [d["contactId"] for d in docs])
        docs = merge_with_existing(docs, existing)
    except Exception as exc:
        return fail("build_or_existing_read_failed:" + type(exc).__name__)
    by_channel = {c: 0 for c in CHANNELS}
    for d in docs:
        by_channel[d["channel"]] += 1
    written = 0
    if not dry_run:
        col = db.collection(ATTRIBUTION_COLLECTION)
        try:
            for i in range(0, len(docs), BATCH_LIMIT):
                batch = db.batch()
                for d in docs[i:i + BATCH_LIMIT]:
                    batch.set(col.document(d["contactId"]), d)
                batch.commit()
                written += len(docs[i:i + BATCH_LIMIT])
        except Exception as exc:
            # Full-doc upserts are idempotent: the next run rewrites the same docs.
            error = "write_failed_after_" + str(written) + ":" + type(exc).__name__
            status_ref.set({"last_run_at": now, "window_since": start_day, "docs_written": written, "error": error}, merge=True)
            return {"ok": False, "error": error, "docs_written": written}
        status_ref.set({"last_run_at": now, "window_since": start_day, "docs_written": written, "error": None}, merge=True)
    preview = []
    if dry_run:
        keys = ("contactId", "lead_kind", "lead_date_et", "channel", "channel_reasons", "meta_campaign_id")
        preview = [{k: d[k] for k in keys} for d in docs]
    return {
        "ok": True,
        "dry_run": dry_run,
        "window_since": start_day,
        "window_until": end_day,
        "docs_built": len(docs),
        "docs_written": written,
        "by_channel": by_channel,
        **stats,
        "preview": preview,
    }
