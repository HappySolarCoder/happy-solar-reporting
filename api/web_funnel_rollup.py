# -*- coding: utf-8 -*-

"""Vercel Python function: /api/web_funnel_rollup

Write/merge one web_funnel_daily_v1 doc for a given America/New_York date
(default yesterday). Scoreboard: sessions → start → completed form.
Completed-form counts only. Does not read CRM contact or opportunity
collections. Not on warm_cache. Not hourly.

8:00 America/New_York routine: hit this write for yesterday first,
then GET /api/website_funnel_yesterday. Yesterday also auto-rollups
in-process when the daily doc is missing or ga4 is not ok.

Params:
- date=YYYY-MM-DD (optional; default yesterday America/New_York)
  Example: /api/web_funnel_rollup?date=2026-08-19
"""

from __future__ import annotations

import hmac
import importlib.util
import json
import os
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def _load_metric():
    path = Path(__file__).resolve().parent / "metrics" / "website_funnel.py"
    spec = importlib.util.spec_from_file_location("hs_website_funnel_rollup_metric", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load website_funnel metric from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    patch_path = Path(__file__).resolve().parent / "metrics" / "funnel_test_address.py"
    pspec = importlib.util.spec_from_file_location("hs_funnel_test_address", patch_path)
    if pspec is None or pspec.loader is None:
        return module
    patch = importlib.util.module_from_spec(pspec)
    pspec.loader.exec_module(patch)
    return patch.install(module)


metric = _load_metric()


def authorized(headers) -> bool:
    """Vercel cron sends Authorization: Bearer $CRON_SECRET."""
    secret = os.environ.get("CRON_SECRET") or ""
    getter = getattr(headers, "get", None)
    if not secret or getter is None:
        return False
    auth = str(getter("Authorization") or getter("authorization") or "")
    if not auth.lower().startswith("bearer "):
        return False
    presented = auth.split(" ", 1)[1].strip()
    return bool(presented) and hmac.compare_digest(presented.encode("utf-8"), secret.encode("utf-8"))


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if not authorized(self.headers):
            body = json.dumps({"error": "unauthorized"}).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            qs = parse_qs(urlparse(self.path).query)
            date = (qs.get("date", [""])[0] or "").strip() or None
            db = metric.get_db()
            payload = metric.rollup_day(db, date)
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            body = json.dumps({"error": str(e)}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
