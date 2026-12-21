# -*- coding: utf-8 -*-

"""/api/momentum_pipeline_ingest

Daily ingest of Momentum's "TPP CA Pipeline Report" xlsx.

GET   Vercel cron (Authorization: Bearer $CRON_SECRET). Polls the
      projectupdates@ mailbox read-only (momentum_gmail.py), and ingests the
      newest report when its date is not stored yet. ?dry_run=1 parses and
      returns counts without writing.
POST  Manual upload fallback. Body is the raw .xlsx. Allowed for the settings
      admin (Basic) or Bearer $MOMENTUM_INGEST_SECRET. Header X-Filename
      carries the file name (used for the report date if the sheet lacks it).

Storage (Firestore DB happy-solar):
  momentum_pipeline_snapshots_v1/{report_date}   one doc per report date
  momentum_pipeline_v1/latest                    copy of the newest snapshot
Writes are set() on a doc keyed by report date, so re-running a day replaces
that day. An older report never replaces latest. The dashboard reads latest
only (1 read per view).

Missing sales runs the locked Sales contract once per ingest
(metrics/sales.py compute_sales, unchanged) and keeps only Momentum installer
rows: contactId, customer name, sold date, salesperson. No phone, email or
address is stored.

Retention check (retention_check): each ops_step == "Retention" project is
linked to a GHL contact and its stage is read from the warehouse mirror
(ghl_contacts_v2 by lastName, ghl_opportunities_v2 by contactId, in chunks of
30; ghl_pipelines_v2 for stage names). Read-only: no GHL API call and no
write besides the two snapshot docs above. A failure stores
{"error": "retention_unavailable"} and the report is still saved.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

API_DIR = Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from metrics.momentum_pipeline_report import (
    MAX_XLSX_BYTES,
    MISSING_SALE_LOOKBACK_DAYS,
    RETENTION_UNCERTAIN_TIERS,
    best_contact_match,
    build_retention_check,
    carry_stage_since,
    contact_ties_link,
    is_retention,
    last_name_variants,
    link_reliable,
    match_sales_to_report,
    parse_report,
)

SNAPSHOT_COLLECTION = "momentum_pipeline_snapshots_v1"
LATEST_COLLECTION = "momentum_pipeline_v1"
LATEST_DOC_ID = "latest"
SECRET_ENV = "MOMENTUM_INGEST_SECRET"
SalesLoader = Callable[[Any, str, str], list[dict[str, Any]]]
RetentionLoader = Callable[[Any, dict[str, Any]], dict[str, Any]]

# Retention check: warehouse mirror reads only (no GHL API, no writes).
CONTACT_COLLECTION = "ghl_contacts_v2"
OPP_COLLECTION = "ghl_opportunities_v2"
PIPELINE_COLLECTION = "ghl_pipelines_v2"
FIRESTORE_IN_LIMIT = 30
SOLD_DATE_FIELD_ID = "P9oBjgbZjJdeE0OkBj9T"
# Name fields only: phone, email and address are never selected.
RETENTION_CONTACT_FIELDS = ("id", "firstName", "lastName", "contactName", "customFields")
RETENTION_OPP_FIELDS = ("id", "contactId", "pipelineId", "pipelineStageId", "status", "deleted")


def _header(headers, name: str) -> str:
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    value = getter(name)
    return "" if value is None else str(value)


def _bearer_matches(headers, secret: str) -> bool:
    if not secret:
        return False
    auth = _header(headers, "Authorization")
    if not auth.lower().startswith("bearer "):
        return False
    presented = auth.split(" ", 1)[1].strip()
    try:
        return bool(presented) and hmac.compare_digest(presented.encode("utf-8"), secret.encode("utf-8"))
    except Exception:
        return False


def cron_authorized(headers) -> bool:
    return _bearer_matches(headers, os.environ.get("CRON_SECRET") or "")


def upload_authorized(headers) -> bool:
    from copilot.auth import SETTINGS_ADMIN_ROLE, identity_from_headers

    basic = identity_from_headers(headers)
    if basic is not None and basic.role == SETTINGS_ADMIN_ROLE:
        return True
    return _bearer_matches(headers, os.environ.get(SECRET_ENV) or "")


def get_db():
    from empower_portal_ingest import get_db as _get_db

    return _get_db()


def load_latest(db) -> dict[str, Any] | None:
    snap = db.collection(LATEST_COLLECTION).document(LATEST_DOC_ID).get()
    if not getattr(snap, "exists", False):
        return None
    data = snap.to_dict() or {}
    return data if isinstance(data, dict) else None


def momentum_sales(db, start: str, end: str) -> list[dict[str, Any]]:
    """Locked Sales grain, Momentum installer rows only. Read-only."""
    from metrics.essential_sales import CLIENT_FIELD_ID, INSTALLER_FIELD_ID, client_display, custom_field_raw, raw_text
    from metrics.sales import SalesMetricContract, compute_sales
    from metrics.sales_list import normalize_installer_tab

    rows: list[dict[str, Any]] = []

    def on_sale(*, opp, contact, contact_id, sold_date, salesperson):
        installer = raw_text(custom_field_raw(contact, INSTALLER_FIELD_ID)).strip()
        if normalize_installer_tab(installer) != "momentum":
            return
        rows.append({
            "contact_id": str(contact_id or ""),
            "customer": client_display(contact, custom_field_raw(contact, CLIENT_FIELD_ID)),
            "sold_date": str(sold_date or ""),
            "salesperson": str(salesperson or ""),
        })

    y, m = int(end[:4]), int(end[5:7])
    compute_sales(db, SalesMetricContract(), year=y, month=m, tz="America/New_York", start=start, end=end, on_sale=on_sale)
    return rows


def _slim_missing(result: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    out["matched_rows"] = [
        {"contact_id": r["contact_id"], "project_number": r["project_number"], "match": r["match"],
         **({"ambiguous": True} if r.get("ambiguous") else {})}
        for r in result.get("matched_rows") or []
    ]
    return out


def _stream_in(db, collection: str, field: str, values, fields) -> list[Any]:
    """where(field in chunk) for chunks of <= 30 values. Read-only."""
    clean = list(dict.fromkeys(str(v) for v in values if v))
    snaps: list[Any] = []
    for i in range(0, len(clean), FIRESTORE_IN_LIMIT):
        query = db.collection(collection).where(field, "in", clean[i : i + FIRESTORE_IN_LIMIT])
        select = getattr(query, "select", None)
        if select is not None:
            query = select(list(fields))
        snaps.extend(query.stream())
    return snaps


def _sold_day(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ms = float(value)
        if ms > 1e11:
            return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat()
        return None
    text = str(value).strip()
    if text.isdigit() and len(text) >= 12:
        return _sold_day(int(text))
    return text[:10] if len(text) >= 10 and text[4] == "-" and text[7] == "-" else None


def _contact_name(d: dict[str, Any]) -> str:
    first = " ".join(str(d.get("firstName") or "").split())
    last = " ".join(str(d.get("lastName") or "").split())
    if first or last:
        return f"{first} {last}".strip()
    return " ".join(str(d.get("contactName") or "").split())


def _stage_id_sets() -> tuple[frozenset[str], frozenset[str]]:
    from metrics.sales_cancellations import MetricContract

    contract = MetricContract()
    return frozenset(contract.sold_stage_ids), frozenset(contract.cancelled_stage_ids)


def retention_check(db, snap: dict[str, Any], *, stage_ids: tuple[Any, Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Retention projects vs the GHL stage in the warehouse mirror. Read-only.

    Links each ops_step == "Retention" project to a contact: matched_rows from
    the missing-sales check first, then match_tier (name + sale date) against
    ghl_contacts_v2 by lastName. A sales-list link that would be reliable is
    also checked against the same ghl_contacts_v2 lookup (contact_ties_link):
    the sales list only covers the loaded window, so another contact with the
    same name sold outside it marks the link ambiguous (stays red). The
    contacts are loaded once for both uses. The stage comes from all of that contact's
    ghl_opportunities_v2 rows (contactId in chunks of 30), so a project that
    sits in another stage is still seen. Bounded: about one query per 30
    values per collection, plus the pipeline docs for stage names.
    """
    sold_ids, cancelled_ids = stage_ids or _stage_id_sets()
    projects = [p for p in snap.get("projects") or [] if is_retention(p)]
    matched = {
        r.get("project_number"): r
        for r in (snap.get("missing_sales") or {}).get("matched_rows") or []
        if r.get("project_number") and r.get("contact_id")
    }
    links: dict[str, dict[str, Any]] = {}
    for p in projects:
        m = matched.get(p.get("project_number"))
        if m:
            tier = str(m.get("match") or "")
            # Stored matched_rows are slim (no sale-side name/date): only an
            # exact tier is reliable unless the row still carries them.
            # "ambiguous" = another sold contact ties at this tier or better
            # (set by match_sales_to_report); never reliable.
            ambiguous = bool(m.get("ambiguous"))
            links[p["project_number"]] = {
                "contact_id": str(m["contact_id"]),
                "tier": tier,
                "match": "sale:" + tier + (" (ambiguous)" if ambiguous else ""),
                "uncertain": ambiguous or tier in RETENTION_UNCERTAIN_TIERS,
                "reliable": link_reliable(tier, ambiguous, p, m.get("customer"), m.get("sold_date")),
            }
    # A sales-list link that would clear is only as good as the loaded sales
    # window: a same-name contact sold before it (or after the report date)
    # was never compared. Those projects also get the lastName lookup below.
    tie_check = [p for p in projects if (links.get(p.get("project_number")) or {}).get("reliable")]
    rest = [p for p in projects if p.get("project_number") not in links]
    contacts: dict[str, dict[str, Any]] = {}
    if rest or tie_check:
        lasts = [v for p in rest + tie_check for v in last_name_variants(p.get("customer"))]
        # Errors propagate: ingest stores retention_unavailable, nothing clears.
        for s in _stream_in(db, CONTACT_COLLECTION, "lastName", lasts, RETENTION_CONTACT_FIELDS):
            d = s.to_dict() or {}
            cid = str(d.get("id") or getattr(s, "id", "") or "")
            if not cid:
                continue
            raw = None
            for cf in d.get("customFields") or []:
                if isinstance(cf, dict) and str(cf.get("id") or "") == SOLD_DATE_FIELD_ID:
                    raw = cf.get("value") if cf.get("value") not in (None, "") else cf.get("fieldValueString")
            contacts[cid] = {"id": cid, "customer": _contact_name(d), "sold_date": _sold_day(raw)}
    for p in tie_check:
        link = links[p["project_number"]]
        if contact_ties_link(p, contacts.values(), link["contact_id"], link["tier"]):
            link.update(match="sale:" + link["tier"] + " (ambiguous)", uncertain=True, reliable=False)
    for link in links.values():
        link.pop("tier", None)
    if rest:
        for p in rest:
            hit = best_contact_match(p, contacts.values())
            if hit:
                cid, tier, ambiguous = hit
                c = contacts.get(cid) or {}
                links[p["project_number"]] = {
                    "contact_id": cid,
                    "match": tier + (" (ambiguous)" if ambiguous else ""),
                    "uncertain": ambiguous or tier in RETENTION_UNCERTAIN_TIERS,
                    "reliable": link_reliable(tier, ambiguous, p, c.get("customer"), c.get("sold_date")),
                }
    opps_by_contact: dict[str, list[dict[str, Any]]] = {}
    pipeline_ids: list[str] = []
    contact_ids = sorted({link["contact_id"] for link in links.values()})
    for s in _stream_in(db, OPP_COLLECTION, "contactId", contact_ids, RETENTION_OPP_FIELDS):
        d = s.to_dict() or {}
        opps_by_contact.setdefault(str(d.get("contactId") or ""), []).append(d)
        if d.get("pipelineId"):
            pipeline_ids.append(str(d["pipelineId"]))
    stage_names: dict[str, str] = {}
    wanted = set(pipeline_ids)
    # Few docs; the id field may be missing, so stream and use id or snap.id
    # (as appointment_outcomes.pipeline_name_lookup does). Read-only.
    for s in (db.collection(PIPELINE_COLLECTION).stream() if wanted else []):
        d = s.to_dict() or {}
        if str(d.get("id") or getattr(s, "id", "") or "") not in wanted:
            continue
        for stage in d.get("stages") or []:
            if isinstance(stage, dict) and stage.get("id") and stage.get("name"):
                stage_names.setdefault(str(stage["id"]), " ".join(str(stage["name"]).split()))
    return build_retention_check(
        projects,
        links,
        opps_by_contact,
        stage_names,
        sold_ids,
        cancelled_ids,
        checked_at=(now or datetime.now(timezone.utc)).isoformat(),
    )


def build_snapshot(
    data: bytes,
    filename: str,
    *,
    previous: dict[str, Any] | None,
    sales: list[dict[str, Any]] | None,
    source: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    snap = parse_report(data, filename)
    carry_stage_since(snap["projects"], previous, snap["report_date"])
    if sales is not None:
        snap["missing_sales"] = _slim_missing(match_sales_to_report(sales, snap["projects"], snap["report_date"]))
    else:
        snap["missing_sales"] = {"error": "sales_unavailable", "missing": []}
    snap["source"] = {k: v for k, v in source.items() if k in ("kind", "message_id", "filename", "received_ms")}
    snap["ingested_at"] = (now or datetime.now(timezone.utc)).isoformat()
    snap["schema"] = "momentum_pipeline_snapshot_v1"
    return snap


def ingest(
    db,
    data: bytes,
    filename: str,
    source: dict[str, Any],
    *,
    sales_loader: SalesLoader | None = None,
    retention_loader: RetentionLoader | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    if not data or len(data) > MAX_XLSX_BYTES:
        raise ValueError("size")
    previous = load_latest(db)
    loader = sales_loader or momentum_sales
    report_day = parse_report(data, filename)["report_date"]
    start = (date.fromisoformat(report_day) - timedelta(days=MISSING_SALE_LOOKBACK_DAYS)).isoformat()
    try:
        sales = loader(db, start, report_day)
    except Exception as exc:
        print(f"momentum_pipeline_ingest sales_unavailable {type(exc).__name__}", file=sys.stderr)
        sales = None
    snap = build_snapshot(data, filename, previous=previous, sales=sales, source=source, now=now)
    try:
        snap["retention_check"] = (retention_loader or retention_check)(db, snap)
    except Exception as exc:
        print(f"momentum_pipeline_ingest retention_unavailable {type(exc).__name__}", file=sys.stderr)
        snap["retention_check"] = {"error": "retention_unavailable"}
    is_latest = not previous or str(previous.get("report_date") or "") <= snap["report_date"]
    result = {
        "ok": True,
        "report_date": snap["report_date"],
        "projects": len(snap["projects"]),
        "stips": len(snap["stips"]),
        "missing_sales": len((snap.get("missing_sales") or {}).get("missing") or []),
        "retention_flagged": (snap.get("retention_check") or {}).get("flagged"),
        "latest": is_latest,
        "dry_run": bool(dry_run),
        "writes": 0,
    }
    if dry_run:
        return result
    db.collection(SNAPSHOT_COLLECTION).document(snap["report_date"]).set(snap)
    result["writes"] = 1
    if is_latest:
        db.collection(LATEST_COLLECTION).document(LATEST_DOC_ID).set(snap)
        result["writes"] = 2
    return result


def poll_gmail(
    db,
    *,
    fetch=None,
    sales_loader: SalesLoader | None = None,
    retention_loader: RetentionLoader | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    import momentum_gmail

    missing = momentum_gmail.missing_env()
    if missing and fetch is None:
        return {"ok": False, "error": "missing_env", "missing": missing}
    found = (fetch or momentum_gmail.find_latest_report)()
    if not found:
        return {"ok": True, "skipped": "no_report_email"}
    latest = load_latest(db) or {}
    if (latest.get("source") or {}).get("message_id") == found["message_id"]:
        return {"ok": True, "skipped": "already_ingested", "report_date": latest.get("report_date")}
    return ingest(
        db,
        found["data"],
        found["filename"],
        {"kind": "gmail", "message_id": found["message_id"], "filename": found["filename"], "received_ms": found.get("received_ms")},
        sales_loader=sales_loader,
        retention_loader=retention_loader,
        dry_run=dry_run,
    )


def write_json(req, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, default=str).encode("utf-8")
    req.send_response(status)
    req.send_header("Content-Type", "application/json; charset=utf-8")
    req.send_header("Cache-Control", "no-store")
    req.send_header("Content-Length", str(len(body)))
    req.end_headers()
    req.wfile.write(body)


def _error_line(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}"


class handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def do_GET(self) -> None:
        if not cron_authorized(self.headers):
            write_json(self, 401, {"ok": False, "error": "unauthorized"})
            return
        import momentum_gmail

        if momentum_gmail.missing_env():
            # Gmail polling is retired: the daily report is POSTed to this
            # endpoint instead. Skip cleanly so the cron never returns 500.
            write_json(self, 200, {"ok": True, "skipped": "gmail not configured"})
            return
        dry = (parse_qs(urlparse(self.path).query).get("dry_run", [""])[0] or "") in ("1", "true")
        try:
            result = poll_gmail(get_db(), dry_run=dry)
        except Exception as exc:
            print("momentum_pipeline_ingest poll_failed " + _error_line(exc), file=sys.stderr)
            write_json(self, 502, {"ok": False, "error": "poll_failed"})
            return
        write_json(self, 200 if result.get("ok") else 500, result)

    def do_POST(self) -> None:
        if not upload_authorized(self.headers):
            write_json(self, 401, {"ok": False, "error": "unauthorized"})
            return
        try:
            length = int(_header(self.headers, "Content-Length") or "0")
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_XLSX_BYTES:
            write_json(self, 400, {"ok": False, "error": "invalid_body"})
            return
        data = self.rfile.read(length)
        filename = _header(self.headers, "X-Filename")[:200]
        dry = (parse_qs(urlparse(self.path).query).get("dry_run", [""])[0] or "") in ("1", "true")
        try:
            result = ingest(get_db(), data, filename, {"kind": "upload", "filename": filename}, dry_run=dry)
        except ValueError:
            write_json(self, 400, {"ok": False, "error": "not_a_pipeline_report"})
            return
        except Exception as exc:
            print("momentum_pipeline_ingest upload_failed " + _error_line(exc), file=sys.stderr)
            write_json(self, 500, {"ok": False, "error": "warehouse_unavailable"})
            return
        write_json(self, 200, result)


Handler = handler
