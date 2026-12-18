# -*- coding: utf-8 -*-
"""Regression: Sales List "All time" must not be bounded by the shared Data Center date filter.

The shared fetch patch in api/dashboard_nav.py adds start/end (from the page URL or
localStorage hsOpsFilters) to every same-origin /api/metrics/ request that has no
start/end/year/month and no oc_raw. The Sales List All time request only sends
timeframe + installer, so a saved range (e.g. Dec 1-14) silently bounded All time.

This test renders the real Sales List page, pulls the real shared fetch-patch code and
the page's own request-URL code out of the rendered HTML, runs them in node, and checks
the URL that actually reaches the network.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))

import importlib.util  # noqa: E402

# Unique module name: tests/test_sales_list.py registers api/metrics/sales_list.py as "sales_list".
_spec = importlib.util.spec_from_file_location("sales_list_page_shared_filter", API / "sales_list.py")
page = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(page)

SAVED_START = "2026-12-01"
SAVED_END = "2026-12-14"


def _match_brace(src: str, open_idx: int) -> int:
    """Index just past the brace that closes the '{' at open_idx (ignores strings, good enough here)."""
    depth = 0
    i = open_idx
    quote = None
    while i < len(src):
        ch = src[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise AssertionError("unbalanced braces")


def _shared_patch_js(html: str) -> str:
    """Shared filter helpers + the window.fetch patch, exactly as rendered by dashboard_nav."""
    start = html.index("var FILTER_KEY = 'hsOpsFilters';")
    patch_at = html.index("if (window.fetch && !window.__hsOpsFetchPatched)", start)
    end = _match_brace(html, html.index("{", patch_at))
    return html[start:end]


def _page_function(html: str, name: str) -> str:
    at = html.index("function " + name + "(")
    return html[at : _match_brace(html, html.index("{", at))]


def _page_request_exprs(html: str) -> dict:
    """The expressions the page uses for its list fetch and JSON link."""
    load_src = _page_function(html, "load")
    fetch_match = re.search(r"fetch\((['\"]/api/metrics/sales_list\?['\"][^;]*?)\);", load_src)
    assert fetch_match, "Sales List load() no longer fetches /api/metrics/sales_list"
    link_match = re.search(r"getElementById\('jsonLink'\)\.href = ([^;]+);", load_src)
    assert link_match, "Sales List load() no longer sets the JSON link"
    return {"fetch": fetch_match.group(1), "link": link_match.group(1)}


NODE_HARNESS = r"""
const cfg = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const results = {};
for (const sc of cfg.scenarios) {
  const store = Object.assign({}, sc.localStorage || {});
  const location = new URL(sc.pageUrl);
  const captured = [];
  const window = {
    location: location,
    fetch: function(input) { captured.push(String(input)); return Promise.resolve({ ok: true }); },
    addEventListener: function() {},
    dispatchEvent: function() {},
    requestAnimationFrame: function() {},
    setTimeout: function() {},
  };
  const localStorage = {
    getItem: function(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem: function(k, v) { store[k] = String(v); },
  };
  const page = { timeframe: sc.timeframe, installer: sc.installer, month: sc.month || '', salesperson: sc.salesperson || '' };
  const fn = new Function('window', 'localStorage', 'page', 'otherUrl', `
    ${cfg.patch}
    var timeframe = page.timeframe;
    var installer = page.installer;
    var currentYear = 2026;
    var searchQuery = '';
    var sortDesc = false;
    var monthSel = { value: page.month };
    var salespersonSel = { value: page.salesperson };
    ${cfg.helpers}
    var out = { link: ${cfg.link} };
    if (otherUrl) {
      window.fetch(otherUrl);
    } else {
      window.fetch(${cfg.fetch});
    }
    return out;
  `);
  const out = fn(window, localStorage, page, sc.otherUrl || '');
  results[sc.name] = { link: out.link, requested: captured };
}
process.stdout.write(JSON.stringify(results));
"""


@unittest.skipUnless(shutil.which("node"), "node is required to execute the shared fetch patch")
class SalesListSharedFilterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = page.render_html("all", 2026, 12, None, "all", "")
        exprs = _page_request_exprs(html)
        helpers = "\n".join(
            _page_function(html, n)
            for n in ("selectedMonthValue", "parseMonthValue", "query", "viewQuery")
        )
        for extra in ("metricsQuery",):
            if ("function " + extra + "(") in html:
                helpers += "\n" + _page_function(html, extra)
        saved = {"hsOpsFilters": json.dumps({"start": SAVED_START, "end": SAVED_END})}
        scenarios = [
            {"name": "all_saved", "pageUrl": "https://x.test/api/sales_list", "localStorage": saved,
             "timeframe": "all", "installer": "all"},
            {"name": "all_url", "pageUrl": f"https://x.test/api/sales_list?start={SAVED_START}&end={SAVED_END}",
             "timeframe": "all", "installer": "all"},
            {"name": "month", "pageUrl": "https://x.test/api/sales_list", "localStorage": saved,
             "timeframe": "month", "installer": "all", "month": "2026-12"},
            {"name": "year_rep", "pageUrl": "https://x.test/api/sales_list", "localStorage": saved,
             "timeframe": "year", "installer": "solar", "salesperson": "Rep A"},
            {"name": "other_dashboard", "pageUrl": "https://x.test/api/other", "localStorage": saved,
             "timeframe": "all", "installer": "all", "otherUrl": "/api/metrics/sales?format=json"},
        ]
        cfg = {"patch": _shared_patch_js(html), "helpers": helpers, "fetch": exprs["fetch"],
               "link": exprs["link"], "scenarios": scenarios}
        proc = subprocess.run(["node", "-e", NODE_HARNESS], input=json.dumps(cfg),
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError("node harness failed: " + proc.stderr)
        cls.results = json.loads(proc.stdout)

    def _qs(self, name):
        requested = self.results[name]["requested"]
        self.assertEqual(len(requested), 1, requested)
        url = urlparse(requested[0])
        self.assertIn(url.path.rsplit("/", 1)[-1], {"sales_list", "sales"})
        return {k: v[0] for k, v in parse_qs(url.query).items()}

    def test_all_time_ignores_saved_shared_range(self):
        qs = self._qs("all_saved")
        self.assertEqual(qs.get("timeframe"), "all")
        self.assertNotIn("start", qs, "shared hsOpsFilters start was injected into Sales List All time")
        self.assertNotIn("end", qs, "shared hsOpsFilters end was injected into Sales List All time")
        self.assertEqual(qs.get("oc_raw"), "1")

    def test_all_time_ignores_page_url_range(self):
        qs = self._qs("all_url")
        self.assertNotIn("start", qs)
        self.assertNotIn("end", qs)

    def test_json_link_matches_all_time_request(self):
        link = self.results["all_saved"]["link"]
        qs = {k: v[0] for k, v in parse_qs(urlparse(link).query).items()}
        self.assertEqual(qs.get("timeframe"), "all")
        self.assertEqual(qs.get("oc_raw"), "1")
        self.assertNotIn("start", qs)

    def test_month_and_year_and_salesperson_still_sent(self):
        month = self._qs("month")
        self.assertEqual((month.get("timeframe"), month.get("year"), month.get("month")), ("month", "2026", "12"))
        self.assertNotIn("start", month)
        year = self._qs("year_rep")
        self.assertEqual((year.get("timeframe"), year.get("year")), ("year", "2026"))
        self.assertEqual(year.get("installer"), "solar")
        self.assertEqual(year.get("salesperson"), "Rep A")
        self.assertNotIn("start", year)

    def test_other_dashboards_still_get_shared_range(self):
        qs = self._qs("other_dashboard")
        self.assertEqual(qs.get("start"), SAVED_START)
        self.assertEqual(qs.get("end"), SAVED_END)
        self.assertNotIn("oc_raw", qs)


if __name__ == "__main__":
    unittest.main()
