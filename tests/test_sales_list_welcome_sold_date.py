# -*- coding: utf-8 -*-
"""Regression: a new sale starts with its welcome call NOT completed.

A contact can be sold again (its Sold Date / submissionDate moves forward) while
its welcome-call history still holds a completion from the earlier sale. The row
status (welcomeCallOutcome/Risk/At/By, the "Completed" vs "Needs call" badge) must
only come from welcome calls logged on or after the row's current Sold Date. The
full history stays on the row (row["welcomeCalls"]) and in the history panel.

Covers the server merge (api/metrics/sales_list.py) and the client applyWelcome()
that runs when the welcome panel opens / after a save (api/sales_list.py), which
used to overwrite the server's status with the raw latest entry.

All data below is synthetic.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
METRICS = API / "metrics"
for _path in (str(API), str(METRICS)):
    if _path not in sys.path:
        sys.path.append(_path)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


# api/metrics/sales_list.py imports these by bare name; register the metrics versions
# (api/ has a same-named essential_sales.py), exactly as tests/test_sales_list.py does.
for _dep in ("sales", "essential_sales"):
    _spec = importlib.util.spec_from_file_location(_dep, METRICS / f"{_dep}.py")
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[_dep] = _mod
    _spec.loader.exec_module(_mod)

# Unique module names so this file does not clobber tests/test_sales_list.py registrations.
sales_list = _load("sales_list_welcome_sold_date_metrics", METRICS / "sales_list.py")
page = _load("sales_list_welcome_sold_date_page", API / "sales_list.py")


def _call(outcome, logged_at, risk="Low risk", entry_id="e", logged_by="Rep"):
    return {
        "id": entry_id,
        "loggedBy": logged_by,
        "loggedAt": logged_at,
        "outcome": outcome,
        "notes": "",
        "risk": risk,
    }


def _merged(sold_date, calls):
    rows = [{"contactId": "c1", "client": "Test Customer", "submissionDate": sold_date}]
    return sales_list.merge_contact_overlays(rows, {"c1": {"note": "", "welcomeCalls": calls}})[0]


class ServerWelcomeStatusTest(unittest.TestCase):
    def test_completion_before_current_sold_date_needs_call(self):
        calls = [_call("Completed", "2026-03-12", risk="Medium risk")]
        row = _merged("2026-12-15", calls)
        self.assertEqual(row["welcomeCallOutcome"], "")
        self.assertEqual(row["welcomeCallRisk"], "")
        self.assertEqual(row["welcomeCallAt"], "")
        self.assertEqual(row["welcomeCallBy"], "")

    def test_full_history_still_returned(self):
        calls = [
            _call("No Answer - Attempt 1", "2026-03-10", entry_id="a"),
            _call("Completed", "2026-03-12", entry_id="b"),
        ]
        row = _merged("2026-12-15", calls)
        self.assertEqual([c["id"] for c in row["welcomeCalls"]], ["a", "b"])
        self.assertEqual(row["welcomeCalls"][1]["outcome"], "Completed")

    def test_completion_logged_on_sold_date_stays_completed(self):
        row = _merged("2026-12-15", [_call("Completed", "2026-12-15", risk="High risk")])
        self.assertEqual(row["welcomeCallOutcome"], "Completed")
        self.assertEqual(row["welcomeCallRisk"], "High risk")
        self.assertEqual(row["welcomeCallAt"], "2026-12-15")

    def test_later_call_after_older_completion_wins(self):
        calls = [
            _call("Completed", "2026-03-12", entry_id="old"),
            _call("No Answer - Attempt 1", "2026-12-16T15:00:00Z", risk="High risk", entry_id="new"),
        ]
        row = _merged("2026-12-15", calls)
        self.assertEqual(row["welcomeCallOutcome"], "No Answer - Attempt 1")
        self.assertEqual(row["welcomeCallRisk"], "High risk")
        self.assertEqual(len(row["welcomeCalls"]), 2)

    def test_latest_qualifying_call_in_stored_order(self):
        # A pre-sale completion stored after a post-sale attempt must not win.
        calls = [
            _call("No Answer - Attempt 1", "2026-12-15", entry_id="new"),
            _call("Completed", "2026-03-12", entry_id="old"),
        ]
        row = _merged("2026-12-15", calls)
        self.assertEqual(row["welcomeCallOutcome"], "No Answer - Attempt 1")

    def test_iso_utc_timestamp_uses_new_york_date(self):
        # 02:00Z on Dec 16 is 21:00 on Dec 15 in New York -> before a Dec 16 sale.
        row = _merged("2026-12-16", [_call("Completed", "2026-12-16T02:00:00Z")])
        self.assertEqual(row["welcomeCallOutcome"], "")
        # ...and on/after a Dec 15 sale.
        row = _merged("2026-12-15", [_call("Completed", "2026-12-16T02:00:00Z")])
        self.assertEqual(row["welcomeCallOutcome"], "Completed")
        # Fractional-second production format.
        row = _merged("2026-12-15", [_call("Completed", "2026-12-15T22:26:58.107025Z")])
        self.assertEqual(row["welcomeCallOutcome"], "Completed")
        self.assertEqual(sales_list.welcome_call_local_date("2026-12-16T02:00:00Z"), "2026-12-15")
        self.assertEqual(sales_list.welcome_call_local_date("2026-12-15"), "2026-12-15")

    def test_missing_or_unparseable_logged_at_is_not_hidden(self):
        row = _merged("2026-12-15", [_call("Completed", "")])
        self.assertEqual(row["welcomeCallOutcome"], "Completed")
        row = _merged("2026-12-15", [_call("Completed", "sometime last week")])
        self.assertEqual(row["welcomeCallOutcome"], "Completed")

    def test_missing_sold_date_keeps_latest_entry(self):
        row = _merged("", [_call("Completed", "2026-03-12")])
        self.assertEqual(row["welcomeCallOutcome"], "Completed")

    def test_no_calls_needs_call(self):
        row = _merged("2026-12-16", [])
        self.assertEqual(row["welcomeCallOutcome"], "")
        self.assertEqual(row["welcomeCalls"], [])


def _match_brace(src: str, open_idx: int) -> int:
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
        elif ch == "/" and src[i + 1 : i + 2] == "/":
            i = src.index("\n", i)
            continue
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise AssertionError("unbalanced braces")


def _page_function(html: str, name: str) -> str:
    at = html.index("function " + name + "(")
    return html[at : _match_brace(html, html.index("{", at))]


CLIENT_HARNESS = r"""
const cfg = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = {};
for (const sc of cfg.scenarios) {
  const rows = [Object.assign({ contactId: 'c1' }, sc.row)];
  const fn = new Function('allRows', `
    var renderCount = 0;
    function renderVisible() { renderCount++; }
    ${cfg.helpers}
    applyWelcome('c1', ${JSON.stringify(sc.data)});
    return renderCount;
  `);
  const renders = fn(rows);
  out[sc.name] = { row: rows[0], renders: renders };
}
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node is required to run the page's applyWelcome()")
class ClientApplyWelcomeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = page.render_html("all", 2026, 12, None, "all", "")
        helpers = _page_function(html, "applyWelcome")
        for extra in ("welcomeCallDate", "currentWelcomeCall"):
            if ("function " + extra + "(") in html:
                helpers += "\n" + _page_function(html, extra)
        old = _call("Completed", "2026-03-12", risk="Medium risk", entry_id="old")
        same_day = _call("Completed", "2026-12-15", risk="High risk", entry_id="same")
        later = _call("No Answer - Attempt 1", "2026-12-16T15:00:00Z", entry_id="later")
        late_utc = _call("Completed", "2026-12-16T02:00:00Z", entry_id="utc")
        server_row = {"submissionDate": "2026-12-15", "welcomeCallOutcome": "", "welcomeCallRisk": "",
                      "welcomeCallAt": "", "welcomeCallBy": "", "welcomeCalls": [old]}
        scenarios = [
            # GET /api/metrics/sales_list_welcome_calls when the panel opens.
            {"name": "get_old", "row": server_row, "data": {"ok": True, "contactId": "c1",
                                                            "welcomeCalls": [old], "latest": old}},
            # POST response after saving a new attempt.
            {"name": "post_later", "row": server_row, "data": {"ok": True, "contactId": "c1",
                                                               "welcomeCalls": [old, later], "latest": later}},
            {"name": "get_same_day", "row": dict(server_row, welcomeCalls=[same_day]),
             "data": {"ok": True, "contactId": "c1", "welcomeCalls": [same_day], "latest": same_day}},
            {"name": "utc_before_sale", "row": dict(server_row, submissionDate="2026-12-16"),
             "data": {"ok": True, "contactId": "c1", "welcomeCalls": [late_utc], "latest": late_utc}},
            {"name": "no_sold_date", "row": dict(server_row, submissionDate=""),
             "data": {"ok": True, "contactId": "c1", "welcomeCalls": [old], "latest": old}},
        ]
        proc = subprocess.run(["node", "-e", CLIENT_HARNESS],
                              input=json.dumps({"helpers": helpers, "scenarios": scenarios}),
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError("node harness failed: " + proc.stderr)
        cls.results = json.loads(proc.stdout)

    def test_get_with_old_completion_does_not_flip_to_completed(self):
        row = self.results["get_old"]["row"]
        self.assertEqual(row["welcomeCallOutcome"], "")
        self.assertEqual(row["welcomeCallRisk"], "")
        self.assertEqual(row["welcomeCallAt"], "")
        # Full history kept for the history panel / search.
        self.assertEqual([c["id"] for c in row["welcomeCalls"]], ["old"])
        self.assertEqual(self.results["get_old"]["renders"], 1)

    def test_post_after_sale_uses_new_outcome(self):
        row = self.results["post_later"]["row"]
        self.assertEqual(row["welcomeCallOutcome"], "No Answer - Attempt 1")
        self.assertEqual(len(row["welcomeCalls"]), 2)

    def test_same_day_completion_stays_completed(self):
        row = self.results["get_same_day"]["row"]
        self.assertEqual(row["welcomeCallOutcome"], "Completed")
        self.assertEqual(row["welcomeCallRisk"], "High risk")

    def test_utc_timestamp_compared_by_new_york_date(self):
        self.assertEqual(self.results["utc_before_sale"]["row"]["welcomeCallOutcome"], "")

    def test_missing_sold_date_keeps_latest(self):
        self.assertEqual(self.results["no_sold_date"]["row"]["welcomeCallOutcome"], "Completed")


if __name__ == "__main__":
    unittest.main()
