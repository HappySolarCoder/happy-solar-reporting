"""Private, read-only EmPower+ snapshot feed for the Happy Home PM service."""
from __future__ import annotations

import hmac
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

_API = str(Path(__file__).resolve().parent)
if _API not in sys.path:
    sys.path.insert(0, _API)

# Keep the projection explicit. No Firestore paths or queries from the caller.
FIELDS = ("id", "customer", "city", "county", "enrolled", "status", "step",
          "stepStatus", "onTodo", "due", "initialProcess", "tier", "installer",
          "program", "projectType", "todoStep", "hidden", "lastSeenStep",
          "lastSeenSnapshot", "hiddenNextUnknown")


def allowed(value):
    token = os.environ.get("NYHEP_PM_READ_TOKEN", "")
    return len(token) >= 48 and hmac.compare_digest(
        ("Bearer " + token).encode(), (value or "").encode())


def snapshot(db, key):
    if key == "latest":
        ref = db.collection("nyhep_empower_portal").document("latest")
    else:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", key):
            raise ValueError("invalid snapshot")
        ref = db.collection("nyhep_empower_portal_snapshots").document(key)
    doc = ref.get()
    if not doc.exists:
        return None
    record = doc.to_dict() or {}
    result = {k: record.get(k) for k in ("snapshot", "checkedAt", "updatedAt")}
    result["projects"] = [{k: row[k] for k in FIELDS if k in row and
        isinstance(row[k], (str, int, float, bool, type(None)))} for row in
        record.get("projects", []) if isinstance(row, dict)]
    if key == "latest":
        result["history"] = [{k: h.get(k) for k in ("snapshot", "checkedAt", "total")}
                             for h in record.get("history", []) if isinstance(h, dict)]
    return result


class handler(BaseHTTPRequestHandler):
    def reply(self, status, data):
        raw = json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Vary", "Authorization")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if not allowed(self.headers.get("Authorization")):
            return self.reply(401, {"error": "unauthorized"})
        key = parse_qs(urlparse(self.path).query).get("snapshot", ["latest"])[0]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", key):
            return self.reply(400, {"error": "invalid_snapshot"})
        try:
            from empower_portal_ingest import get_db
            data = snapshot(get_db(), key)
        except Exception:
            return self.reply(503, {"error": "source_unavailable"})
        if data is None:
            return self.reply(404, {"error": "no_snapshot"})
        return self.reply(200, data)

    def do_POST(self):
        return self.reply(405, {"error": "read_only"})

Handler = handler
