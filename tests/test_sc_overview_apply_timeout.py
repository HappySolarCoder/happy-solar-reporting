# -*- coding: utf-8 -*-

"""SC Overview Apply / page-load timeout (ticket 1k5rq41argt).

Prod logs (2026-12-15): each GET /api/sc_overview took 30s to ~150s, and the
page ran build_payload twice in series (once for the HTML shell's owner
dropdown, once for the ?format=json fetch). Wide date ranges went past the 90s
maxDuration and the page showed blank KPIs.

Locks:
- The HTML path builds owner options only, never build_payload.
- The two full ghl_opportunities_v2 Two-Touch scans are one pass with the same
  numbers as before; stage history only loads when a sold opp lands in the
  touch window.
- start/end pass through to the window labels.
- load() handles non-200, non-JSON, network errors, and timeouts.
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import test_sc_overview_sales as base  # noqa: E402

sc_overview = base.sc_overview
SC_OVERVIEW_SRC = base.SC_OVERVIEW_SRC

RUEBEN, JEFF, QUINCY = base.RUEBEN, base.JEFF, base.QUINCY
BUFFALO_SOLD = base.BUFFALO_SOLD
NEGOTIATING = "s-demo-negotiating"
ONE_LEGGER = "s-one-legger"
LOCKER_NEG = "s-locker-neg"
OPP_COLLECTION = "ghl_opportunities_v2"
HISTORY_COLLECTION = "ghl_opportunity_stage_history_v1"


# ------------------------------------------------------------------ fakes


class CountingDb(base.FakeDb):
    """FakeDb that counts stream() calls per collection (filtered vs full)."""

    def __init__(self, collections):
        super().__init__(collections)
        self.full_streams: dict[str, int] = {}
        self.filtered_streams: dict[str, int] = {}

    def collection(self, name):
        db = self
        store = self._c.setdefault(name, {})

        class _CountingQuery(base._Query):
            def where(self, field, op, value):
                return _CountingQuery(self._store, self._filters + ((field, op, value),))

            def stream(self):
                bucket = db.filtered_streams if self._filters else db.full_streams
                bucket[name] = bucket.get(name, 0) + 1
                return super().stream()

        class _CountingCollection(_CountingQuery):
            def document(self, doc_id):
                return base._Ref(self._store, doc_id)

        return _CountingCollection(store)


class _Body:
    def __init__(self):
        self.buf = bytearray()

    def write(self, data):
        self.buf.extend(data)


class _Request:
    def __init__(self, path):
        self.path = path
        self.headers = {}
        self.wfile = _Body()
        self.status = None
        self.sent = []

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.sent.append((key, value))

    def end_headers(self):
        return None


# ---------------------------------------------------------------- fixture


def touch_db() -> CountingDb:
    """five_case_db plus touch-stage opps, stage history, and a locker pipeline."""
    seed = base.five_case_db()._c
    now = datetime.now(timezone.utc)
    opps = seed[OPP_COLLECTION]
    contacts = seed["ghl_contacts_v2"]

    # Two-touch close: Sit on Oct 5, Demo-Negotiating Oct 8, sold Oct 20.
    contacts["c8"] = base._contact("c8", "2026-10-20")
    opps["o8"] = base._opp("o8", "c8", JEFF, BUFFALO_SOLD, (2026, 10, 5))
    seed[HISTORY_COLLECTION] = {
        "h8a": {
            "opportunityId": "o8",
            "toStageId": NEGOTIATING,
            "toStageName": "Demo-Negotiating",
            "pipelineName": "Buffalo",
            "effectiveAt": datetime(2026, 10, 8, 15, tzinfo=timezone.utc),
        },
        "h8b": {
            "opportunityId": "o8",
            "toStageId": BUFFALO_SOLD,
            "toStageName": "Sold",
            "pipelineName": "Buffalo",
            "effectiveAt": datetime(2026, 10, 20, 15, tzinfo=timezone.utc),
        },
    }

    # Open touch-stage queue: one stale (30d), one fresh (2d), one via the
    # stageName fallback, one in Inbound/Lead Locker (excluded), and one
    # touch-stage opp whose lead source fails a Sweeper filter.
    def open_touch(oid, cid, owner, stage, days_old, pipeline="p-buffalo", lead="Doors"):
        contacts[cid] = base._contact(cid, "", lead)
        opps[oid] = {
            "id": oid,
            "contactId": cid,
            "assignedTo": owner,
            "pipelineId": pipeline,
            "pipelineStageId": stage,
            "lastStageChangeAt": now - timedelta(days=days_old, hours=6),
        }

    open_touch("t1", "ct1", RUEBEN, NEGOTIATING, 30)
    open_touch("t2", "ct2", RUEBEN, ONE_LEGGER, 2)
    open_touch("t3", "ct3", QUINCY, "", 12)
    opps["t3"]["stageName"] = "Demo - Not Interested"
    open_touch("t4", "ct4", JEFF, LOCKER_NEG, 40, pipeline="p-locker")
    open_touch("t5", "ct5", JEFF, NEGOTIATING, 9, lead="Sweeper")

    pipelines = seed["ghl_pipelines_v2"]
    pipelines["p-buffalo"]["stages"] += [
        {"id": NEGOTIATING, "name": "Demo-Negotiating"},
        {"id": ONE_LEGGER, "name": "One Legger"},
    ]
    pipelines["p-locker"] = {
        "id": "p-locker",
        "name": "Inbound/Lead Locker",
        "stages": [{"id": LOCKER_NEG, "name": "Demo-Negotiating"}],
    }
    return CountingDb(seed)


def legacy_touch_rows(db, *, touch_month: int, lead_source: str = "") -> dict[str, dict[str, Any]]:
    """Verbatim port of the pre-fix two separate full-scan Two-Touch passes."""
    m = sc_overview
    user_names = m.user_name_lookup(db)
    stage_names, pipeline_names = m.stage_name_lookup(db)
    contacts = m.load_contacts(db)
    stage_history_by_opp = m.load_stage_history_by_opportunity(db)
    rep_roster = m.load_rep_roster(db, user_names)
    owner_directory = m.build_owner_directory(db, rep_roster, user_names)
    allowed_owner_ids = set(owner_directory.keys())
    touch_start_local, touch_end_local, _s, _e = m.month_window(2026, touch_month)
    now_utc = datetime.now(timezone.utc)

    def blank(oid, label):
        return {
            "owner_id": oid, "owner": label, "team": owner_directory.get(oid, {}).get("team", ""),
            "two_touch_closes": 0, "sales_total": 0, "open_touch_opps": 0,
            "stale_touch_opps": 0, "oldest_touch_days": 0,
        }

    touch_rows = {oid: blank(oid, owner_directory[oid]["label"]) for oid in allowed_owner_ids}

    for doc in db.collection(OPP_COLLECTION).stream():
        opp = doc.to_dict() or {}
        if m.is_non_funnel_pipeline(opp.get("pipelineId")):
            continue
        owner = m.compact_str(opp.get("assignedTo"))
        if owner not in allowed_owner_ids:
            continue
        stage_id = m.compact_str(opp.get("pipelineStageId"))
        if stage_id not in m.SALE_STAGE_IDS:
            continue
        contact = contacts.get(m.compact_str(opp.get("contactId")))
        if not m.passes_lead_source_filter(lead_source, contact, opp):
            continue
        if not m.sold_date_in_window(contact, touch_start_local, touch_end_local):
            continue
        history_rows = stage_history_by_opp.get(m.compact_str(opp.get("id") or doc.id), [])
        touch_rows[owner]["sales_total"] += 1
        if m.qualifies_two_touch_close(opp, contact, stage_names, history_rows):
            touch_rows[owner]["two_touch_closes"] += 1

    for doc in db.collection(OPP_COLLECTION).stream():
        opp = doc.to_dict() or {}
        if m.is_non_funnel_pipeline(opp.get("pipelineId")):
            continue
        owner = m.compact_str(opp.get("assignedTo"))
        if owner not in allowed_owner_ids:
            continue
        contact = contacts.get(m.compact_str(opp.get("contactId")))
        if not m.passes_lead_source_filter(lead_source, contact, opp):
            continue
        pid = m.compact_str(opp.get("pipelineId"))
        pname = m.compact_str(pipeline_names.get(pid, pid))
        if pname.lower() == "inbound/lead locker":
            continue
        stage_id = m.compact_str(opp.get("pipelineStageId") or opp.get("pipelineStageUId"))
        stage_name = (
            m.compact_str(stage_names.get(stage_id))
            or m.compact_str(opp.get("pipelineStageName"))
            or m.compact_str(opp.get("stageName"))
            or stage_id
        )
        if not m.is_touch_close_stage(stage_name):
            continue
        if stage_id in m.SALE_STAGE_IDS:
            continue
        touch_rows[owner]["open_touch_opps"] += 1
        stage_changed_at = m.as_dt(opp.get("lastStageChangeAt")) or m.as_dt(opp.get("updatedAt"))
        if stage_changed_at:
            age_days = max(0, int((now_utc - stage_changed_at.astimezone(timezone.utc)).total_seconds() // 86400))
            touch_rows[owner]["oldest_touch_days"] = max(touch_rows[owner]["oldest_touch_days"], age_days)
            if age_days >= m.TOUCH_PIPELINE_STALE_DAYS:
                touch_rows[owner]["stale_touch_opps"] += 1
    return touch_rows


TOUCH_KEYS = ("two_touch_closes", "sales_total", "open_touch_opps", "stale_touch_opps", "oldest_touch_days")


def _touch_by_owner(payload) -> dict[str, dict[str, int]]:
    return {row["owner_id"]: {k: int(row[k]) for k in TOUCH_KEYS} for row in payload["touch_table"]}


# ------------------------------------------------------------------ tests


class HtmlPathIsCheapTests(unittest.TestCase):
    def test_html_path_never_calls_build_payload(self):
        db = touch_db()
        with patch.object(sc_overview, "get_db", return_value=db), patch.object(
            sc_overview, "build_payload", side_effect=AssertionError("HTML path must not build the payload")
        ) as heavy:
            req = _Request("/api/sc_overview?start=2026-01-01&end=2026-12-15")
            sc_overview.handler.do_GET(req)
        self.assertEqual(req.status, 200, req.wfile.buf.decode("utf-8")[:500])
        heavy.assert_not_called()
        html = req.wfile.buf.decode("utf-8")
        # Owner dropdown still comes from roster + owner directory.
        for label in ("Rueben Hand", "Jeff Salas", "Quincy Sermons"):
            self.assertIn(label, html)
        self.assertIn('value="2026-01-01"', html)
        self.assertIn('value="2026-12-15"', html)

    def test_html_path_skips_contacts_and_stage_history(self):
        db = touch_db()
        with patch.object(sc_overview, "get_db", return_value=db):
            req = _Request("/api/sc_overview")
            sc_overview.handler.do_GET(req)
        self.assertEqual(req.status, 200)
        self.assertNotIn("ghl_contacts_v2", db.full_streams)
        self.assertNotIn(HISTORY_COLLECTION, db.full_streams)
        self.assertEqual(db.full_streams.get(OPP_COLLECTION), 1)  # owner directory only
        self.assertEqual(db.filtered_streams, {})

    def test_html_owner_options_match_payload_owner_options(self):
        db = touch_db()
        payload = base._payload(db, 10)
        self.assertEqual(sc_overview.build_owner_options(db), payload["owner_options"])

    def test_json_path_still_runs_build_payload_once(self):
        with patch.object(sc_overview, "get_db", return_value=object()), patch.object(
            sc_overview, "build_payload", return_value={"owner_options": []}
        ) as heavy, patch.object(sc_overview, "build_owner_options") as cheap:
            req = _Request("/api/sc_overview?format=json")
            sc_overview.handler.do_GET(req)
        self.assertEqual(req.status, 200)
        self.assertEqual(heavy.call_count, 1)
        cheap.assert_not_called()


class MergedOpportunityPassTests(unittest.TestCase):
    def test_touch_rows_match_legacy_two_pass(self):
        for month in (10, 11):
            for lead_source in ("", "Doors", "Sweeper"):
                with self.subTest(month=month, lead_source=lead_source):
                    payload = base._payload(touch_db(), month, lead_source=lead_source)
                    legacy = legacy_touch_rows(touch_db(), touch_month=month, lead_source=lead_source)
                    expected = {oid: {k: row[k] for k in TOUCH_KEYS} for oid, row in legacy.items()}
                    self.assertEqual(_touch_by_owner(payload), expected)

    def test_touch_numbers_on_fixture(self):
        payload = base._payload(touch_db(), 10)
        by_owner = _touch_by_owner(payload)
        # Jeff: o4 + o8 sold in Oct, o8 is a two-touch close; t4 is Lead Locker, t5 is open (9d).
        self.assertEqual(by_owner[JEFF]["sales_total"], 2)
        self.assertEqual(by_owner[JEFF]["two_touch_closes"], 1)
        self.assertEqual(by_owner[JEFF]["open_touch_opps"], 1)
        self.assertEqual(by_owner[JEFF]["stale_touch_opps"], 1)
        # Rueben: t1 stale (30d) + t2 fresh (2d).
        self.assertEqual(by_owner[RUEBEN]["open_touch_opps"], 2)
        self.assertEqual(by_owner[RUEBEN]["stale_touch_opps"], 1)
        self.assertEqual(by_owner[RUEBEN]["oldest_touch_days"], 30)
        # Quincy: t3 via the stageName fallback.
        self.assertEqual(by_owner[QUINCY]["open_touch_opps"], 1)
        totals = payload["touch_totals"]
        self.assertEqual(totals["two_touch_closes"], 1)
        self.assertEqual(totals["open_touch_opps"], 4)

    def test_summary_numbers_unchanged_by_the_merge(self):
        # Same expectations as test_sc_overview_sales on the base fixture.
        payload = base._payload(base.five_case_db(), 10)
        self.assertEqual(payload["totals"]["sales"], 6)
        self.assertEqual(payload["totals"]["completed"], 8)
        self.assertEqual(payload["totals"]["opps_ran"], 8)

    def test_build_payload_scans_opportunities_once_beyond_owner_directory(self):
        db = touch_db()
        with patch.object(sc_overview, "sold_date_sales_by_owner", return_value={}):
            base._payload(db, 10)
        # owner directory + one merged Two-Touch pass (was three).
        self.assertEqual(db.full_streams.get(OPP_COLLECTION), 2)
        self.assertEqual(db.full_streams.get(HISTORY_COLLECTION), 1)

    def test_stage_history_skipped_when_no_sold_opp_in_touch_window(self):
        db = touch_db()
        with patch.object(sc_overview, "sold_date_sales_by_owner", return_value={}):
            payload = base._payload(db, 3)  # March: nothing sold
        self.assertNotIn(HISTORY_COLLECTION, db.full_streams)
        self.assertEqual(payload["touch_totals"]["sales_total"], 0)
        # Open queue is not date filtered, so it still counts.
        self.assertEqual(payload["touch_totals"]["open_touch_opps"], 4)


class DateRangePassThroughTests(unittest.TestCase):
    def test_start_end_set_window_labels(self):
        payload = base._payload(
            touch_db(), 10, start="2026-10-01", end="2026-10-15",
            touch_start="2026-10-10", touch_end="2026-10-31",
        )
        self.assertEqual(payload["window_start"], "2026-10-01")
        self.assertEqual(payload["window_end"], "2026-10-15")
        self.assertEqual(payload["touch_filters"]["window_start"], "2026-10-10")
        self.assertEqual(payload["touch_filters"]["window_end"], "2026-10-31")

    def test_full_year_range_counts_every_sold_date(self):
        payload = base._payload(touch_db(), 12, start="2026-01-01", end="2026-12-15")
        self.assertEqual(payload["window_start"], "2026-01-01")
        self.assertEqual(payload["window_end"], "2026-12-15")
        # Oct (6 + o8) + Nov (c2) Sold Dates.
        self.assertEqual(payload["totals"]["sales"], 8)

    def test_json_request_passes_start_end_to_build_payload(self):
        with patch.object(sc_overview, "get_db", return_value=object()), patch.object(
            sc_overview, "build_payload", return_value={"owner_options": []}
        ) as heavy:
            req = _Request(
                "/api/sc_overview?format=json&start=2026-01-01&end=2026-12-15"
                "&touch_start=2026-11-01&touch_end=2026-11-30&team=buffalo&lead_source=Doors"
            )
            sc_overview.handler.do_GET(req)
        self.assertEqual(req.status, 200)
        kwargs = heavy.call_args.kwargs
        self.assertEqual(kwargs["start"], "2026-01-01")
        self.assertEqual(kwargs["end"], "2026-12-15")
        self.assertEqual(kwargs["touch_start"], "2026-11-01")
        self.assertEqual(kwargs["touch_end"], "2026-11-30")
        self.assertEqual(kwargs["team"], "buffalo")
        self.assertEqual(kwargs["lead_source"], "Doors")

    def test_json_error_is_plain_text_500(self):
        with patch.object(sc_overview, "get_db", return_value=object()), patch.object(
            sc_overview, "build_payload", side_effect=ValueError("Invalid start/end date; expected YYYY-MM-DD")
        ):
            req = _Request("/api/sc_overview?format=json&start=bad&end=2026-12-15")
            sc_overview.handler.do_GET(req)
        self.assertEqual(req.status, 500)
        self.assertTrue(req.wfile.buf.decode("utf-8").startswith("ERROR:"))


class FrontEndErrorHandlingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = sc_overview.render_html(
            year=2026, month=12, touch_year=2026, touch_month=12, owner_options=[],
            selected_team="", selected_owner="", selected_lead_source="",
            start="2026-01-01", end="2026-12-15", touch_start="", touch_end="",
        )
        cls.load_js = cls.html.split("async function load()", 1)[1].split("\n    }\n", 1)[0]

    def test_load_reads_text_and_guards_json_parse(self):
        self.assertIn("await res.text()", self.load_js)
        self.assertIn("JSON.parse(text)", self.load_js)
        self.assertNotIn("res.json()", self.load_js)
        self.assertIn("invalid response", self.load_js)

    def test_load_handles_non_ok_timeout_and_network_errors(self):
        self.assertIn("if (!res.ok)", self.load_js)
        self.assertIn("res.status === 504", self.load_js)
        self.assertIn("AbortController", self.load_js)
        self.assertIn("SC_LOAD_TIMEOUT_MS", self.load_js)
        self.assertIn("AbortError", self.load_js)
        self.assertIn("network error", self.load_js)
        self.assertIn("} catch (err) {", self.load_js)

    def test_error_state_fills_kpis_tables_and_hides_loader(self):
        self.assertIn("function showLoadError(message)", self.html)
        err_js = self.html.split("function showLoadError(message)", 1)[1].split("\n    }\n", 1)[0]
        for target in ("KPI_IDS.forEach", "'ownerRows'", "'touchRows'", "'legend'", "'pieTotal'", "hideDashboardLoader()"):
            self.assertIn(target, err_js)
        self.assertIn("escapeHtml(message)", err_js)
        self.assertIn("load().catch(", self.html)

    def test_apply_shows_loading_state(self):
        self.assertIn("function showLoadingState()", self.html)
        self.assertIn("form.addEventListener('submit', showLoadingState)", self.html)
        self.assertIn("document.querySelectorAll('form[action=\"/api/sc_overview\"]')", self.html)
        loading_js = self.html.split("function showLoadingState()", 1)[1].split("\n    }\n", 1)[0]
        self.assertIn("HSDashboardLoader.show()", loading_js)

    def test_html_path_comment_in_source(self):
        self.assertIn("owner_options = build_owner_options(db)", SC_OVERVIEW_SRC)
        handler_src = SC_OVERVIEW_SRC.split("class handler(BaseHTTPRequestHandler):", 1)[1]
        self.assertEqual(handler_src.count("build_payload("), 1)


if __name__ == "__main__":
    unittest.main()
