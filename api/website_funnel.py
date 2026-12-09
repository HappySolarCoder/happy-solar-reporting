# -*- coding: utf-8 -*-

"""Vercel Python function: /api/website_funnel

Website Funnel dashboard (HTML) and month JSON (?format=json).
Scoreboard: sessions → start → completed form.
A lead is a completed form submit. Reads ≤31 web_funnel_daily_v1 docs.
Does not read CRM contact or opportunity collections.

Optional ?format=json&date=yesterday (or YYYY-MM-DD) returns the
calculator / wny day snapshot (one daily doc). Prefer
/api/website_funnel_yesterday for the 8am ET no-param read.

Optional ?rollup=1 writes yesterday (or ?date=YYYY-MM-DD) then returns
the dashboard/JSON. Prefer /api/web_funnel_rollup for the write path.
Do not auto-rollup on dashboard open.
"""

from __future__ import annotations

import importlib.util
import os
import hmac
import json
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

API_DIR = Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from dashboard_nav import dashboard_nav_css, render_dashboard_nav


def _load_metric():
    path = API_DIR / "metrics" / "website_funnel.py"
    spec = importlib.util.spec_from_file_location("hs_website_funnel_metric", path)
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


def render_html(year: int, month: int) -> str:
    return metric.render_html(
        year,
        month,
        nav_css=dashboard_nav_css(),
        nav_html=render_dashboard_nav("website_funnel"),
    )



def _cron_authorized(headers) -> bool:
    """Same check as /api/web_funnel_rollup: Bearer $CRON_SECRET."""
    secret = os.environ.get("CRON_SECRET") or ""
    getter = getattr(headers, "get", None)
    if not secret or getter is None:
        return False
    raw = str(getter("Authorization") or getter("authorization") or "")
    if not raw.lower().startswith("bearer "):
        return False
    presented = raw.split(" ", 1)[1].strip()
    return bool(presented) and hmac.compare_digest(presented.encode("utf-8"), secret.encode("utf-8"))


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            want_json = (qs.get("format", [""])[0] or "").lower() == "json"
            do_rollup = (qs.get("rollup", [""])[0] or "").strip() in {"1", "true", "yes"}
            now = datetime.now(ZoneInfo("America/New_York"))
            year = int(qs.get("year", [str(now.year)])[0])
            month = int(qs.get("month", [str(now.month)])[0])
            date = (qs.get("date", [""])[0] or "").strip() or None

            if do_rollup and not _cron_authorized(self.headers):
                body = json.dumps({"error": "unauthorized"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if do_rollup:
                db = metric.get_db()
                rollup = metric.rollup_day(db, date)
                if want_json:
                    body = json.dumps(rollup).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return

            if want_json:
                db = metric.get_db()
                if date:
                    payload = metric.compute_day_snapshot(db, date)
                else:
                    payload = metric.compute_month(db, year=year, month=month, backfill=True)
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            body = render_html(year, month).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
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
