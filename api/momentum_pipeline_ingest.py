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
    carry_stage_since,
    match_sales_to_report,
    parse_report,
)

SNAPSHOT_COLLECTION = "momentum_pipeline_snapshots_v1"
LATEST_COLLECTION = "momentum_pipeline_v1"
LATEST_DOC_ID = "latest"
SECRET_ENV = "MOMENTUM_INGEST_SECRET"
SalesLoader = Callable[[Any, str, str], list[dict[str, Any]]]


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
        {"contact_id": r["contact_id"], "project_number": r["project_number"], "match": r["match"]}
        for r in result.get("matched_rows") or []
    ]
    return out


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
    is_latest = not previous or str(previous.get("report_date") or "") <= snap["report_date"]
    result = {
        "ok": True,
        "report_date": snap["report_date"],
        "projects": len(snap["projects"]),
        "stips": len(snap["stips"]),
        "missing_sales": len((snap.get("missing_sales") or {}).get("missing") or []),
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


def poll_gmail(db, *, fetch=None, sales_loader: SalesLoader | None = None, dry_run: bool = False) -> dict[str, Any]:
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
