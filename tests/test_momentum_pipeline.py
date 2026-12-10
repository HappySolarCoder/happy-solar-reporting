# -*- coding: utf-8 -*-

from __future__ import annotations

import base64
import io
import json
import os
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
for p in (str(API), str(API / "metrics")):
    if p not in sys.path:
        sys.path.insert(0, p)

from metrics import momentum_pipeline_report as mp  # noqa: E402
import momentum_gmail  # noqa: E402
import momentum_pipeline_ingest as ingest_mod  # noqa: E402
import momentum_pipeline as page_mod  # noqa: E402
import dashboard_nav  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "momentum_pipeline_sample.xlsx"
FILENAME = "TPP - Group CA - Pipeline and Stips Report as of 12-10-2026.xlsx"


def fixture_bytes() -> bytes:
    return FIXTURE.read_bytes()


class FakeSnap:
    def __init__(self, data):
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return json.loads(json.dumps(self._data)) if self._data is not None else None


class FakeDoc:
    def __init__(self, store, coll, doc_id):
        self.store, self.coll, self.doc_id = store, coll, doc_id

    def get(self):
        self.store.reads += 1
        return FakeSnap(self.store.data.get((self.coll, self.doc_id)))

    def set(self, value):
        self.store.writes += 1
        self.store.data[(self.coll, self.doc_id)] = json.loads(json.dumps(value, default=str))


class FakeColl:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def document(self, doc_id):
        return FakeDoc(self.store, self.name, doc_id)


class FakeDb:
    def __init__(self):
        self.data, self.reads, self.writes = {}, 0, 0

    def collection(self, name):
        return FakeColl(self, name)


def no_sales(_db, _start, _end):
    return []


class ParseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = mp.parse_report(fixture_bytes(), FILENAME)

    def test_report_shape(self):
        s = self.snap
        self.assertEqual(s["report_date"], "2026-12-10")
        self.assertEqual(s["tpp_group"], "TPP - Group CA")
        self.assertEqual(len(s["projects"]), 107)
        self.assertEqual(s["total_projects"], 107)
        self.assertEqual(len(s["stips"]), 33)
        self.assertEqual(sum(1 for x in s["stips"] if x["ops_stop"]), 19)
        self.assertEqual(sum(r["count"] for r in s["summary_stages"]), 107)
        self.assertEqual(len(s["milestones"]), 8)
        self.assertEqual(len(s["cycle_times"]["stage_to_stage"]), 7)

    def test_sections_match_pipeline_summary(self):
        counts = {}
        for p in self.snap["projects"]:
            counts[(p["section"], p["ops_step"])] = counts.get((p["section"], p["ops_step"]), 0) + 1
        for row in self.snap["summary_stages"]:
            self.assertEqual(counts.get((row["section"], row["stage"])), row["count"], row)

    def test_dates_are_iso_days(self):
        p = self.snap["projects"][0]
        self.assertRegex(p["sale_date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertTrue(all(len(x["sale_date"]) == 10 for x in self.snap["projects"]))

    def test_finance_milestones_merge(self):
        self.assertTrue(any(p.get("m1_status") for p in self.snap["projects"]))

    def test_no_contact_fields_in_snapshot(self):
        text = json.dumps(self.snap).lower()
        for word in ("phone", "email", "address", "street"):
            self.assertNotIn('"' + word, text)

    def test_contact_headers_are_dropped(self):
        self.assertEqual(mp._safe_headers(["Customer Name", "Phone", "Email Address", "State"]), ["Customer Name", "", "", "State"])

    def test_not_an_xlsx_is_value_error(self):
        with self.assertRaises(ValueError):
            mp.parse_report(b"not a workbook", FILENAME)

    def test_filename_date(self):
        self.assertEqual(mp.report_date_from_filename(FILENAME), "2026-12-10")


class BusinessDayTests(unittest.TestCase):
    def test_holidays_2026(self):
        h = mp.us_holidays(2026)
        for d in ("2026-01-01", "2026-05-25", "2026-07-03", "2026-09-07", "2026-11-26", "2026-11-27", "2026-12-25"):
            self.assertIn(date.fromisoformat(d), h, d)
        self.assertNotIn(date(2026, 10, 12), h)  # Columbus Day stays a business day

    def test_report_day_is_not_counted(self):
        self.assertEqual(mp.business_days_between("2026-12-07", "2026-12-10"), 2)
        self.assertEqual(mp.business_days_between("2026-12-04", "2026-12-10"), 3)
        self.assertEqual(mp.business_days_between("2026-12-06", "2026-12-10"), 3)

    def test_thanksgiving_week(self):
        self.assertEqual(mp.business_days_between("2026-11-24", "2026-12-01"), 2)


class RuleTests(unittest.TestCase):
    def test_jeff_rule_on_fixture(self):
        snap = mp.parse_report(fixture_bytes(), FILENAME)
        rows = mp.sa_photo_overdue(snap["projects"], snap["report_date"])
        self.assertEqual([r["business_days"] for r in rows], [22, 4, 3])
        self.assertTrue(all(r["ops_step"] == "SA Pending Review" for r in rows))

    def test_jeff_rule_skips_future_cancelled_and_uploaded(self):
        base = {"project_number": "P", "customer": "A B", "rep": "R", "sale_date": "2026-11-01", "ops_step": "SA Pending Review"}
        rows = [
            {**base, "project_number": "late", "section": "Pre-Install Pipeline", "sa_date": "2026-12-01"},
            {**base, "project_number": "future", "section": "Pre-Install Pipeline", "sa_date": "2026-12-15"},
            {**base, "project_number": "uploaded", "section": "Pre-Install Pipeline", "sa_date": "2026-12-01", "sa_upload_date": "2026-12-02"},
            {**base, "project_number": "cancel", "section": "Retention / Cancelled", "sa_date": "2026-12-01"},
            {**base, "project_number": "two", "section": "Pre-Install Pipeline", "sa_date": "2026-12-07"},
        ]
        self.assertEqual([r["project_number"] for r in mp.sa_photo_overdue(rows, "2026-12-10")], ["late"])

    def test_match_tiers(self):
        p = {"customer": "Nicholas Sample", "sale_date": "2026-11-04", "project_number": "X1", "rep": "Rep A"}
        self.assertEqual(mp.match_tier({"customer": "Sample, Nicholas", "sold_date": "2026-11-04"}, p), "exact")
        self.assertEqual(mp.match_tier({"customer": "Nick Sample", "sold_date": "2026-11-05"}, p), "nickname")
        self.assertEqual(mp.match_tier({"customer": "Joan Sample", "sold_date": "2026-11-06"}, p), "household")
        self.assertIsNone(mp.match_tier({"customer": "Joan Sample", "sold_date": "2026-11-20"}, p))
        self.assertEqual(mp.match_tier({"customer": "Nicholas Sampel", "sold_date": "2026-11-04"}, p), "spelling")
        self.assertIsNone(mp.match_tier({"customer": "Nicholas Other", "sold_date": "2026-11-04"}, p))

    def test_missing_sales_window_and_possible_row(self):
        projects = [
            {"customer": "Alex Sample", "sale_date": "2026-11-02", "project_number": "A", "rep": "Rep A"},
            {"customer": "Totally Different", "sale_date": "2026-11-16", "project_number": "B", "rep": "Rep B"},
        ]
        sales = [
            {"contact_id": "c1", "customer": "Alex Sample", "sold_date": "2026-11-02", "salesperson": "Rep A"},
            {"contact_id": "c2", "customer": "Tracy Other", "sold_date": "2026-11-16", "salesperson": "Rep B"},
            {"contact_id": "c3", "customer": "New Person", "sold_date": "2026-12-08", "salesperson": "Rep A"},
            {"contact_id": "c4", "customer": "Old Person", "sold_date": "2026-08-01", "salesperson": "Rep A"},
        ]
        out = mp.match_sales_to_report(sales, projects, "2026-12-10")
        self.assertEqual(out["checked"], 3)
        self.assertEqual(out["matched"], 1)
        self.assertEqual([m["contact_id"] for m in out["missing"]], ["c2"])
        self.assertEqual(out["missing"][0]["possible_project"], "B")
        self.assertEqual([w["contact_id"] for w in out["waiting"]], ["c3"])

    def test_each_report_row_matches_once(self):
        projects = [{"customer": "Alex Sample", "sale_date": "2026-11-02", "project_number": "A", "rep": "R"}]
        sales = [
            {"contact_id": "c1", "customer": "Alex Sample", "sold_date": "2026-11-02", "salesperson": "R"},
            {"contact_id": "c2", "customer": "Alex Sample", "sold_date": "2026-11-03", "salesperson": "R"},
        ]
        out = mp.match_sales_to_report(sales, projects, "2026-12-10")
        self.assertEqual(out["matched"], 1)
        self.assertEqual(out["matched_rows"][0]["contact_id"], "c1")
        self.assertEqual(len(out["missing"]), 1)

    def test_stage_since_carries_across_daily_snapshots(self):
        prev = {"report_date": "2026-12-09", "projects": [
            {"project_number": "A", "ops_step": "SA Scheduled", "stage_since": "2026-12-01", "stage_since_basis": "snapshot"},
            {"project_number": "B", "ops_step": "SA Scheduled", "stage_since": "2026-12-01"},
        ]}
        today = [
            {"project_number": "A", "ops_step": "SA Scheduled"},
            {"project_number": "B", "ops_step": "SA Pending Review"},
            {"project_number": "C", "ops_step": "SA Scheduled", "sale_date": "2026-12-05"},
        ]
        mp.carry_stage_since(today, prev, "2026-12-10")
        self.assertEqual([p["stage_since"] for p in today], ["2026-12-01", "2026-12-10", "2026-12-05"])
        self.assertEqual(today[2]["stage_since_basis"], "milestone")

    def test_stage_since_ignores_a_newer_previous(self):
        prev = {"report_date": "2026-12-11", "projects": [{"project_number": "A", "ops_step": "X", "stage_since": "2026-12-11"}]}
        today = [{"project_number": "A", "ops_step": "X", "sale_date": "2026-12-01"}]
        mp.carry_stage_since(today, prev, "2026-12-10")
        self.assertEqual(today[0]["stage_since"], "2026-12-01")

    def test_view_counts(self):
        snap = mp.parse_report(fixture_bytes(), FILENAME)
        mp.carry_stage_since(snap["projects"], None, snap["report_date"])
        v = mp.build_view(snap)
        self.assertEqual(v["kpis"]["total_projects"], 107)
        self.assertEqual(v["kpis"]["active_projects"], 74)
        self.assertEqual(v["kpis"]["sa_photos_overdue"], 3)
        self.assertEqual(sum(r["count"] for r in v["stages"]), 107)
        self.assertEqual(sum(r["count"] for r in v["stip_types"]), 45)
        self.assertEqual(v["stages"][0]["stage"], "Permit Ok, PTI Sent Not Received")


class IngestTests(unittest.TestCase):
    NOW = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)

    def test_upsert_is_idempotent_per_report_date(self):
        db = FakeDb()
        src = {"kind": "upload", "filename": FILENAME}
        first = ingest_mod.ingest(db, fixture_bytes(), FILENAME, src, sales_loader=no_sales, now=self.NOW)
        second = ingest_mod.ingest(db, fixture_bytes(), FILENAME, src, sales_loader=no_sales, now=self.NOW)
        self.assertEqual(first["writes"], 2)
        self.assertEqual(second["writes"], 2)
        keys = sorted(db.data)
        self.assertEqual(keys, [("momentum_pipeline_snapshots_v1", "2026-12-10"), ("momentum_pipeline_v1", "latest")])
        self.assertEqual(db.data[keys[0]], db.data[keys[1]])

    def test_older_report_does_not_replace_latest(self):
        db = FakeDb()
        db.data[("momentum_pipeline_v1", "latest")] = {"report_date": "2026-12-11", "projects": []}
        out = ingest_mod.ingest(db, fixture_bytes(), FILENAME, {"kind": "upload"}, sales_loader=no_sales, now=self.NOW)
        self.assertFalse(out["latest"])
        self.assertEqual(out["writes"], 1)
        self.assertEqual(db.data[("momentum_pipeline_v1", "latest")]["report_date"], "2026-12-11")

    def test_dry_run_writes_nothing(self):
        db = FakeDb()
        out = ingest_mod.ingest(db, fixture_bytes(), FILENAME, {"kind": "upload"}, sales_loader=no_sales, dry_run=True)
        self.assertEqual(out["writes"], 0)
        self.assertEqual(db.writes, 0)
        self.assertEqual(db.reads, 1)

    def test_sales_failure_still_stores_report(self):
        def boom(*_a):
            raise RuntimeError("down")

        db = FakeDb()
        out = ingest_mod.ingest(db, fixture_bytes(), FILENAME, {"kind": "upload"}, sales_loader=boom, now=self.NOW)
        self.assertEqual(out["projects"], 107)
        self.assertEqual(db.data[("momentum_pipeline_v1", "latest")]["missing_sales"]["error"], "sales_unavailable")

    def test_missing_sales_are_stored_without_contact_info(self):
        snap = mp.parse_report(fixture_bytes(), FILENAME)
        first = snap["projects"][0]

        def loader(_db, start, end):
            self.assertEqual((start, end), ("2026-10-11", "2026-12-10"))
            return [
                {"contact_id": "c-match", "customer": first["customer"], "sold_date": first["sale_date"], "salesperson": first["rep"]},
                {"contact_id": "c-miss", "customer": "Nobody Here", "sold_date": "2026-11-20", "salesperson": "Rep Z"},
            ]

        db = FakeDb()
        ingest_mod.ingest(db, fixture_bytes(), FILENAME, {"kind": "upload"}, sales_loader=loader, now=self.NOW)
        stored = db.data[("momentum_pipeline_v1", "latest")]["missing_sales"]
        self.assertEqual([m["contact_id"] for m in stored["missing"]], ["c-miss"])
        self.assertEqual(set(stored["matched_rows"][0]), {"contact_id", "project_number", "match"})

    def test_snapshot_fits_one_firestore_doc(self):
        db = FakeDb()
        ingest_mod.ingest(db, fixture_bytes(), FILENAME, {"kind": "upload"}, sales_loader=no_sales, now=self.NOW)
        size = len(json.dumps(db.data[("momentum_pipeline_v1", "latest")]).encode("utf-8"))
        self.assertLess(size, 400_000)

    def test_poll_skips_a_message_already_ingested(self):
        db = FakeDb()
        db.data[("momentum_pipeline_v1", "latest")] = {"report_date": "2026-12-10", "source": {"message_id": "m1"}}
        fetch = lambda: {"message_id": "m1", "filename": FILENAME, "data": b"x"}
        out = ingest_mod.poll_gmail(db, fetch=fetch, sales_loader=no_sales)
        self.assertEqual(out["skipped"], "already_ingested")
        self.assertEqual(db.writes, 0)

    def test_poll_ingests_a_new_message(self):
        db = FakeDb()
        fetch = lambda: {"message_id": "m2", "filename": FILENAME, "data": fixture_bytes(), "received_ms": 1}
        out = ingest_mod.poll_gmail(db, fetch=fetch, sales_loader=no_sales)
        self.assertEqual(out["report_date"], "2026-12-10")
        self.assertEqual(db.data[("momentum_pipeline_v1", "latest")]["source"]["message_id"], "m2")

    def test_poll_without_env_reports_missing_names(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            out = ingest_mod.poll_gmail(FakeDb())
        self.assertEqual(out["error"], "missing_env")
        self.assertIn("MOMENTUM_GMAIL_REFRESH_TOKEN", out["missing"])

    def _cron_get(self, env):
        class Req(ingest_mod.handler):
            def __init__(self):
                self.path = "/api/momentum_pipeline_ingest"
                self.headers = {"Authorization": "Bearer " + "c" * 24}
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, code, message=None):
                self.status = code

            def send_header(self, *a):
                pass

            def end_headers(self):
                pass

        req = Req()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            ingest_mod, "get_db", side_effect=AssertionError("cron must not open the DB when Gmail is unset")
        ):
            req.do_GET()
        return req.status, json.loads(req.wfile.getvalue().decode("utf-8"))

    def test_cron_without_gmail_env_skips_with_200(self):
        status, body = self._cron_get({"CRON_SECRET": "c" * 24})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True, "skipped": "gmail not configured"})

    def test_cron_without_gmail_env_still_needs_cron_secret(self):
        class Req(ingest_mod.handler):
            def __init__(self):
                self.path = "/api/momentum_pipeline_ingest"
                self.headers = {}
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, code, message=None):
                self.status = code

            def send_header(self, *a):
                pass

            def end_headers(self):
                pass

        req = Req()
        with mock.patch.dict(os.environ, {"CRON_SECRET": "c" * 24}, clear=True):
            req.do_GET()
        self.assertEqual(req.status, 401)

    def test_auth(self):
        with mock.patch.dict(os.environ, {"CRON_SECRET": "c" * 24, "MOMENTUM_INGEST_SECRET": "s" * 24, "SETTINGS_PASSWORD": "pw"}, clear=False):
            self.assertTrue(ingest_mod.cron_authorized({"Authorization": "Bearer " + "c" * 24}))
            self.assertFalse(ingest_mod.cron_authorized({"Authorization": "Bearer " + "s" * 24}))
            self.assertTrue(ingest_mod.upload_authorized({"Authorization": "Bearer " + "s" * 24}))
            basic = "Basic " + base64.b64encode(b"admin:pw").decode()
            self.assertTrue(ingest_mod.upload_authorized({"Authorization": basic}))
            self.assertFalse(ingest_mod.upload_authorized({}))


class GmailTests(unittest.TestCase):
    def test_find_latest_report_is_read_only_and_picks_newest(self):
        calls = []
        xlsx = b"PK-bytes"

        def http(method, url, headers, body):
            calls.append((method, url))
            if url.startswith(momentum_gmail.TOKEN_URL):
                return {"access_token": "tok"}
            if "/messages?" in url:
                return {"messages": [{"id": "old"}, {"id": "new"}]}
            if url.endswith("/messages/old?format=full"):
                return {"internalDate": "100", "payload": {"parts": [{"filename": "TPP - Group CA - Pipeline and Stips Report as of 12-09-2026.xlsx", "body": {"attachmentId": "a-old"}}]}}
            if url.endswith("/messages/new?format=full"):
                return {"internalDate": "200", "payload": {"parts": [
                    {"filename": "logo.png", "body": {"attachmentId": "img"}},
                    {"parts": [{"filename": FILENAME, "body": {"attachmentId": "a-new"}}]},
                ]}}
            if url.endswith("/attachments/a-new"):
                return {"data": base64.urlsafe_b64encode(xlsx).decode().rstrip("=")}
            raise AssertionError(url)

        env = {"MOMENTUM_GMAIL_CLIENT_ID": "id", "MOMENTUM_GMAIL_CLIENT_SECRET": "sec", "MOMENTUM_GMAIL_REFRESH_TOKEN": "rt", "MOMENTUM_GMAIL_USER": "projectupdates@happyslr.com"}
        found = momentum_gmail.find_latest_report(http, env)
        self.assertEqual(found["message_id"], "new")
        self.assertEqual(found["data"], xlsx)
        self.assertTrue(all(m == "GET" for m, u in calls if not u.startswith(momentum_gmail.TOKEN_URL)))
        self.assertIn("projectupdates@happyslr.com", calls[1][1])

    def test_default_query(self):
        q = momentum_gmail.DEFAULT_QUERY
        self.assertIn("from:SThiesfeld@momentumsolar.com", q)
        self.assertIn('subject:"TPP CA Pipeline Report"', q)
        self.assertIn("has:attachment", q)


class PageTests(unittest.TestCase):
    def test_upload_dry_run_checkbox_defaults_on_outside_production(self):
        needle = '<input id="uploadDryRun" type="checkbox" checked />'
        off = '<input id="uploadDryRun" type="checkbox" />'
        script = 'fetch("/api/momentum_pipeline_ingest" + (dry ? "?dry_run=1" : "")'
        counts = "res.d.projects + \" projects, \" + res.d.stips + \" stips, \" + res.d.missing_sales + \" missing sales. Not saved.\""
        for env in (None, "preview", "development", ""):
            with self.subTest(env=env):
                values = {} if env is None else {"VERCEL_ENV": env}
                with mock.patch.dict(os.environ, values, clear=False):
                    if env is None:
                        os.environ.pop("VERCEL_ENV", None)
                    html = page_mod.render_momentum_pipeline_html()
                self.assertIn("Dry run (no save)", html)
                self.assertIn(needle, html)
                self.assertNotIn(off, html)
                self.assertIn(script, html)
                self.assertIn(counts, html)
                self.assertNotIn("__DRY_CHECKED__", html)
        with mock.patch.dict(os.environ, {"VERCEL_ENV": "production"}, clear=False):
            html = page_mod.render_momentum_pipeline_html()
        self.assertIn(off, html)
        self.assertNotIn(needle, html)
        self.assertIn(script, html)

    def test_html_has_no_rows_and_uses_nav(self):
        html = page_mod.render_momentum_pipeline_html()
        self.assertIn("Momentum Pipeline", html)
        self.assertIn('class="navlink active" href="/api/momentum_pipeline"', html)
        self.assertNotIn("TPP-CA-", html)
        low = html.lower()
        self.assertNotIn(" sit", low)
        self.assertNotIn("sits", low)

    def test_json_needs_identity(self):
        class Req(page_mod.handler):
            def __init__(self):
                self.path = "/api/momentum_pipeline?format=json"
                self.headers = {}
                self.wfile = io.BytesIO()
                self.status = None

            def send_response(self, code, message=None):
                self.status = code

            def send_header(self, *a):
                pass

            def end_headers(self):
                pass

        req = Req()
        with mock.patch.object(page_mod, "load_snapshot", side_effect=AssertionError("no read without auth")):
            req.do_GET()
        self.assertEqual(req.status, 401)

    def test_json_view_admin_can_upload(self):
        snap = mp.parse_report(fixture_bytes(), FILENAME)
        mp.carry_stage_since(snap["projects"], None, snap["report_date"])
        admin = type("I", (), {"role": "settings_admin"})()
        coach = type("I", (), {"role": "coach"})()
        self.assertTrue(page_mod.json_view(snap, admin)["can_upload"])
        body = page_mod.json_view(snap, coach)
        self.assertFalse(body["can_upload"])
        self.assertEqual(body["kpis"]["total_projects"], 107)
        self.assertNotIn("matched_rows", body["missing_sales"])
        self.assertEqual(page_mod.json_view(None, coach)["report_date"], "")


class NavTests(unittest.TestCase):
    def test_momentum_replaces_project_hub_in_nav(self):
        html = dashboard_nav.render_dashboard_nav("company_overview")
        self.assertIn("/api/momentum_pipeline", html)
        self.assertNotIn("/api/project_management_hub", html)
        pm = next(items for label, items in dashboard_nav.NAV_GROUPS if label == "PROJECT MANAGEMENT")
        self.assertEqual(pm[0], ("momentum_pipeline", "Momentum Pipeline", "/api/momentum_pipeline"))
        keys = next(k for label, _s, k in dashboard_nav.EMBED_MENUS if label == "Proj. Man.")
        self.assertEqual(keys[0], "momentum_pipeline")
        self.assertNotIn("project_management_hub", keys)


if __name__ == "__main__":
    unittest.main()
