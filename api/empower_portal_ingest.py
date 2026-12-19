# -*- coding: utf-8 -*-

"""POST /api/empower_portal_ingest

Weekday box routine posts the NYHEP EmPower+ snapshot. The shared secret is
NYHEP_INGEST_SECRET, sent as Authorization: Bearer or X-Webhook-Secret.
GET never writes. Re-posting one snapshot replaces that history row.
After the latest and snapshot documents are written, open stage events in
``nyhep_empower_stage_events`` are moved forward for this check only.
An enrollment in the stored latest but missing from this check is carried as a
hidden row at the next Stage Guide step (``metrics.nyhep_hidden_steps``).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any


API_DIR = Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from metrics.empower_portal_metrics import build_portal_view, contains_forbidden_keys, strip_portal_fields
from metrics.nyhep_hidden_steps import HIDDEN_FIELDS, carry_hidden_steps
from metrics.nyhep_rejected import load_registry, save_registry, update_registry
from metrics.nyhep_stage_events import sync_stage_events


ENV_NAME = "NYHEP_INGEST_SECRET"
LATEST_COLLECTION = "nyhep_empower_portal"
LATEST_DOC_ID = "latest"
SNAPSHOT_COLLECTION = "nyhep_empower_portal_snapshots"
MAX_BODY_BYTES = 900_000
_SNAPSHOT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_PROJECT_FIELDS = (
    "id",
    "customer",
    "city",
    "county",
    "enrolled",
    "status",
    "step",
    "stepStatus",
    "onTodo",
    "due",
    "initialProcess",
    "tier",
    "installer",
    "program",
    "projectType",
    "todoStep",
) + HIDDEN_FIELDS
_CHANGE_FIELDS = ("id", "customer", "change")


def header_value(headers, name: str) -> str:
    if headers is None:
        return ""
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == name.lower():
                return "" if value is None else str(value)
        return ""
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    value = getter(name)
    return "" if value is None else str(value)


def write_json(req: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, default=str).encode("utf-8")
    req.send_response(status)
    req.send_header("Content-Type", "application/json; charset=utf-8")
    req.send_header("Cache-Control", "no-store")
    req.send_header("Content-Length", str(len(body)))
    req.end_headers()
    req.wfile.write(body)


def ingest_secret() -> str:
    return str(os.environ.get(ENV_NAME) or "").strip()


def secret_matches(headers, secret: str) -> bool:
    """True when Bearer or X-Webhook-Secret matches. The secret is not echoed."""
    if not secret:
        return False
    candidates: list[str] = []
    auth = header_value(headers, "Authorization")
    if auth.lower().startswith("bearer "):
        candidates.append(auth.split(" ", 1)[1].strip())
    hook = header_value(headers, "X-Webhook-Secret").strip()
    if hook:
        candidates.append(hook)
    for presented in candidates:
        try:
            if hmac.compare_digest(presented.encode("utf-8"), secret.encode("utf-8")):
                return True
        except Exception:
            continue
    return False


def read_body(req: BaseHTTPRequestHandler) -> bytes:
    raw_length = header_value(req.headers, "Content-Length") or "0"
    try:
        length = int(raw_length)
    except ValueError:
        raise ValueError("size")
    if length < 0 or length > MAX_BODY_BYTES:
        raise ValueError("size")
    if length == 0:
        return b""
    return req.rfile.read(length)


def _clean_text(value: object, limit: int = 500) -> str:
    return str(value or "").strip()[:limit]


def _clean_project(row: dict) -> dict:
    cleaned = {field: row.get(field) for field in _PROJECT_FIELDS if field in row}
    if "id" in cleaned:
        cleaned["id"] = _clean_text(cleaned.get("id"), 80)
    if "customer" in cleaned:
        cleaned["customer"] = _clean_text(cleaned.get("customer"), 200)
    for field in ("program", "projectType", "todoStep", "lastSeenStep", "lastSeenSnapshot"):
        if field in cleaned:
            cleaned[field] = _clean_text(cleaned.get(field), 200)
    for field in ("hidden", "hiddenNextUnknown"):
        if field in cleaned:
            cleaned[field] = cleaned.get(field) is True
    return cleaned


def _clean_change(row: dict) -> dict:
    return {
        "id": _clean_text(row.get("id"), 80),
        "customer": _clean_text(row.get("customer"), 200),
        "change": _clean_text(row.get("change"), 500),
    }


def _clean_changes(changes: object) -> list[dict]:
    if not isinstance(changes, list):
        return []
    return [_clean_change(row) for row in changes if isinstance(row, dict)]


def _history_changes(changes: object):
    if isinstance(changes, bool):
        return []
    if isinstance(changes, list):
        return _clean_changes(changes)
    if isinstance(changes, (int, float)):
        return int(changes)
    return []


def _clean_history_entry(row: dict) -> dict | None:
    snapshot = _clean_text(row.get("snapshot"), 80)
    if not snapshot:
        return None
    entry: dict[str, Any] = {
        "snapshot": snapshot,
        "checkedAt": _clean_text(row.get("checkedAt"), 200),
    }
    for key in ("open", "closed", "cancelled", "total"):
        if key in row and isinstance(row.get(key), (int, float)) and not isinstance(row.get(key), bool):
            entry[key] = int(row[key])
    if "changes" in row:
        entry["changes"] = _history_changes(row.get("changes"))
    return entry


def validate_payload(payload: object) -> dict | None:
    """Return a cleaned snapshot, or None when the body is not usable."""
    if not isinstance(payload, dict):
        return None
    snapshot = _clean_text(payload.get("snapshot"), 80)
    checked_at = _clean_text(payload.get("checkedAt"), 200)
    projects = payload.get("projects")
    if not snapshot or _SNAPSHOT_ID.match(snapshot) is None:
        return None
    if not checked_at or not isinstance(projects, list):
        return None
    if any(not isinstance(row, dict) for row in projects):
        return None
    changes = payload.get("changes", [])
    history = payload.get("history", [])
    if not isinstance(changes, list) or not isinstance(history, list):
        return None
    if any(not isinstance(row, dict) for row in changes):
        return None
    if any(not isinstance(row, dict) for row in history):
        return None
    return {
        "snapshot": snapshot,
        "checkedAt": checked_at,
        "projects": [_clean_project(row) for row in projects],
        "changes": _clean_changes(changes),
        "history": [entry for row in history if (entry := _clean_history_entry(row))],
    }


def _computed_history_entry(cleaned: dict) -> dict:
    """Counts from the rows in the export only, not carried hidden rows."""
    listed = [row for row in cleaned["projects"] if not (isinstance(row, dict) and row.get("hidden"))]
    view = build_portal_view({**cleaned, "projects": listed})
    metrics = view["metrics"]
    return {
        "snapshot": cleaned["snapshot"],
        "checkedAt": cleaned["checkedAt"],
        "open": metrics["open"],
        "closed": metrics["closed"],
        "cancelled": metrics["cancelled"],
        "total": metrics["total"],
        "changes": cleaned["changes"],
    }


def merge_history(existing: object, incoming: object, current: dict) -> list[dict]:
    """Upsert history by snapshot id. The same id replaces; it does not append."""
    items: list[dict] = []
    index: dict[str, int] = {}

    def upsert(entry: dict) -> None:
        snapshot_id = str(entry.get("snapshot") or "").strip()
        if not snapshot_id:
            return
        stored = dict(entry)
        stored["snapshot"] = snapshot_id
        if snapshot_id in index:
            items[index[snapshot_id]] = stored
        else:
            index[snapshot_id] = len(items)
            items.append(stored)

    if isinstance(existing, list):
        for entry in existing:
            if isinstance(entry, dict):
                cleaned = _clean_history_entry(entry)
                if cleaned:
                    upsert(cleaned)
    incoming_ids: set[str] = set()
    if isinstance(incoming, list):
        for entry in incoming:
            if isinstance(entry, dict):
                cleaned = _clean_history_entry(entry)
                if cleaned:
                    incoming_ids.add(cleaned["snapshot"])
                    upsert(cleaned)
    if current["snapshot"] not in incoming_ids:
        upsert(current)
    return items


def _existing_latest(db) -> dict:
    try:
        snap = db.collection(LATEST_COLLECTION).document(LATEST_DOC_ID).get()
    except Exception:
        return {}
    if not getattr(snap, "exists", False):
        return {}
    data = snap.to_dict() or {}
    return data if isinstance(data, dict) else {}


def upsert_snapshot(db, cleaned: dict, *, now: datetime | None = None) -> dict:
    moment = now or datetime.now(timezone.utc)
    updated_at = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    existing = _existing_latest(db)
    current = _computed_history_entry(cleaned)
    projects, carried = carry_hidden_steps(
        existing.get("projects") if existing else [],
        cleaned["projects"],
        previous_snapshot=str((existing or {}).get("snapshot") or ""),
    )
    # The sync (after_ingest) reads cleaned["projects"], so hidden rows move opps too.
    cleaned["projects"] = projects
    history = merge_history(
        existing.get("history") if existing else [],
        cleaned["history"],
        current,
    )
    latest = {
        "snapshot": cleaned["snapshot"],
        "checkedAt": cleaned["checkedAt"],
        "projects": strip_portal_fields(cleaned["projects"]),
        "changes": strip_portal_fields(cleaned["changes"]),
        "history": strip_portal_fields(history),
        "updatedAt": updated_at,
    }
    snapshot_doc = {
        "snapshot": cleaned["snapshot"],
        "checkedAt": cleaned["checkedAt"],
        "projects": latest["projects"],
        "changes": latest["changes"],
        "open": current["open"],
        "closed": current["closed"],
        "cancelled": current["cancelled"],
        "total": current["total"],
        "updatedAt": updated_at,
    }
    db.collection(LATEST_COLLECTION).document(LATEST_DOC_ID).set(latest)
    db.collection(SNAPSHOT_COLLECTION).document(cleaned["snapshot"]).set(snapshot_doc)
    sync_stage_events(db, cleaned["projects"], cleaned["snapshot"], cleaned["checkedAt"])
    try:
        entries = update_registry(load_registry(db), cleaned["projects"], cleaned["snapshot"])
        save_registry(db, strip_portal_fields(entries), cleaned["snapshot"], updated_at)
    except Exception as exc:
        # The registry is extra. A failure here must not fail the ingest.
        print(f"empower_portal_ingest rejected_registry skipped {type(exc).__name__}", file=sys.stderr)
    return {
        "ok": True,
        "snapshot": cleaned["snapshot"],
        "historyCount": len(history),
        "hiddenSteps": len(carried),
        "updatedAt": updated_at,
    }


def load_latest(db) -> dict | None:
    snap = db.collection(LATEST_COLLECTION).document(LATEST_DOC_ID).get()
    if not getattr(snap, "exists", False):
        return None
    data = snap.to_dict() or {}
    return data if isinstance(data, dict) else None


def get_db():
    creds_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON")
    project_id = os.environ.get("GCP_PROJECT_ID")
    database_id = os.environ.get("FIRESTORE_DATABASE_ID")
    if not (creds_json and project_id and database_id):
        missing = [
            key
            for key in ("FIREBASE_SERVICE_ACCOUNT_JSON", "GCP_PROJECT_ID", "FIRESTORE_DATABASE_ID")
            if not os.environ.get(key)
        ]
        raise RuntimeError("missing warehouse env: " + ", ".join(missing))
    from google.cloud import firestore
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_info(json.loads(creds_json))
    return firestore.Client(project=project_id, database=database_id, credentials=creds)


def _forbidden(payload: dict) -> bool:
    return contains_forbidden_keys(payload.get("projects")) or contains_forbidden_keys(
        payload.get("changes")
    ) or contains_forbidden_keys(
        [item.get("changes") for item in payload.get("history") or [] if isinstance(item, dict)]
    )


class handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def do_GET(self) -> None:
        write_json(
            self,
            200,
            {"ok": True, "route": "/api/empower_portal_ingest", "method": "POST"},
        )

    def do_POST(self) -> None:
        secret = ingest_secret()
        if not secret:
            write_json(
                self,
                500,
                {"ok": False, "error": "missing_env", "missing": [ENV_NAME]},
            )
            return
        if not secret_matches(self.headers, secret):
            write_json(self, 401, {"ok": False, "error": "unauthorized"})
            return
        try:
            raw = read_body(self)
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            write_json(self, 400, {"ok": False, "error": "invalid_body"})
            return
        if not isinstance(payload, dict):
            write_json(self, 400, {"ok": False, "error": "invalid_body"})
            return
        # Isolated Track A. No CRM, audit or contact side effects on this branch.
        if os.getenv("NYHEP_PHASE1_REPORTING", "").strip().lower() in ("1", "true"):
            import nyhep_phase1 as contract
            try:
                identity = contract.check(payload, self.headers)
                result = contract.submit(get_db(),payload,identity,sys.modules[__name__])
            except contract.Guard as err:
                return write_json(self, err.status, {"ok": False, "error": err.code})
            except Exception:
                return write_json(self, 503, {"ok": False, "error": "commit_unavailable"})
            return write_json(self, 200, result)
        if "payloadSha256" in payload or "completeExport" in payload:
            return write_json(self,409,{"ok":False,"error":"phase1_disabled"})
        if _forbidden(payload):
            write_json(self, 400, {"ok": False, "error": "forbidden_fields"})
            return
        cleaned = validate_payload(payload)
        if cleaned is None:
            write_json(self, 400, {"ok": False, "error": "invalid_body"})
            return
        matches = payload.get("matches") if isinstance(payload.get("matches"), list) else []
        try:
            db = get_db()
            result = upsert_snapshot(db, cleaned)
        except Exception as exc:
            # Type and first line only, so runtime logs show the cause. No payload or env.
            print(
                f"empower_portal_ingest warehouse_unavailable {type(exc).__name__}: "
                f"{str(exc).splitlines()[0][:300] if str(exc) else ''}",
                file=sys.stderr,
            )
            write_json(self, 500, {"ok": False, "error": "warehouse_unavailable"})
            return
        try:
            from empower_ghl_sync import after_ingest

            result.update(after_ingest(db, cleaned, matches))
        except Exception as exc:
            print(f"empower_portal_ingest after_ingest skipped {type(exc).__name__}", file=sys.stderr)
            result["tracking"] = "skipped"
        write_json(self, 200, result)


Handler = handler
