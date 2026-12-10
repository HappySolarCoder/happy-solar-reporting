# -*- coding: utf-8 -*-

"""Christmas Competition nav, auth gate, shell, and rules. No live Firestore."""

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


page = load_module("christmas_contest_page", API / "christmas_contest.py")
nav = load_module("dashboard_nav_christmas", API / "dashboard_nav.py")
from copilot.auth import sign_bloom_token


BLOOM_SECRET = "bloom-test-secret"
SETTINGS_PASSWORD = "settings-test-password"
FRAME_ANCESTORS = (
    "frame-ancestors 'self' https://bloom.happyslr.com "
    "https://*.happyslr.com https://happy-solar-bloom-portal.vercel.app"
)
ENTRY = ("christmas_contest", "Christmas Competition", "/api/christmas_contest")
OTHER_KEYS = (
    "sale_cancellation_report",
    "bot_kpi_scorecard",
    "settings",
    "empower_portal",
    "winter_contest",
    "christmas_contest",
)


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
    def test_christmas_contest_sits_next_to_winter_contest_in_other(self):
        other = next(items for label, items in nav.NAV_GROUPS if label == "OTHER")
        self.assertEqual(tuple(key for key, _title, _href in other), OTHER_KEYS)
        self.assertIn(ENTRY, other)
        keys = [key for key, _title, _href in other]
        self.assertEqual(keys.index("christmas_contest"), keys.index("winter_contest") + 1)
        other_embed = next(keys for label, _slug, keys in nav.EMBED_MENUS if label == "Other")
        self.assertEqual(other_embed, OTHER_KEYS)
        contests_embed = next(keys for label, _slug, keys in nav.EMBED_MENUS if label == "Contests")
        self.assertEqual(contests_embed, ("mystery_trip",))
        nav.embed_menu_plan()
        html = nav.render_dashboard_nav("christmas_contest")
        self.assertIn('class="navlink active" href="/api/christmas_contest"', html)
        self.assertIn('class="oc-embed-link active" href="/api/christmas_contest" aria-current="page"', html)
        self.assertIn("Winter Contest", html)
        self.assertEqual(html.count('aria-haspopup="menu"'), 6)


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
            ["node", str(ROOT / "tests" / "christmas_contest_rules.mjs")],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("christmas contest rules ok", completed.stdout)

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
        index = load_module("hs_index_christmas", API / "index.py")
        self.assertEqual(index.dispatch_route("/api/christmas_contest"), "christmas_contest")
        self.assertEqual(index.dispatch_route("/api/christmas_contest?embed=1"), "christmas_contest")
        found = index.dispatch_file("christmas_contest")
        self.assertIsNotNone(found)
        self.assertEqual(found.resolve(), (API / "christmas_contest.py").resolve())
        for path in ("/api/christmas_contest", "/api/christmas_contest?embed=1"):
            status, headers, raw = invoke("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn("text/html", headers["Content-Type"])
            self.assertIn("Christmas Competition", raw.decode())

    def test_html_shell_has_deck_rules_and_no_people(self):
        with patch.object(page, "contest_config", side_effect=AssertionError("html reads config")):
            status, headers, raw = invoke("GET", "/api/christmas_contest?embed=1")
        html = raw.decode()
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Content-Security-Policy"], FRAME_ANCESTORS)
        text = re.sub(r"\s+", " ", visible_text(html))
        # Deck slides 12 and 13.
        self.assertIn("Christmas Competition", text)
        self.assertIn("FMAs: 3 Weeks of Christmas", text)
        self.assertIn("$500 · $500 · $500", text)
        self.assertIn("5 demos, 500 doors in weeks 1 and 2. 4 demos, 500 doors in week 3.", text)
        self.assertIn("9 sales by 12/23 earns $2,000. 12 sales by 1/1 earns an extra $1,000.", text)
        self.assertIn("Self Gen worth 2", text)
        self.assertIn("A Self Gen sale counts twice.", text)
        self.assertIn("Sales by opportunity owner, from 12/1.", text)
        self.assertNotIn("from 12/2.", text)
        self.assertIn("Dec 2 – Jan 1", text)
        self.assertIn("CC.closerBreakdown(person)", html)
        self.assertIn(' + " total " + countUnit(', html)
        self.assertIn(' + " self gen"', html)
        self.assertIn("body.oc-root .cc-card h3 { margin: 0; color: var(--ink); font-size: 21px; }", html)
        self.assertIn(".cc-meter-top { margin: 0; font-size: 13px; font-weight: 650; color: #3a4350; }", html)
        self.assertIn(".cc-meter-top b { font-size: 19px; color: var(--ink); }", html)
        self.assertIn("Dates and countdowns use Phoenix time.", text)
        self.assertNotIn('id="ccClock"', html)
        self.assertNotIn("cc-phx", html)
        self.assertIn("data-cc-range", html)
        self.assertIn("Starts in ", html)
        self.assertIn("Ends in ", html)
        self.assertIn("One Leggers do not count", text)
        self.assertIn("Solar Consultants", text)
        body_text = visible_text(html.split('<div class="wrap cc">', 1)[1])
        self.assertNotIn("—", body_text)
        self.assertNotRegex(text, r"(?i)\bfree\b")
        self.assertNotRegex(text, r"(?i)\b(sit|sits|sat)\b")
        self.assertNotIn("@", text)
        self.assertNotRegex(text, r"(?i)\b(phone|street)\b")
        # Festive pieces, safe motion, brand colors.
        self.assertIn('id="ccSantaLayer"', html)
        self.assertEqual(html.count('class="cc-santa"'), 1)
        self.assertIn("pointer-events: none", html)
        self.assertIn("overflow: hidden; pointer-events: none", html)
        self.assertIn("prefers-reduced-motion: reduce", html)
        self.assertIn(".cc-santa-layer, .cc-snow { display: none; }", html)
        self.assertIn("cc-flake", html)
        self.assertIn("cc-bulb", html)
        self.assertIn("#e2b14a", html)
        for brown in ("#7a560c", "#8a6410", "#7c2d12"):
            self.assertNotIn(brown, html.lower())
        self.assertNotIn("AI generated", html)
        # Data plumbing: locked feeds, read-only.
        for query in page.FEEDS["demos"].values():
            self.assertIn(query, html)
        self.assertIn(page.FEEDS["roster"], html)
        for query in list(page.FEEDS["sales"].values()) + list(page.FEEDS["self_gen"].values()):
            self.assertIn(query, html)
        self.assertIn("sit_by_setter_last_name", html)
        self.assertIn("sales_by_owner", html)
        self.assertIn("lead_source=Self%20Gen", html)
        self.assertIn("America/Phoenix", html)
        self.assertIn('type: "happy-solar-goose", action: "request-token"', html)
        self.assertIn('data-oc-native-filters="1"', html)
        self.assertIn("embed=1", html)
        self.assertEqual(html.count('aria-haspopup="menu"'), 6)
        for marker in ("__NAV_CSS__", "__NAV_HTML__", "__LOGIC_JS__", "__FEEDS__", "__BLOOM_FRAME__", "__JS_TOKEN__", "__JS_GETJSON__", "__SANTA__", "__FLAKES__", "__BULBS__"):
            self.assertNotIn(marker, html)
        self.assertIn("var ChristmasContest", html)
        # Demo-only FMA is built into the rules script, so the board does not
        # depend on the auth-gated JSON config list (which the page may see empty).
        self.assertIn("demo_only_fmas", html)
        self.assertIn("demoOnly: demoOnly", html)
        self.assertIn("DEFAULT_DEMO_ONLY_FMAS", html)
        self.assertIn("Calabrese", html)
        self.assertIn("EXCLUDED_FMAS", html)
        source = (API / "christmas_contest.py").read_text(encoding="utf-8")
        self.assertNotIn("identity_for_chat", source)
        self.assertNotIn("google.cloud", source)
        self.assertNotRegex(source, r"(?m)^\s*(import|from)\s+\S*firestore")
        self.assertNotIn(".stream(", source)
        self.assertNotIn("christmas_contest", (API / "warm_cache.py").read_text(encoding="utf-8"))

    def test_feed_windows_match_the_deck(self):
        feeds = page.FEEDS
        self.assertEqual(
            feeds["demos"]["w1"],
            "/api/metrics/demo_rate?oc_raw=1&format=json&start=2026-12-02&end=2026-12-09",
        )
        self.assertEqual(
            feeds["demos"]["w2"],
            "/api/metrics/demo_rate?oc_raw=1&format=json&start=2026-12-10&end=2026-12-16",
        )
        self.assertEqual(
            feeds["demos"]["w3"],
            "/api/metrics/demo_rate?oc_raw=1&format=json&start=2026-12-17&end=2026-12-23",
        )
        self.assertEqual(
            feeds["roster"],
            "/api/metrics/fma_weekly_review?oc_raw=1&format=json&start=2026-12-02&end=2026-12-23",
        )
        self.assertEqual(
            feeds["sales"]["g1"],
            "/api/metrics/sales?oc_raw=1&format=json&start=2026-12-01&end=2026-12-23",
        )
        self.assertEqual(
            feeds["sales"]["g2"],
            "/api/metrics/sales?oc_raw=1&format=json&start=2026-12-01&end=2027-01-01",
        )
        self.assertEqual(feeds["self_gen"]["g1"], feeds["sales"]["g1"] + "&lead_source=Self%20Gen")
        self.assertEqual(feeds["self_gen"]["g2"], feeds["sales"]["g2"] + "&lead_source=Self%20Gen")

    def test_demo_only_fma_is_config_not_a_new_feed(self):
        self.assertEqual(page.DEMO_ONLY_FMAS, ({"name": "Ollie Calabrese", "setterLastName": "Calabrese"},))
        # No new feed: his demos ride the same demo_rate setter feed as every FMA.
        self.assertEqual(sorted(page.FEEDS), ["demos", "roster", "sales", "self_gen"])
        config = page.contest_config()
        self.assertEqual(config["demo_only_fmas"], [dict(person) for person in page.DEMO_ONLY_FMAS])
        self.assertEqual([(w["id"], w["demos"], w["cash"]) for w in config["fma_weeks"]], [("w1", 5, 500), ("w2", 5, 500), ("w3", 4, 500)])

    def test_json_role_gate_does_not_build_a_board(self):
        def allowed(headers):
            with self._env():
                with patch.object(page, "contest_config", wraps=page.contest_config) as config:
                    status, response_headers, raw = invoke("GET", "/api/christmas_contest?format=json", headers)
                    return status, response_headers, raw, config

        status, headers, raw, config = allowed({})
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw.decode()), {"ok": False, "error": "unauthorized"})
        self.assertEqual(headers["Cache-Control"], "private, max-age=300")
        self.assertEqual(headers["Vary"], "Authorization")
        self.assertEqual(headers["Content-Security-Policy"], FRAME_ANCESTORS)
        self.assertEqual(config.call_count, 0)

        status, _, raw, config = allowed({"Authorization": "Bearer not-a-token"})
        self.assertEqual(status, 401)
        self.assertEqual(config.call_count, 0)

        for role in ("closer", "fma", "inbound"):
            status, _, raw, config = allowed(bloom_headers(role))
            self.assertEqual(status, 401, role)
            self.assertEqual(config.call_count, 0)

        for role in ("manager", "coach"):
            status, headers, raw, config = allowed(bloom_headers(role))
            self.assertEqual(status, 200, role)
            body = json.loads(raw.decode())
            self.assertEqual(body["ok"], True)
            self.assertEqual(body["timezone"], "America/Phoenix")
            self.assertEqual(
                [(w["id"], w["start"], w["end"], w["demos"], w["doors"], w["cash"]) for w in body["fma_weeks"]],
                [
                    ("w1", "2026-12-02", "2026-12-09", 5, 500, 500),
                    ("w2", "2026-12-10", "2026-12-16", 5, 500, 500),
                    ("w3", "2026-12-17", "2026-12-23", 4, 500, 500),
                ],
            )
            self.assertEqual(
                [(g["start"], g["end"], g["sales"], g["cash"]) for g in body["solar_consultants"]["goals"]],
                [("2026-12-01", "2026-12-23", 9, 2000), ("2026-12-01", "2027-01-01", 12, 1000)],
            )
            self.assertEqual(body["solar_consultants"]["self_gen_weight"], 2)
            self.assertEqual(body["demo_only_fmas"], [{"name": "Ollie Calabrese", "setterLastName": "Calabrese"}])
            self.assertNotIn("@", raw.decode())
            self.assertEqual(config.call_count, 1)

        status, _, raw, _config = allowed(basic_headers())
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw.decode())["ok"])

    def test_page_script_does_not_write(self):
        html = page.render_page()
        script = html.split("var CC", 1)[1]
        self.assertNotRegex(script, r"method:\s*['\"](POST|PUT|PATCH|DELETE)")
        self.assertNotRegex(visible_text(html), r"(?i)\b(sit|sits|sat)\b")


if __name__ == "__main__":
    unittest.main()
