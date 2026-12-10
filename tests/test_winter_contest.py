# -*- coding: utf-8 -*-

"""Winter Contest nav, auth gate, and pace rules. No live Firestore."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


page = load_module("winter_contest_page", API / "winter_contest.py")
nav = load_module("dashboard_nav_winter", API / "dashboard_nav.py")
from copilot.auth import sign_bloom_token


BLOOM_SECRET = "bloom-test-secret"
SETTINGS_PASSWORD = "settings-test-password"
FRAME_ANCESTORS = (
    "frame-ancestors 'self' https://bloom.happyslr.com "
    "https://*.happyslr.com https://happy-solar-bloom-portal.vercel.app"
)
ENTRY = ("winter_contest", "Winter Contest", "/api/winter_contest")
OTHER_KEYS = (
    "sale_cancellation_report",
    "bot_kpi_scorecard",
    "settings",
    "winter_contest",
    "christmas_contest",
)
UNCHANGED_GROUPS = {
    "COMPANY": (
        "company_overview",
        "goals_dashboard",
        "daily_update",
        "morning_brief",
    ),
    "SALES": (
        "sales_dashboard",
        "sc_overview",
        "diamond_sweeper",
        "diamond_opp_list",
        "sales_list",
        "rep_daily_recap",
        "missing_dispos",
    ),
    "LEAD GENERATION": (
        "fma_dashboard",
        "appointment_outcomes",
        "fma_commissions",
    ),
    "PROJECT MANAGEMENT": (
        "momentum_pipeline",
        "hold_cancelled",
        "empower_portal",
    ),
    "INBOUND": (
        "ads_dashboard",
        "paid_social_funnel",
        "website_funnel",
        "website_traffic",
    ),
    "CONTESTS": ("mystery_trip",),
}


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def visible_text(html: str) -> str:
    parser = _VisibleText()
    parser.feed(html)
    return " ".join(parser.parts)


def invoke(method: str, path: str, headers=None):
    cls = page.handler
    inst = cls.__new__(cls)
    inst.path = path
    inst.headers = headers or {}
    inst.rfile = BytesIO()
    inst.wfile = BytesIO()
    captured = {}

    def send_header(key, value, captured=captured):
        captured.setdefault("headers", {})[key] = value

    inst.send_response = lambda status, captured=captured: captured.__setitem__("status", status)
    inst.send_header = send_header
    inst.end_headers = lambda: None
    getattr(inst, f"do_{method}")()
    return captured["status"], captured.get("headers", {}), inst.wfile.getvalue()


def _now_claims(role: str) -> dict:
    now = int(datetime.now(timezone.utc).timestamp())
    return {
        "aud": "goose-copilot",
        "exp": now + 300,
        "iat": now - 10,
        "iss": "happy-solar-bloom",
        "role": role,
        "status": "active",
        "sub": "user_test",
        "v": 1,
    }


def bloom_headers(role: str) -> dict:
    token = sign_bloom_token(_now_claims(role), BLOOM_SECRET)
    return {"Authorization": f"Bearer {token}"}


def basic_headers() -> dict:
    token = base64.b64encode(f"qa:{SETTINGS_PASSWORD}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


class NavTests(unittest.TestCase):
    def test_winter_contest_is_in_other_only(self):
        labels = [label for label, _items in nav.NAV_GROUPS]
        self.assertEqual(
            labels,
            ["COMPANY", "SALES", "LEAD GENERATION", "PROJECT MANAGEMENT", "INBOUND", "CONTESTS", "OTHER"],
        )
        for label, keys in UNCHANGED_GROUPS.items():
            items = next(rows for name, rows in nav.NAV_GROUPS if name == label)
            self.assertEqual(tuple(key for key, _title, _href in items), keys, label)
        other = next(items for label, items in nav.NAV_GROUPS if label == "OTHER")
        self.assertEqual(tuple(key for key, _title, _href in other), OTHER_KEYS)
        self.assertIn(ENTRY, other)
        titles = {title for _key, title, _href in other}
        self.assertTrue({"Sale Cancellations", "Bot KPI Scorecard", "Admin Settings", "Winter Contest"} <= titles)
        self.assertNotIn("EmPower+ Portal", titles)
        embed_labels = [label for label, _slug, _keys in nav.EMBED_MENUS]
        self.assertEqual(embed_labels, ["Company", "Sales", "Lead Gen", "Proj. Man.", "Contests", "Other"])
        other_embed = next(keys for label, _slug, keys in nav.EMBED_MENUS if label == "Other")
        self.assertEqual(other_embed, OTHER_KEYS)
        contests_embed = next(keys for label, _slug, keys in nav.EMBED_MENUS if label == "Contests")
        self.assertEqual(contests_embed, ("mystery_trip",))
        plan = nav.embed_menu_plan()
        contest_rows = next(rows for label, _slug, rows in plan if label == "Contests")
        self.assertEqual([key for key, _title, _href in contest_rows], ["mystery_trip"])
        other_rows = next(rows for label, _slug, rows in plan if label == "Other")
        self.assertIn(ENTRY, other_rows)
        html = nav.render_dashboard_nav("winter_contest")
        self.assertIn('class="navlink active" href="/api/winter_contest"', html)
        self.assertIn('class="oc-embed-link active" href="/api/winter_contest" aria-current="page"', html)
        self.assertEqual(html.count('aria-haspopup="menu"'), 6)
        self.assertIn("Sale Cancellations", html)
        self.assertIn("Bot KPI Scorecard", html)
        self.assertIn("Admin Settings", html)
        self.assertIn("EmPower+ Portal", html)
        self.assertIn("Mystery Trip", html)


class PageTests(unittest.TestCase):
    def _env(self):
        return patch.dict(
            os.environ,
            {
                "COPILOT_BLOOM_TOKEN_SECRET": BLOOM_SECRET,
                "SETTINGS_PASSWORD": SETTINGS_PASSWORD,
            },
        )

    def test_rules_pass_in_node(self):
        completed = subprocess.run(
            ["node", str(ROOT / "tests" / "winter_contest_rules.mjs")],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("winter contest rules ok", completed.stdout)

    def test_routes_resolve_for_embed(self):
        try:
            import google.cloud.firestore  # noqa: F401
        except Exception:
            import types

            google = types.ModuleType("google")
            oauth2 = types.ModuleType("google.oauth2")
            service_account = types.ModuleType("google.oauth2.service_account")
            cloud = types.ModuleType("google.cloud")
            firestore = types.ModuleType("google.cloud.firestore")
            oauth2.service_account = service_account
            cloud.firestore = firestore
            google.oauth2 = oauth2
            google.cloud = cloud
            sys.modules.setdefault("google", google)
            sys.modules.setdefault("google.oauth2", oauth2)
            sys.modules.setdefault("google.oauth2.service_account", service_account)
            sys.modules.setdefault("google.cloud", cloud)
            sys.modules.setdefault("google.cloud.firestore", firestore)
        index = load_module("hs_index_winter", API / "index.py")
        self.assertEqual(index.dispatch_route("/api/winter_contest"), "winter_contest")
        self.assertEqual(index.dispatch_route("/api/winter_contest?embed=1"), "winter_contest")
        found = index.dispatch_file("winter_contest")
        self.assertIsNotNone(found)
        self.assertEqual(found.resolve(), (API / "winter_contest.py").resolve())
        for path in ("/api/winter_contest", "/api/winter_contest?embed=1"):
            status, headers, raw = invoke("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn("text/html", headers["Content-Type"])
            self.assertIn("Winter Contest", raw.decode())

    def test_html_shell_has_rules_and_no_people(self):
        with patch.object(page, "contest_config", side_effect=AssertionError("html reads config")):
            status, headers, raw = invoke("GET", "/api/winter_contest?embed=1")
        html = raw.decode()
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Content-Security-Policy"], FRAME_ANCESTORS)
        text = visible_text(html)
        self.assertIn("Winter Contest", text)
        self.assertIn("Nov 23 – Feb 23", text)
        self.assertIn("Top demos and top sales qualify for a Caribbean trip in March.", text)
        self.assertIn("demos a month, on average", text)
        self.assertIn("≈ 39 demos total · FMAs only", text)
        self.assertIn("sales a month, on average", text)
        self.assertIn("≈ 33 sales total", text)
        self.assertIn("average per 31 days so far", text)
        self.assertIn("Happy Solar", text)
        self.assertIn("Leaders Conference · Caribbean", text)
        self.assertNotIn("Scottsdale", text)
        self.assertNotRegex(text, r"(?i)\b(sit|sits|sat)\b")
        self.assertNotIn("@", text)
        self.assertNotRegex(text, r"(?i)\b(phone|street)\b")
        self.assertIn("Extra credit", text)
        self.assertIn("0.5 per efficiency sale · 1 recruit = 5 demos", re.sub(r"\s+", " ", text))
        self.assertIn("Counted here only. Not added to the totals below.", text)
        self.assertIn("FMAs only", text)
        self.assertNotRegex(text, r"(?i)bonus")
        self.assertNotIn("No bonuses", text)
        self.assertIn("pointer-events: none", html)
        self.assertIn("prefers-reduced-motion: reduce", html)
        self.assertIn('id="wcPlaneLayer"', html)
        self.assertEqual(html.count('class="wc-plane"'), 1)
        self.assertIn("overflow: hidden; pointer-events: none", html)
        self.assertNotIn("#7a560c", html.lower())
        self.assertIn("#e2b14a", html)
        self.assertIn("opacity: 1", html)
        self.assertNotIn("opacity: 0.55", html)
        self.assertIn("font-size: 84px", html)
        self.assertIn("width: min(100%, 400px)", html)
        self.assertIn("min-height: 367px", html)
        self.assertIn("width: 180px; height: 180px", html)
        self.assertNotIn("width: 150px", html)
        self.assertNotIn("min-height: 250px", html)
        self.assertNotIn("min(100%, 280px)", html)
        self.assertIn("@container wc (min-width: 481px) and (max-width: 1253px)", html)
        self.assertIn("@media (max-width: 480px)", html)
        self.assertIn(".wc-sun { display: none; }", html)
        self.assertIn('countUnit(total, "demo", "demos")', html)
        self.assertIn('countUnit(total, "sale", "sales")', html)
        self.assertNotIn("sample_rows", html)
        self.assertNotIn("owner_profiles", html)
        self.assertNotIn("setter_profiles", html)
        self.assertIn(page.DEMO_QUERY, html)
        self.assertIn(page.SALES_QUERY, html)
        self.assertIn("sit_by_setter_last_name", html)
        self.assertIn("sales_by_owner", html)
        self.assertIn("/api/metrics/fma_weekly_review?oc_raw=1&format=json&start=", html)
        self.assertIn("display_name", html)
        self.assertIn("ghl_setter_last_name", html)
        self.assertIn('type: "happy-solar-goose", action: "request-token"', html)
        self.assertIn("The FMA roster did not load. Demos are FMAs only", html)
        self.assertIn('data-oc-native-filters="1"', html)
        self.assertIn("embed=1", html)
        self.assertEqual(html.count('aria-haspopup="menu"'), 6)
        for marker in ("__NAV_CSS__", "__NAV_HTML__", "__LOGIC_JS__", "__DEMO_QUERY__", "__BLOOM_FRAME__"):
            self.assertNotIn(marker, html)
        self.assertIn("var WinterContest", html)
        source = (API / "winter_contest.py").read_text(encoding="utf-8")
        self.assertNotIn("identity_for_chat", source)
        self.assertNotIn("google.cloud", source)
        self.assertNotRegex(source, r"(?m)^\s*(import|from)\s+\S*firestore")
        self.assertNotIn(".stream(", source)
        self.assertNotIn("winter_contest", (API / "warm_cache.py").read_text(encoding="utf-8"))

    def test_json_role_gate_does_not_build_a_board(self):
        def allowed(headers):
            with self._env():
                with patch.object(page, "contest_config", wraps=page.contest_config) as config:
                    status, response_headers, raw = invoke("GET", "/api/winter_contest?format=json", headers)
                    return status, response_headers, raw, config

        status, headers, raw, config = allowed({})
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw.decode()), {"ok": False, "error": "unauthorized"})
        self.assertEqual(headers["Cache-Control"], "private, max-age=300")
        self.assertEqual(headers["Vary"], "Authorization")
        self.assertEqual(headers["Content-Security-Policy"], FRAME_ANCESTORS)
        self.assertEqual(config.call_count, 0)
        self.assertNotIn("@", raw.decode())

        status, _, raw, config = allowed({"Authorization": "Bearer not-a-token"})
        self.assertEqual(status, 401)
        self.assertEqual(config.call_count, 0)

        for role in ("closer", "fma", "inbound"):
            status, _, raw, config = allowed(bloom_headers(role))
            self.assertEqual(status, 401, role)
            self.assertEqual(json.loads(raw.decode())["error"], "unauthorized")
            self.assertEqual(config.call_count, 0)

        for role in ("manager", "coach"):
            status, headers, raw, config = allowed(bloom_headers(role))
            self.assertEqual(status, 200, role)
            body = json.loads(raw.decode())
            self.assertEqual(body["ok"], True)
            self.assertEqual(body["window"], {"start": "2026-11-23", "end": "2027-02-23", "inclusive": True})
            self.assertEqual(body["timezone"], "America/New_York")
            self.assertEqual(body["qualify"]["setters"]["demos"], 39)
            self.assertEqual(body["qualify"]["closers"]["sales"], 33)
            self.assertEqual(body["bonuses_applied"], False)
            self.assertNotIn("@", raw.decode())
            self.assertNotIn("phone", raw.decode().lower())
            self.assertNotIn("street", raw.decode().lower())
            self.assertEqual(config.call_count, 1)
            self.assertEqual(headers["Content-Security-Policy"], FRAME_ANCESTORS)

        status, _, raw, _config = allowed(basic_headers())
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw.decode())["ok"])

    def test_page_script_does_not_write(self):
        html = page.render_page()
        script = html.split("var WC", 1)[1]
        self.assertNotRegex(script, r"method:\s*['\"](POST|PUT|PATCH|DELETE)")
        self.assertNotIn("sample_rows", script)
        self.assertNotRegex(visible_text(html), r"(?i)\b(sit|sits|sat)\b")


if __name__ == "__main__":
    unittest.main()
