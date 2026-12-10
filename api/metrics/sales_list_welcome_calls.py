# -*- coding: utf-8 -*-

"""Vercel Python function: /api/metrics/sales_list_welcome_calls

Append welcome-call logs for the Sales List board. Same access as
/api/metrics/sales_list_notes: no extra gate in this handler. Persists to
Firestore named DB happy-solar, collection sales_list_notes_v1, keyed by
contactId, field welcomeCalls. Does not write back to GHL.

POST body: contactId, outcome, risk, loggedBy, and optional notes.
Omitted customer phone, email, and address are ignored and never returned.
Each save appends one entry (who, timestamp, outcome, notes, risk) and
keeps older attempts.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

METRICS_DIR = Path(__file__).resolve().parent
if str(METRICS_DIR) not in sys.path:
    sys.path.insert(0, str(METRICS_DIR))

from sales import get_db
from sales_list import (
    NOTES_COLLECTION,
    append_welcome_call,
    compact_text,
    load_overlays_by_contact_ids,
    stored_welcome_calls,
)


def _read_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0") or 0)
    raw = handler.rfile.read(length) if length > 0 else b"{}"
    payload = json.loads(raw.decode("utf-8") or "{}")
    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object")
    return payload


def _write_json(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def welcome_call_payload(contact_id: str, calls: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "ok": True,
        "collection": NOTES_COLLECTION,
        "ghl_writeback": False,
        "contactId": contact_id,
        "welcomeCalls": calls,
        "latest": calls[-1] if calls else None,
    }


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            contact_id = compact_text(qs.get("contactId", [""])[0])
            if not contact_id:
                raise ValueError("contactId is required")
            overlays = load_overlays_by_contact_ids(get_db(), [contact_id])
            overlay = overlays.get(contact_id) or {}
            calls = stored_welcome_calls(overlay.get("welcomeCalls"))
            _write_json(self, 200, welcome_call_payload(contact_id, calls))
        except Exception as e:
            _write_json(self, 400, {"ok": False, "error": str(e)})

    def do_POST(self):
        try:
            payload = _read_json(self)
            saved = append_welcome_call(
                get_db(),
                contact_id=payload.get("contactId"),
                outcome=payload.get("outcome"),
                risk=payload.get("risk"),
                logged_by=payload.get("loggedBy"),
                notes=payload.get("notes", ""),
            )
            _write_json(
                self,
                200,
                {
                    "ok": True,
                    "collection": NOTES_COLLECTION,
                    "ghl_writeback": False,
                    "contactId": saved["contactId"],
                    "welcomeCalls": saved["welcomeCalls"],
                    "latest": saved["latest"],
                },
            )
        except Exception as e:
            _write_json(self, 400, {"ok": False, "error": str(e)})
