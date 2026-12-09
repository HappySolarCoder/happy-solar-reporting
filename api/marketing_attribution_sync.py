# -*- coding: utf-8 -*-
"""Vercel Python function: /api/marketing_attribution_sync

Writes marketing_lead_attribution_v1 (happy-solar only; analyst mirror copies it).
Authorization: Bearer $CRON_SECRET. Cron: 45 11 * * * UTC.

Params:
- since=YYYY-MM-DD  backfill from that America/New_York day (first named fill 2026-08-28).
  Default: last 3 NY days.
- dry_run=1         build and count only, write nothing.
"""

from __future__ import annotations

import hmac
import importlib.util
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def _load():
    name = "hs_marketing_attribution"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / "metrics" / "marketing_attribution.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def authorized(headers) -> bool:
    secret = os.environ.get("CRON_SECRET") or ""
    getter = getattr(headers, "get", None)
    if not secret or getter is None:
        return False
    auth = str(getter("Authorization") or getter("authorization") or "")
    if not auth.lower().startswith("bearer "):
        return False
    presented = auth.split(" ", 1)[1].strip()
    return bool(presented) and hmac.compare_digest(presented.encode("utf-8"), secret.encode("utf-8"))


def _send(h, code: int, payload: dict) -> None:
    body = json.dumps(payload, default=str).encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "application/json")
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    h.wfile.write(body)


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if not authorized(self.headers):
            _send(self, 401, {"error": "unauthorized"})
            return
        try:
            qs = parse_qs(urlparse(self.path).query)
            since = (qs.get("since", [""])[0] or "").strip() or None
            if since:
                from datetime import date

                date.fromisoformat(since[:10])
            dry_run = (qs.get("dry_run", [""])[0] or "").strip().lower() in {"1", "true", "yes"}
            module = _load()
            funnel = module._load("hs_website_funnel_for_attribution_route", "website_funnel.py")
            db = funnel.get_db()
            payload = module.run_sync(db, since=since, dry_run=dry_run)
            _send(self, 200 if payload.get("ok") else 502, payload)
        except ValueError:
            _send(self, 400, {"error": "invalid_since"})
        except Exception as exc:
            _send(self, 500, {"error": type(exc).__name__})
