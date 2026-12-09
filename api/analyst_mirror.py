# -*- coding: utf-8 -*-
"""Vercel route: /api/analyst_mirror

Filesystem function, also reached through the /api/:path* rewrite.
Authorization: Bearer $CRON_SECRET. ANALYST_MIRROR_ENABLED must be the
string true, otherwise the handler returns 200 and does not read Firestore.

Query:
  dry_run=1     counts and output keys, no writes
  collections=  comma-separated collection ids
  full=1        resumable backfill, stops near 80s
  reconcile=1   force an id reconcile for the selected collections
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse

_ENGINE_NAME = "hs_analyst_mirror_engine"


def load_engine():
    cached = sys.modules.get(_ENGINE_NAME)
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parent / "metrics" / "analyst_mirror.py"
    spec = importlib.util.spec_from_file_location(_ENGINE_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError("analyst mirror engine is not available")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_ENGINE_NAME] = module
    spec.loader.exec_module(module)
    return module


def request_query(path: str, environ_qs: str | None = None) -> str:
    parsed = urlparse(path or "").query
    extra = (environ_qs or "").strip()
    if extra and extra != parsed:
        return f"{parsed}&{extra}" if parsed else extra
    return parsed


def handle_request(headers, query: str) -> tuple[int, dict]:
    engine = load_engine()
    if not engine.authorized(headers):
        return 401, {"error": "unauthorized"}
    if not engine.mirror_enabled():
        return 200, {"skipped": "disabled"}
    # Vercel delivers the OIDC token per request in this header for Python
    # functions; the engine's subject-token supplier reads VERCEL_OIDC_TOKEN.
    oidc = headers.get("x-vercel-oidc-token") if hasattr(headers, "get") else None
    if oidc:
        os.environ["VERCEL_OIDC_TOKEN"] = str(oidc).strip()
    options = engine.parse_query(query)
    try:
        body = engine.execute(options)
    except Exception as exc:
        print(f"mirror_failed err={type(exc).__name__}", flush=True)
        return 500, {"error": "mirror_failed"}
    return 200, body


class handler(BaseHTTPRequestHandler):
    def _query(self) -> str:
        return request_query(self.path, os.environ.get("QUERY_STRING"))

    def _respond(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        status, payload = handle_request(self.headers, self._query())
        self._respond(status, payload)

    def do_POST(self) -> None:
        self.do_GET()


Handler = handler
