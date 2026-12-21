# -*- coding: utf-8 -*-

from __future__ import annotations

import base64
import io
import json
import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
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


class FakeQuerySnap:
    def __init__(self, data, doc_id=None):
        self._data = data
        self.id = doc_id if doc_id is not None else data.get("id", "")

    def to_dict(self):
        return dict(self._data)


class FakeQuery:
    def __init__(self, store, name, field, op, values):
        assert op == "in" and len(values) <= 30, (op, len(values))
        self.store, self.name, self.field, self.values = store, name, field, list(values)
        self.selected = None

    def select(self, fields):
        self.selected = list(fields)
        return self

    def stream(self):
        self.store.queries.append((self.name, self.field, tuple(self.values)))
        out = []
        for row in self.store.rows.get(self.name, []):
            if row.get(self.field) in self.values:
                self.store.query_reads += 1
                data = {k: v for k, v in row.items() if self.selected is None or k in self.selected}
                out.append(FakeQuerySnap(data))
        return out


class FakeColl:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def document(self, doc_id):
        return FakeDoc(self.store, self.name, doc_id)

    def where(self, field, op, values):
        return FakeQuery(self.store, self.name, field, op, values)

    def stream(self):
        """Whole-collection stream. A row's "_doc_id" is the snapshot id (the
        stored doc may lack an "id" field)."""
        self.store.queries.append((self.name, None, ()))
        out = []
        for row in self.store.rows.get(self.name, []):
            self.store.query_reads += 1
            data = {k: v for k, v in row.items() if k != "_doc_id"}
            out.append(FakeQuerySnap(data, row.get("_doc_id", data.get("id", ""))))
        return out


class FakeDb:
    def __init__(self, rows=None):
        self.data, self.reads, self.writes = {}, 0, 0
        self.rows = rows or {}
        self.queries, self.query_reads = [], 0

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
        self.assertEqual([r["business_days"] for r in rows], [22])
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
        self.assertEqual(v["kpis"]["sa_photos_overdue"], 1)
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


class JeffRequests1214Tests(unittest.TestCase):
    """Jeff Salas requests of 2026-12-14 (items 1-3)."""

    # Item 1: SA photo rule at 5 business days
    def test_sa_threshold_is_five(self):
        self.assertEqual(mp.JEFF_SA_BUSINESS_DAYS, 5)

    def test_sa_boundary_four_hidden_five_shown(self):
        base = {"customer": "A B", "rep": "R", "sale_date": "2026-11-01", "ops_step": "SA Pending Review", "section": "Pre-Install Pipeline"}
        rows = [
            {**base, "project_number": "four", "sa_date": "2026-12-03"},
            {**base, "project_number": "five", "sa_date": "2026-12-02"},
        ]
        self.assertEqual(mp.business_days_between("2026-12-03", "2026-12-10"), 4)
        self.assertEqual(mp.business_days_between("2026-12-02", "2026-12-10"), 5)
        out = mp.sa_photo_overdue(rows, "2026-12-10")
        self.assertEqual([(r["project_number"], r["business_days"]) for r in out], [("five", 5)])

    def test_sa_fixture_rows_are_five_plus(self):
        snap = mp.parse_report(fixture_bytes(), FILENAME)
        loose = mp.sa_photo_overdue(snap["projects"], snap["report_date"], threshold=0)
        strict = mp.sa_photo_overdue(snap["projects"], snap["report_date"])
        self.assertEqual(strict, [r for r in loose if r["business_days"] >= 5])
        self.assertTrue(strict)

    def test_sa_html_says_five_plus(self):
        html = page_mod.render_momentum_pipeline_html()
        self.assertIn("Survey done, no photos 5+ bus. days", html)
        self.assertIn("5+ full business days", html)
        self.assertNotIn("__JEFF__", html)

    # Item 2: missing-sales dashboard exclusions
    def test_missing_sales_exclusions(self):
        import copy

        excluded = ["nGkRrR7FeQGl1GBUOrPi", "C999TfNfnC3WsbnmyZvo", "ZdPEtc2fNR1ew8pReywM", "PoarLnMtUe78JTxExQQy", "PGCOFDEvD2hsfFe0yxbZ"]
        self.assertEqual(sorted(mp.MISSING_SALES_DASHBOARD_EXCLUSIONS), sorted(excluded))
        missing = [{"contact_id": cid, "customer": "X", "sold_date": "2026-11-01", "possible_project": "TPP-1"} for cid in excluded]
        missing.append({"contact_id": "other", "customer": "Keep Me", "sold_date": "2026-11-20", "possible_project": ""})
        snap = {
            "report_date": "2026-12-11",
            "projects": [],
            "missing_sales": {
                "missing": missing,
                "missing_with_possible_row": 5,
                "matched": 3,
                "waiting": [{"contact_id": "w"}],
                "matched_rows": [{"contact_id": "m", "project_number": "P", "match": "exact"}],
            },
        }
        before = copy.deepcopy(snap)
        db = FakeDb()
        v = mp.build_view(snap)
        self.assertEqual([m["contact_id"] for m in v["missing_sales"]["missing"]], ["other"])
        self.assertEqual(v["kpis"]["missing_sales"], 1)
        self.assertEqual(v["missing_sales"]["missing_with_possible_row"], 0)
        self.assertEqual(v["missing_sales"]["excluded"], 5)
        self.assertEqual(v["missing_sales"]["matched"], 3)
        self.assertEqual(v["missing_sales"]["waiting"], [{"contact_id": "w"}])
        self.assertNotIn("matched_rows", v["missing_sales"])
        self.assertEqual(snap, before)
        self.assertEqual((db.reads, db.writes), (0, 0))

    def test_missing_sales_only_excluded_gives_empty_list(self):
        snap = {"report_date": "2026-12-11", "projects": [], "missing_sales": {"missing": [{"contact_id": "PGCOFDEvD2hsfFe0yxbZ"}]}}
        v = mp.build_view(snap)
        self.assertEqual(v["missing_sales"]["missing"], [])
        self.assertEqual(v["kpis"]["missing_sales"], 0)

    # Item 3: stips sorts, Sale date, Design Complete aging
    def test_stips_carry_sale_date_and_days_in_stage(self):
        snap = mp.parse_report(fixture_bytes(), FILENAME)
        mp.carry_stage_since(snap["projects"], None, snap["report_date"])
        by_number = {p["project_number"]: p for p in snap["projects"]}
        v = mp.build_view(snap)
        self.assertTrue(v["stips"])
        for s in v["stips"]:
            for key in ("sale_date", "stage_since", "stage_since_basis", "days_in_stage", "aging"):
                self.assertIn(key, s)
            p = by_number.get(s["project_number"])
            if p:
                self.assertEqual(s["sale_date"], p["sale_date"])
                self.assertEqual(s["stage_since"], p["stage_since"])
                self.assertEqual(s["days_in_stage"], mp._days(p["stage_since"], snap["report_date"]))
        # Aging keys off the Design Complete date column, not a stage name.
        for s in v["stips"]:
            for key in ("design_complete", "days_since_design_complete"):
                self.assertIn(key, s)

    def test_stips_html_has_sorts_and_sale_date(self):
        html = page_mod.render_momentum_pipeline_html()
        self.assertIn('<select id="stipTypeSort"', html)
        self.assertIn('<select id="stipSaleSort"', html)
        self.assertIn("Report order", html)
        self.assertIn("Newest first", html)
        self.assertIn("Oldest first", html)
        self.assertIn('<th>Rep</th><th>Sale date</th><th>Stage</th><th class="mp-num">Days in stage</th><th>Active stips</th>', html)
        self.assertIn("mp-age-yellow", html)
        self.assertIn("mp-age-red", html)
        self.assertNotIn("__AGING_", html)

    def test_days_since_design_complete(self):
        f = mp.days_since_design_complete
        self.assertIsNone(f(None, "2026-12-30"))
        self.assertIsNone(f("", "2026-12-30"))
        self.assertIsNone(f("   ", "2026-12-30"))
        self.assertIsNone(f("not a date", "2026-12-30"))
        self.assertIsNone(f("2026-13-45", "2026-12-30"))
        self.assertIsNone(f("2026-12-01", ""))
        self.assertEqual(f("2026-12-30", "2026-12-30"), 0)
        self.assertEqual(f("2026-12-22", "2026-12-30"), 8)
        self.assertEqual(f("12/22/2026", "2026-12-30"), 8)
        self.assertEqual(f("2027-01-05", "2026-12-30"), -6)

    def test_design_complete_aging_thresholds(self):
        self.assertEqual(mp.DESIGN_AGING_COLUMN, "Design Complete")
        self.assertFalse(hasattr(mp, "DESIGN_COMPLETE_AGING_STAGE"))
        f = mp.design_complete_aging
        self.assertEqual(f(None), "")
        self.assertEqual(f(-6), "")
        self.assertEqual(f(0), "")
        self.assertEqual(f(7), "")
        self.assertEqual(f(8), "yellow")
        self.assertEqual(f(21), "yellow")
        self.assertEqual(f(22), "red")
        self.assertEqual(f(400), "red")

    def test_design_complete_aging_in_view(self):
        report = "2026-12-30"
        cases = {
            # project_number: (design_complete, ops_step, expected days, expected aging)
            "BLANK": (None, "Permit Not Sent, PTI Ok", None, ""),
            "EMPTY": ("", "Permit Not Sent, PTI Ok", None, ""),
            "JUNK": ("TBD", "Permit Not Sent, PTI Ok", None, ""),
            "FUTURE": ("2027-01-04", "Permit Not Sent, PTI Ok", -5, ""),
            "D0": ("2026-12-30", "Permit Not Sent, PTI Ok", 0, ""),
            "D7": ("2026-12-23", "Permit Not Sent, PTI Ok", 7, ""),
            "D8": ("2026-12-22", "Permit Not Sent, PTI Ok", 8, "yellow"),
            "D21": ("2026-12-09", "Permit Sent Not Approved, PTI Ok", 21, "yellow"),
            "D22": ("2026-12-08", "Permit Sent Not Approved, PTI Ok", 22, "red"),
            "OLD": ("2025-06-01", "Permit Not Sent, PTI Ok", 577, "red"),
            # Independent of the ops step, including a recent stage change.
            "DNC": ("2026-11-01", "Design Not Complete", 59, "red"),
            "SA": ("2026-12-20", "SA Scheduled", 10, "yellow"),
        }
        snap = {
            "report_date": report,
            "projects": [
                {"project_number": n, "ops_step": o, "design_complete": dc, "stage_since": "2026-12-29", "sale_date": "2026-10-01"}
                for n, (dc, o, _, _) in cases.items()
            ],
            "stips": [{"project_number": n, "ops_step": o, "active_stips": ["Deed"]} for n, (_, o, _, _) in cases.items()]
            + [{"project_number": "NOPROJ", "ops_step": "", "active_stips": ["Deed"]}],
        }
        v = mp.build_view(snap)
        got = {s["project_number"]: (s["days_since_design_complete"], s["aging"]) for s in v["stips"]}
        want = {n: (d, a) for n, (_, _, d, a) in cases.items()}
        want["NOPROJ"] = (None, "")
        self.assertEqual(got, want)
        row = next(s for s in v["stips"] if s["project_number"] == "D22")
        self.assertEqual(row["design_complete"], "2026-12-08")
        self.assertEqual(row["days_in_stage"], 1)
        self.assertEqual(row["sale_date"], "2026-10-01")
        self.assertIsNone(next(s for s in v["stips"] if s["project_number"] == "EMPTY")["design_complete"])

    def test_design_complete_aging_on_sample_fixture(self):
        snap = mp.parse_report(fixture_bytes(), FILENAME)
        mp.carry_stage_since(snap["projects"], None, snap["report_date"])
        by_number = {p["project_number"]: p for p in snap["projects"]}
        v = mp.build_view(snap)
        counts = {"yellow": 0, "red": 0, "": 0}
        for s in v["stips"]:
            p = by_number.get(s["project_number"]) or {}
            dc = p.get("design_complete")
            self.assertEqual(s["design_complete"], dc or None)
            days = None
            if dc:
                days = (date.fromisoformat(snap["report_date"]) - date.fromisoformat(dc)).days
            self.assertEqual(s["days_since_design_complete"], days)
            expected = "" if days is None or days <= 7 else ("yellow" if days <= 21 else "red")
            self.assertEqual(s["aging"], expected, s["project_number"])
            counts[s["aging"]] += 1
        self.assertGreater(counts["yellow"], 0)
        self.assertGreater(counts["red"], 0)

    def test_stips_meta_describes_design_complete_date_rule(self):
        html = page_mod.render_momentum_pipeline_html()
        self.assertIn("Design Complete date more than 7 days ago: yellow; more than 21 days ago: red.", html)
        self.assertIn('"Design complete "', html)
        self.assertNotIn("days in stage, red after", html)

    def test_json_view_rules_name_design_aging_column(self):
        rules = page_mod.json_view(None, None)["rules"]
        self.assertEqual(rules["design_aging_column"], "Design Complete")
        self.assertNotIn("design_aging_stage", rules)
        self.assertEqual(rules["design_aging_yellow_after_days"], 7)
        self.assertEqual(rules["design_aging_red_after_days"], 21)

CANCELLED_BUFFALO = "adf3106e-d371-47ff-ab9e-6f7f33ecf415"
SOLD_BUFFALO = "7981f111-73f2-4593-9662-6b95d99bf51a"


def retention_db():
    return FakeDb(rows={
        "ghl_contacts_v2": [
            {"id": "c-sold", "firstName": "Bob", "lastName": "Sold", "phone": "+15550000", "email": "x@y.z",
             "customFields": [{"id": "P9oBjgbZjJdeE0OkBj9T", "value": "2026-10-01T04:00:00.000Z"}]},
            {"id": "c-open", "firstName": "Devin", "lastName": "Open", "customFields": []},
            {"id": "c-other-person", "firstName": "Zed", "lastName": "Open", "customFields": []},
        ],
        "ghl_opportunities_v2": [
            {"id": "o1", "contactId": "c-cancel", "pipelineId": "p1", "pipelineStageId": CANCELLED_BUFFALO, "status": "lost"},
            {"id": "o1d", "contactId": "c-cancel", "pipelineId": "p1", "pipelineStageId": SOLD_BUFFALO, "deleted": True},
            {"id": "o2", "contactId": "c-sold", "pipelineId": "p1", "pipelineStageId": SOLD_BUFFALO, "status": "won"},
            {"id": "o3", "contactId": "c-open", "pipelineId": "p1", "pipelineStageId": "stage-demo", "status": "open"},
        ],
        "ghl_pipelines_v2": [
            {"id": "p1", "stages": [{"id": "stage-demo", "name": "Demo-Negotiating"}, {"id": SOLD_BUFFALO, "name": "Sold"}]},
        ],
    })


def retention_snapshot():
    ret = {"section": "Retention / Cancelled", "ops_step": "Retention"}
    return {
        "report_date": "2026-12-11",
        "projects": [
            {**ret, "project_number": "R-CANCEL", "customer": "Alice Cancel", "sale_date": "2026-11-01"},
            {**ret, "project_number": "R-SOLD", "customer": "Bob Sold", "sale_date": "2026-10-02"},
            {**ret, "project_number": "R-OTHER", "customer": "Devin Open", "sale_date": "2026-09-15"},
            {**ret, "project_number": "R-NONE", "customer": "Nobody Home", "sale_date": "2026-09-01"},
            {"section": "Pre-Install Pipeline", "ops_step": "SA Scheduled", "project_number": "ACTIVE", "customer": "Bob Sold", "sale_date": "2026-10-02"},
        ],
        "missing_sales": {"missing": [], "matched_rows": [{"contact_id": "c-cancel", "project_number": "R-CANCEL", "match": "exact"}]},
    }


class RetentionCheckTests(unittest.TestCase):
    NOW = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)

    def test_cancelled_stage_ids_come_from_sales_cancellations(self):
        sold, cancelled = ingest_mod._stage_id_sets()
        self.assertIn(CANCELLED_BUFFALO, cancelled)
        self.assertIn(SOLD_BUFFALO, sold)
        self.assertEqual(len(cancelled), 4)

    def test_retention_projects_map_to_ghl_stage(self):
        db = retention_db()
        out = ingest_mod.retention_check(db, retention_snapshot(), now=self.NOW)
        rows = {r["project_number"]: r for r in out["rows"]}
        self.assertEqual(sorted(rows), ["R-CANCEL", "R-NONE", "R-OTHER", "R-SOLD"])  # ACTIVE is not Retention
        self.assertEqual((rows["R-CANCEL"]["ghl_stage"], rows["R-CANCEL"]["flag"], rows["R-CANCEL"]["contact_id"]), ("Sale Cancelled", False, "c-cancel"))
        self.assertEqual(rows["R-CANCEL"]["match"], "sale:exact")
        self.assertEqual((rows["R-SOLD"]["ghl_stage"], rows["R-SOLD"]["flag"], rows["R-SOLD"]["contact_id"]), ("Sold", True, "c-sold"))
        self.assertEqual(rows["R-SOLD"]["match"], "exact")
        self.assertEqual((rows["R-OTHER"]["ghl_stage"], rows["R-OTHER"]["flag"], rows["R-OTHER"]["contact_id"]), ("Demo-Negotiating", True, "c-open"))
        self.assertTrue(rows["R-OTHER"]["uncertain"])  # name only, no sold date
        self.assertEqual((rows["R-NONE"]["ghl_stage"], rows["R-NONE"]["flag"], rows["R-NONE"]["contact_id"]), ("not found", True, None))
        self.assertEqual(out["flagged"], 3)
        self.assertEqual(out["total"], 4)

    def test_retention_check_is_bounded_read_only_and_has_no_contact_info(self):
        db = retention_db()
        out = ingest_mod.retention_check(db, retention_snapshot(), now=self.NOW)
        self.assertEqual(db.writes, 0)
        self.assertEqual(db.reads, 0)
        # lastName: one query per 30 distinct spellings (typo candidates included);
        # opportunities and pipelines: one query each here.
        snap = retention_snapshot()
        # Every Retention project: unlinked ones for the contact path, the
        # sale:exact one (R-CANCEL) for the GHL contact tie check. One batch.
        spellings = {v for p in snap["projects"] if mp.is_retention(p)
                     for v in mp.last_name_variants(p["customer"])}
        contact_queries = [q for q in db.queries if q[0] == "ghl_contacts_v2"]
        self.assertEqual(len(contact_queries), -(-len(spellings) // 30))
        self.assertEqual(len(db.queries), len(contact_queries) + 2)
        self.assertEqual({q[0] for q in db.queries}, {"ghl_contacts_v2", "ghl_opportunities_v2", "ghl_pipelines_v2"})
        text = json.dumps(out).lower()
        for word in ("phone", "email", "address", "+1555", "x@y.z"):
            self.assertNotIn(word, text)

    def test_ingest_stores_retention_check(self):
        db = retention_db()
        loader = lambda d, s: ingest_mod.retention_check(d, s, now=self.NOW)
        out = ingest_mod.ingest(db, fixture_bytes(), FILENAME, {"kind": "upload"}, sales_loader=no_sales, retention_loader=loader, now=self.NOW)
        self.assertEqual(out["writes"], 2)
        self.assertEqual(db.writes, 2)
        self.assertEqual(sorted(db.data), [("momentum_pipeline_snapshots_v1", "2026-12-10"), ("momentum_pipeline_v1", "latest")])
        stored = db.data[("momentum_pipeline_v1", "latest")]
        retention = [p for p in stored["projects"] if p["ops_step"] == "Retention"]
        rows = stored["retention_check"]["rows"]
        self.assertEqual(sorted(r["project_number"] for r in rows), sorted(p["project_number"] for p in retention))
        self.assertEqual(len(rows), len({r["project_number"] for r in rows}))
        self.assertTrue(all(r["flag"] and r["ghl_stage"] == "not found" for r in rows))
        self.assertEqual(out["retention_flagged"], len(retention))

    def test_retention_failure_still_saves_report(self):
        def boom(*_a):
            raise RuntimeError("mirror down")

        db = FakeDb()
        out = ingest_mod.ingest(db, fixture_bytes(), FILENAME, {"kind": "upload"}, sales_loader=no_sales, retention_loader=boom, now=self.NOW)
        self.assertEqual(out["writes"], 2)
        self.assertEqual(out["projects"], 107)
        stored = db.data[("momentum_pipeline_v1", "latest")]
        self.assertEqual(stored["retention_check"], {"error": "retention_unavailable"})
        v = mp.build_view(stored)
        self.assertFalse(v["retention_check"]["available"])
        self.assertIsNone(v["kpis"]["retention_flagged"])

    def test_old_snapshot_renders_not_available(self):
        snap = mp.parse_report(fixture_bytes(), FILENAME)
        mp.carry_stage_since(snap["projects"], None, snap["report_date"])
        self.assertNotIn("retention_check", snap)
        coach = type("I", (), {"role": "coach"})()
        body = page_mod.json_view(snap, coach)
        self.assertEqual(body["retention_check"], {"available": False})
        html = page_mod.render_momentum_pipeline_html()
        self.assertIn("Retention vs GHL", html)
        self.assertIn("Retention check not available for this report.", html)

    def test_view_with_check_counts_flags(self):
        snap = retention_snapshot()
        snap["retention_check"] = ingest_mod.retention_check(retention_db(), snap, now=self.NOW)
        v = mp.build_view(snap)
        self.assertTrue(v["retention_check"]["available"])
        self.assertEqual(v["retention_check"]["total"], 4)
        self.assertEqual(v["retention_check"]["flagged"], 3)
        self.assertEqual(v["kpis"]["retention_flagged"], 3)

    def test_view_reads_stay_one(self):
        db = FakeDb()
        db.data[("momentum_pipeline_v1", "latest")] = retention_snapshot()
        with mock.patch.object(ingest_mod, "get_db", return_value=db):
            snap = page_mod.load_snapshot()
            page_mod.json_view(snap, type("I", (), {"role": "coach"})())
        self.assertEqual((db.reads, db.writes, len(db.queries)), (1, 0, 0))

    def test_no_ghl_write_calls_in_momentum_code(self):
        for path in (API / "momentum_pipeline_ingest.py", API / "momentum_pipeline.py", API / "metrics" / "momentum_pipeline_report.py"):
            src = path.read_text()
            for needle in ("leadconnectorhq", "requests.post", "requests.put", "method=\"PUT\"", "method=\"POST\"", ".delete(", "batch(", "transaction("):
                self.assertNotIn(needle, src, (path.name, needle))


class RetentionFuzzyLastNameTests(unittest.TestCase):
    """GHL lastName spelled differently from the report (apostrophe, one-letter typo)."""

    NOW = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)

    def test_variants_include_apostrophe_free_and_typo_spellings(self):
        oc = mp.last_name_variants("Gannon O'Connor")
        self.assertIn("O'Connor", oc)
        self.assertIn("Oconnor", oc)
        self.assertIn("OConnor", oc)
        self.assertIn("oconnor", oc)
        dz = mp.last_name_variants("Kevin Dzimian")
        self.assertIn("Dzimian", dz)
        self.assertIn("Dzimiam", dz)
        self.assertIn("Dzimain", dz)  # transposition
        self.assertIn("Dzimin", dz)   # deletion
        self.assertEqual(mp.last_name_variants("Mary Smith-Jones")[:1], ["Smith-Jones"])
        self.assertIn("Jones", mp.last_name_variants("Mary Smith-Jones"))

    def test_variant_list_is_bounded(self):
        for name in ("Ann Christopherson", "Bartholomew Vanderwoodsenberg", "Gannon O'Connor", "Kevin Dzimian", "Mary Smith-Jones"):
            v = mp.last_name_variants(name)
            self.assertEqual(len(v), len(set(v)))
            self.assertLessEqual(len(v), 45, name)
        self.assertEqual(mp.last_name_variants("Li Wu"), ["Wu", "wu", "WU"])  # too short for typo spellings

    def test_spelling_tier_matches_typo_and_apostrophe(self):
        hit = mp.best_contact_match({"customer": "Kevin Dzimian", "sale_date": "2026-08-11"},
                                    [{"id": "c1", "customer": "Kevin Dzimiam", "sold_date": "2026-08-11"}])
        self.assertEqual(hit, ("c1", "spelling", False))
        # name_key drops the apostrophe, so O'Connor and Oconnor are the same last name.
        hit = mp.best_contact_match({"customer": "Gannon O'Connor", "sale_date": "2026-08-11"},
                                    [{"id": "c2", "customer": "Gannon Oconnor", "sold_date": "2026-08-14"}])
        self.assertEqual(hit, ("c2", "exact", False))

    def test_wrong_person_never_matches(self):
        p = {"customer": "Kevin Dzimian", "sale_date": "2026-08-11"}
        best = mp.best_contact_match
        self.assertIsNone(best(p, [{"id": "x", "customer": "Karen Dzimiam", "sold_date": "2026-08-11"}]))
        self.assertIsNone(best(p, [{"id": "x", "customer": "Kevin Dzimiam", "sold_date": "2026-09-10"}]))  # 30 days
        self.assertIsNone(best(p, [{"id": "x", "customer": "Kevin Dzimiam", "sold_date": "2026-08-19"}]))  # 8 days
        self.assertIsNone(best(p, [{"id": "x", "customer": "Kevin Zimmer", "sold_date": "2026-08-11"}]))
        oc = {"customer": "Gannon O'Connor", "sale_date": "2026-08-11"}
        self.assertIsNone(best(oc, [{"id": "x", "customer": "Gannon Connors", "sold_date": "2026-10-01"}]))
        self.assertIsNone(best(oc, [{"id": "x", "customer": "Gina Oconnor", "sold_date": "2026-09-30"}]))

    def test_name_only_needs_exact_last_name(self):
        p = {"customer": "Kevin Dzimian", "sale_date": "2026-08-11"}
        self.assertIsNone(mp.best_contact_match(p, [{"id": "x", "customer": "Kevin Dzimiam", "sold_date": None}]))
        self.assertEqual(mp.best_contact_match(p, [{"id": "y", "customer": "Kevin Dzimian", "sold_date": None}]), ("y", "name_only", False))
        oc = {"customer": "Gannon O'Connor", "sale_date": "2026-08-11"}
        self.assertEqual(mp.best_contact_match(oc, [{"id": "z", "customer": "Gannon Oconnor", "sold_date": None}]), ("z", "name_only", False))

    def test_retention_check_finds_contacts_with_ghl_spelling(self):
        sold = lambda day: [{"id": "P9oBjgbZjJdeE0OkBj9T", "value": f"{day}T04:00:00.000Z"}]
        db = FakeDb(rows={
            "ghl_contacts_v2": [
                {"id": "c-oc", "firstName": "Gannon", "lastName": "Oconnor", "customFields": sold("2026-08-20")},
                {"id": "c-dz", "firstName": "Kevin", "lastName": "Dzimiam", "customFields": sold("2026-08-11")},
                # Fetched by a typo spelling but a different person: must not link.
                {"id": "c-wrong", "firstName": "Karen", "lastName": "Dzimiam", "customFields": sold("2026-08-11")},
                # Fetched by a typo spelling, no Sold Date: name_only needs the exact last name.
                {"id": "c-open", "firstName": "Kevin", "lastName": "Dzimain", "customFields": []},
            ],
            "ghl_opportunities_v2": [
                {"id": "o-oc", "contactId": "c-oc", "pipelineId": "p1", "pipelineStageId": SOLD_BUFFALO, "status": "won"},
                {"id": "o-dz", "contactId": "c-dz", "pipelineId": "p1", "pipelineStageId": "stage-demo", "status": "open"},
                {"id": "o-w", "contactId": "c-wrong", "pipelineId": "p1", "pipelineStageId": CANCELLED_BUFFALO, "status": "lost"},
                {"id": "o-op", "contactId": "c-open", "pipelineId": "p1", "pipelineStageId": CANCELLED_BUFFALO, "status": "lost"},
            ],
            "ghl_pipelines_v2": [
                {"id": "p1", "stages": [{"id": "stage-demo", "name": "Demo-Negotiating"}, {"id": SOLD_BUFFALO, "name": "Sold"}]},
            ],
        })
        ret = {"section": "Retention / Cancelled", "ops_step": "Retention"}
        snap = {
            "report_date": "2026-12-11",
            "projects": [
                {**ret, "project_number": "R-OC", "customer": "Gannon O'Connor", "sale_date": "2026-08-18"},
                {**ret, "project_number": "R-DZ", "customer": "Kevin Dzimian", "sale_date": "2026-08-11"},
            ],
            "missing_sales": {"missing": [], "matched_rows": []},
        }
        out = ingest_mod.retention_check(db, snap, now=self.NOW)
        rows = {r["project_number"]: r for r in out["rows"]}
        self.assertEqual((rows["R-OC"]["contact_id"], rows["R-OC"]["ghl_stage"], rows["R-OC"]["flag"], rows["R-OC"]["match"]),
                         ("c-oc", "Sold", True, "exact"))
        self.assertEqual((rows["R-DZ"]["contact_id"], rows["R-DZ"]["ghl_stage"], rows["R-DZ"]["flag"], rows["R-DZ"]["match"]),
                         ("c-dz", "Demo-Negotiating", True, "spelling"))
        self.assertTrue(rows["R-DZ"]["uncertain"])
        self.assertNotIn("not found", {r["ghl_stage"] for r in out["rows"]})
        self.assertEqual((out["total"], out["flagged"]), (2, 2))
        self.assertEqual((db.writes, db.reads), (0, 0))
        # The fake only returns contacts whose lastName was in a query; both GHL spellings were asked for.
        asked = {v for name, field, values in db.queries if name == "ghl_contacts_v2" for v in values}
        self.assertTrue({"Oconnor", "Dzimiam"} <= asked)


def _sold_cf(day):
    return [{"id": "P9oBjgbZjJdeE0OkBj9T", "value": f"{day}T04:00:00.000Z"}] if day else []


def one_link_check(project_customer, sale_date, contacts, stage_id=CANCELLED_BUFFALO, matched_rows=None, pipelines=None):
    """Run retention_check for one Retention project against the given
    contacts [(id, first, last, sold_day)], each with one opp in stage_id."""
    db = FakeDb(rows={
        "ghl_contacts_v2": [{"id": cid, "firstName": f, "lastName": l, "customFields": _sold_cf(d)} for cid, f, l, d in contacts],
        "ghl_opportunities_v2": [{"id": "o-" + cid, "contactId": cid, "pipelineId": "p1", "pipelineStageId": stage_id, "status": "open"}
                                 for cid, *_rest in contacts],
        "ghl_pipelines_v2": pipelines if pipelines is not None else [
            {"id": "p1", "stages": [{"id": "stage-demo", "name": "Demo-Negotiating"}, {"id": SOLD_BUFFALO, "name": "Sold"}]},
        ],
    })
    snap = {
        "report_date": "2026-12-11",
        "projects": [{"section": "Retention / Cancelled", "ops_step": "Retention", "project_number": "R-1",
                      "customer": project_customer, "sale_date": sale_date}],
        "missing_sales": {"missing": [], "matched_rows": matched_rows or []},
    }
    out = ingest_mod.retention_check(db, snap, now=datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc))
    return out, out["rows"][0], db


class RetentionReliableLinkTests(unittest.TestCase):
    """A Sale Cancelled stage clears the red flag only on a reliable link."""

    def assertUnconfirmed(self, row, cid, match):
        self.assertEqual((row["contact_id"], row["match"], row["ghl_stage"]), (cid, match, "Sale Cancelled"))
        self.assertTrue(row["flag"])
        self.assertTrue(row["unconfirmed"])
        self.assertTrue(row["uncertain"])
        self.assertIn("check match", row["note"])

    def test_spelling_with_different_first_name_stays_flagged(self):
        out, row, _db = one_link_check("Mary Dzimian", "2026-08-11", [("c-mark", "Mark", "Dzimiam", "2026-08-11")])
        self.assertUnconfirmed(row, "c-mark", "spelling")
        self.assertEqual((out["flagged"], out["unconfirmed"]), (1, 1))

    def test_spelling_with_length_differing_last_name_stays_flagged(self):
        _out, row, _db = one_link_check("Kevin O'Connor", "2026-08-11", [("c-kc", "Kevin", "Connor", "2026-08-12")])
        self.assertUnconfirmed(row, "c-kc", "spelling")

    def test_household_stays_flagged(self):
        _out, row, _db = one_link_check("John Smith", "2026-08-11", [("c-jane", "Jane", "Smith", "2026-08-11")])
        self.assertUnconfirmed(row, "c-jane", "household")

    def test_nickname_stays_flagged_with_check_badge(self):
        self.assertIn("nickname", mp.RETENTION_UNCERTAIN_TIERS)
        _out, row, _db = one_link_check("Dan Smith", "2026-08-11", [("c-dani", "Danielle", "Smith", "2026-08-20")])
        self.assertUnconfirmed(row, "c-dani", "nickname")

    def test_apostrophe_exact_still_clears(self):
        out, row, _db = one_link_check("Gannon O'Connor", "2026-08-18", [("c-oc", "Gannon", "Oconnor", "2026-08-20")])
        self.assertEqual((row["contact_id"], row["match"], row["ghl_stage"], row["flag"], row["unconfirmed"]),
                         ("c-oc", "exact", "Sale Cancelled", False, False))
        self.assertFalse(row["uncertain"])
        self.assertNotIn("note", row)
        self.assertEqual((out["flagged"], out["unconfirmed"]), (0, 0))

    def test_strict_spelling_clears_with_check_badge(self):
        _out, row, _db = one_link_check("Kevin Dzimian", "2026-08-11", [("c-dz", "Kevin", "Dzimiam", "2026-08-15")])
        self.assertEqual((row["contact_id"], row["match"], row["flag"], row["unconfirmed"]), ("c-dz", "spelling", False, False))
        self.assertTrue(row["uncertain"])

    def test_strict_spelling_rule(self):
        f = mp.strict_spelling_match
        self.assertTrue(f("Kevin Dzimian", "2026-08-11", "Kevin Dzimiam", "2026-08-18"))
        self.assertTrue(f("Kevin Dzimian", "2026-08-11", "Kevin Dzimain", "2026-08-11"))  # transposition
        self.assertFalse(f("Kevin Dzimian", "2026-08-11", "Kevin Dzimiam", "2026-08-19"))  # 8 days
        self.assertFalse(f("Mary Dzimian", "2026-08-11", "Mark Dzimiam", "2026-08-11"))
        self.assertFalse(f("Kevin O'Connor", "2026-08-11", "Kevin Connor", "2026-08-11"))
        self.assertFalse(f("Kevin Dzimian", "2026-08-11", "Kevin Dzmiaim", "2026-08-11"))  # two edits
        self.assertFalse(f("Kevin Dzimian", None, "Kevin Dzimiam", "2026-08-11"))

    def test_ambiguous_exact_tie_stays_flagged(self):
        _out, row, _db = one_link_check("Ann Lee", "2026-08-11", [("c-a", "Ann", "Lee", "2026-08-11"), ("c-b", "Ann", "Lee", "2026-08-12")])
        self.assertEqual(row["match"], "exact (ambiguous)")
        self.assertTrue(row["flag"])
        self.assertTrue(row["unconfirmed"])
        self.assertTrue(row["uncertain"])

    def test_sold_still_flags_on_reliable_link(self):
        _out, row, _db = one_link_check("Gannon O'Connor", "2026-08-18", [("c-oc", "Gannon", "Oconnor", "2026-08-20")], stage_id=SOLD_BUFFALO)
        self.assertEqual((row["ghl_stage"], row["flag"], row["unconfirmed"]), ("Sold", True, False))

    def test_sale_linked_rows(self):
        cancelled = [("c-s", "Zed", "Unrelated", None)]
        # Slim matched_rows have no sale-side name: only exact is reliable.
        _o, row, _db = one_link_check("Kevin Dzimian", "2026-08-11", cancelled, matched_rows=[{"contact_id": "c-s", "project_number": "R-1", "match": "spelling"}])
        self.assertEqual((row["match"], row["flag"], row["unconfirmed"]), ("sale:spelling", True, True))
        _o, row, _db = one_link_check("Kevin Dzimian", "2026-08-11", cancelled, matched_rows=[{"contact_id": "c-s", "project_number": "R-1", "match": "nickname"}])
        self.assertEqual((row["flag"], row["unconfirmed"], row["uncertain"]), (True, True, True))
        _o, row, _db = one_link_check("Kevin Dzimian", "2026-08-11", cancelled, matched_rows=[{"contact_id": "c-s", "project_number": "R-1", "match": "exact"}])
        self.assertEqual((row["match"], row["flag"], row["unconfirmed"]), ("sale:exact", False, False))
        # With the sale-side name and date, a strict spelling match is reliable.
        full = [{"contact_id": "c-s", "project_number": "R-1", "match": "spelling", "customer": "Kevin Dzimiam", "sold_date": "2026-08-12"}]
        _o, row, _db = one_link_check("Kevin Dzimian", "2026-08-11", cancelled, matched_rows=full)
        self.assertEqual((row["flag"], row["unconfirmed"], row["uncertain"]), (False, False, True))

    def _sales_link_check(self, sales):
        """match_sales_to_report -> _slim_missing -> retention_check for one
        Retention project "John Smith" sold 2026-11-02; each sale contact's
        opp sits in Sale Cancelled."""
        project = {"section": "Retention / Cancelled", "ops_step": "Retention", "project_number": "R-1",
                   "customer": "John Smith", "sale_date": "2026-11-02", "rep": "R"}
        slim = ingest_mod._slim_missing(mp.match_sales_to_report(sales, [project], "2026-12-10"))
        cids = sorted({s["contact_id"] for s in sales})
        db = FakeDb(rows={
            "ghl_contacts_v2": [],
            "ghl_opportunities_v2": [{"id": "o-" + c, "contactId": c, "pipelineId": "p1", "pipelineStageId": CANCELLED_BUFFALO, "status": "lost"} for c in cids],
            "ghl_pipelines_v2": [],
        })
        out = ingest_mod.retention_check(db, {"report_date": "2026-12-10", "projects": [project], "missing_sales": slim},
                                         now=datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc))
        return slim, out["rows"][0]

    def test_sales_list_same_name_tie_stays_flagged(self):
        sales = [
            {"contact_id": "c-near", "customer": "John Smith", "sold_date": "2026-11-03", "salesperson": "R"},
            {"contact_id": "c-far", "customer": "John Smith", "sold_date": "2026-11-30", "salesperson": "R"},
        ]
        slim, row = self._sales_link_check(sales)
        self.assertEqual(slim["matched_rows"], [{"contact_id": "c-near", "project_number": "R-1", "match": "exact", "ambiguous": True}])
        self.assertEqual([m["contact_id"] for m in slim["missing"]], ["c-far"])  # missing list unchanged
        self.assertEqual((row["contact_id"], row["match"], row["ghl_stage"]), ("c-near", "sale:exact (ambiguous)", "Sale Cancelled"))
        self.assertTrue(row["flag"])
        self.assertTrue(row["unconfirmed"])
        self.assertTrue(row["uncertain"])
        self.assertIn("check match", row["note"])

    def test_sales_list_single_exact_still_clears(self):
        slim, row = self._sales_link_check([{"contact_id": "c-1", "customer": "John Smith", "sold_date": "2026-11-03", "salesperson": "R"}])
        self.assertNotIn("ambiguous", slim["matched_rows"][0])
        self.assertEqual((row["match"], row["flag"], row["unconfirmed"], row["uncertain"]), ("sale:exact", False, False, False))

    def test_sales_list_duplicate_rows_one_contact_is_not_a_tie(self):
        sales = [
            {"contact_id": "c-1", "customer": "John Smith", "sold_date": "2026-11-03", "salesperson": "R"},
            {"contact_id": "c-1", "customer": "John Smith", "sold_date": "2026-11-05", "salesperson": "R"},
        ]
        _slim, row = self._sales_link_check(sales)
        self.assertEqual((row["match"], row["flag"], row["unconfirmed"]), ("sale:exact", False, False))

    def test_sales_list_worse_tier_contact_is_not_a_tie(self):
        # A nickname-tier (Jon) sale does not tie an exact (John) link.
        sales = [
            {"contact_id": "c-1", "customer": "John Smith", "sold_date": "2026-11-03", "salesperson": "R"},
            {"contact_id": "c-2", "customer": "Johnny Smith", "sold_date": "2026-11-02", "salesperson": "R"},
        ]
        _slim, row = self._sales_link_check(sales)
        self.assertEqual((row["contact_id"], row["match"], row["flag"]), ("c-1", "sale:exact", False))

    def _windowed_sales_link_check(self, all_sales, contacts=None, project_sale_date="2026-10-20"):
        """Real path for report 2026-12-10: the loader only returns sales sold
        from 2026-10-11 (report date - MISSING_SALE_LOOKBACK_DAYS) to the
        report date; then match_sales_to_report -> _slim_missing ->
        retention_check. ghl_contacts_v2 holds every sold contact (also the
        ones outside the loaded range). Every opp is Sale Cancelled."""
        report = "2026-12-10"
        start = (date.fromisoformat(report) - timedelta(days=mp.MISSING_SALE_LOOKBACK_DAYS)).isoformat()
        self.assertEqual(start, "2026-10-11")
        loaded = [s for s in all_sales if start <= s["sold_date"] <= report]
        project = {"section": "Retention / Cancelled", "ops_step": "Retention", "project_number": "R-1",
                   "customer": "John Smith", "sale_date": project_sale_date, "rep": "R"}
        slim = ingest_mod._slim_missing(mp.match_sales_to_report(loaded, [project], report))
        if contacts is None:
            contacts = [{"id": s["contact_id"], "firstName": s["customer"].split()[0], "lastName": s["customer"].split()[-1],
                         "customFields": _sold_cf(s["sold_date"])} for s in all_sales]
        cids = sorted({c["id"] for c in contacts} | {s["contact_id"] for s in all_sales})
        db = FakeDb(rows={
            "ghl_contacts_v2": contacts,
            "ghl_opportunities_v2": [{"id": "o-" + c, "contactId": c, "pipelineId": "p1", "pipelineStageId": CANCELLED_BUFFALO, "status": "lost"} for c in cids],
            "ghl_pipelines_v2": [],
        })
        out = ingest_mod.retention_check(db, {"report_date": report, "projects": [project], "missing_sales": slim},
                                         now=datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc))
        return slim, out["rows"][0], db

    def assertTiedRed(self, slim, row):
        # The loaded window alone sees one contact: the sales-side flag is not set.
        self.assertEqual(slim["matched_rows"], [{"contact_id": "c-a", "project_number": "R-1", "match": "exact"}])
        self.assertEqual((row["contact_id"], row["match"], row["ghl_stage"]), ("c-a", "sale:exact (ambiguous)", "Sale Cancelled"))
        self.assertTrue(row["flag"])
        self.assertTrue(row["unconfirmed"])
        self.assertTrue(row["uncertain"])
        self.assertIn("check match", row["note"])

    def test_same_name_contact_sold_before_loaded_range_stays_red(self):
        sales = [
            {"contact_id": "c-a", "customer": "John Smith", "sold_date": "2026-10-20", "salesperson": "R"},
            {"contact_id": "c-b", "customer": "John Smith", "sold_date": "2026-10-05", "salesperson": "R"},  # not loaded
        ]
        slim, row, db = self._windowed_sales_link_check(sales)
        self.assertTiedRed(slim, row)
        self.assertEqual(len([q for q in db.queries if q[0] == "ghl_contacts_v2"]), 1)

    def test_same_name_contact_sold_after_report_date_stays_red(self):
        # Project sold 2026-11-20 (in the loaded range, 14 business days before the report);
        # B sold 2026-12-12, after the report date, so the loader never returns it.
        sales = [
            {"contact_id": "c-a", "customer": "John Smith", "sold_date": "2026-11-20", "salesperson": "R"},
            {"contact_id": "c-b", "customer": "John Smith", "sold_date": "2026-12-12", "salesperson": "R"},
        ]
        slim, row, _db = self._windowed_sales_link_check(sales, project_sale_date="2026-11-20")
        self.assertTiedRed(slim, row)

    def test_same_name_contact_without_sold_date_stays_red(self):
        contacts = [
            {"id": "c-a", "firstName": "John", "lastName": "Smith", "customFields": _sold_cf("2026-10-20")},
            {"id": "c-b", "firstName": "John", "lastName": "Smith", "customFields": []},
        ]
        slim, row, _db = self._windowed_sales_link_check(
            [{"contact_id": "c-a", "customer": "John Smith", "sold_date": "2026-10-20", "salesperson": "R"}], contacts=contacts)
        self.assertTiedRed(slim, row)

    def test_single_same_name_contact_in_ghl_still_clears(self):
        sales = [{"contact_id": "c-a", "customer": "John Smith", "sold_date": "2026-10-20", "salesperson": "R"}]
        contacts = [
            {"id": "c-a", "firstName": "John", "lastName": "Smith", "customFields": _sold_cf("2026-10-20")},
            # Other Smiths that cannot be this customer at the exact tier.
            {"id": "c-jane", "firstName": "Jane", "lastName": "Smith", "customFields": _sold_cf("2026-10-30")},
            {"id": "c-old", "firstName": "John", "lastName": "Smith", "customFields": _sold_cf("2025-01-10")},
            {"id": "c-lead", "firstName": "Mary", "lastName": "Smith", "customFields": []},
        ]
        slim, row, _db = self._windowed_sales_link_check(sales, contacts=contacts)
        self.assertEqual((row["contact_id"], row["match"], row["flag"], row["unconfirmed"], row["uncertain"]),
                         ("c-a", "sale:exact", False, False, False))
        self.assertNotIn("note", row)

    def test_tie_check_lookup_failure_never_clears(self):
        class Boom(FakeDb):
            def collection(self, name):
                if name == "ghl_contacts_v2":
                    raise RuntimeError("mirror down")
                return super().collection(name)

        snap = {"report_date": "2026-12-10",
                "projects": [{"section": "Retention / Cancelled", "ops_step": "Retention", "project_number": "R-1",
                              "customer": "John Smith", "sale_date": "2026-10-20"}],
                "missing_sales": {"missing": [], "matched_rows": [{"contact_id": "c-a", "project_number": "R-1", "match": "exact"}]}}
        with self.assertRaises(RuntimeError):
            ingest_mod.retention_check(Boom(), snap)
        db = Boom()
        loader = lambda d, s: ingest_mod.retention_check(d, s, now=datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc))
        ingest_mod.ingest(db, fixture_bytes(), FILENAME, {"kind": "upload"}, sales_loader=no_sales, retention_loader=loader)
        self.assertEqual(db.data[("momentum_pipeline_v1", "latest")]["retention_check"], {"error": "retention_unavailable"})

    def test_contact_ties_link_compares_ids_as_strings(self):
        p = {"customer": "John Smith", "sale_date": "2026-10-20"}
        same = [{"id": "123", "customer": "John Smith", "sold_date": "2026-10-20"}]
        self.assertFalse(mp.contact_ties_link(p, same, 123, "exact"))
        self.assertTrue(mp.contact_ties_link(p, same, "999", "exact"))
        # A worse tier than the link does not tie.
        self.assertFalse(mp.contact_ties_link(p, [{"id": "x", "customer": "Johnny Smith", "sold_date": "2026-10-20"}], "a", "exact"))

    def test_links_without_reliable_field_are_conservative(self):
        projects = [{"ops_step": "Retention", "project_number": n, "customer": "A B"} for n in ("E", "S", "SE")]
        links = {"E": {"contact_id": "c", "match": "exact"}, "S": {"contact_id": "c", "match": "spelling"},
                 "SE": {"contact_id": "c", "match": "sale:exact"}}
        opps = {"c": [{"pipelineStageId": CANCELLED_BUFFALO}]}
        out = mp.build_retention_check(projects, links, opps, {}, [SOLD_BUFFALO], [CANCELLED_BUFFALO])
        flags = {r["project_number"]: r["flag"] for r in out["rows"]}
        self.assertEqual(flags, {"E": False, "S": True, "SE": False})

    def test_view_counts_and_note(self):
        snap = retention_snapshot()
        snap["retention_check"] = mp.build_retention_check(
            [{"ops_step": "Retention", "project_number": n, "customer": c} for n, c in (("OK", "A B"), ("WRONG", "<b>X</b> Y"), ("SOLD", "C D"))],
            {"OK": {"contact_id": "c1", "match": "exact", "reliable": True},
             "WRONG": {"contact_id": "c2", "match": "household", "uncertain": True, "reliable": False},
             "SOLD": {"contact_id": "c3", "match": "exact", "reliable": True}},
            {"c1": [{"pipelineStageId": CANCELLED_BUFFALO}], "c2": [{"pipelineStageId": CANCELLED_BUFFALO}],
             "c3": [{"pipelineStageId": SOLD_BUFFALO}]},
            {}, [SOLD_BUFFALO], [CANCELLED_BUFFALO])
        stored = json.loads(json.dumps(snap["retention_check"]))
        self.assertEqual((stored["total"], stored["flagged"], stored["unconfirmed"]), (3, 2, 1))
        v = mp.build_view(snap)
        rc = v["retention_check"]
        self.assertEqual((rc["total"], rc["flagged"], rc["uncertain"], rc["unconfirmed"]), (3, 2, 1, 1))
        self.assertEqual(v["kpis"]["retention_flagged"], 2)
        wrong = next(r for r in rc["rows"] if r["project_number"] == "WRONG")
        self.assertTrue(wrong["flag"])
        self.assertEqual(wrong["ghl_stage_found"], "Sale Cancelled")
        self.assertTrue(wrong["ghl_stage"].startswith("Sale Cancelled ("))
        self.assertIn("check match", wrong["ghl_stage"])
        self.assertIn("check match", wrong["match"])
        self.assertEqual(snap["retention_check"], stored)  # view does not change the stored block
        ok = next(r for r in rc["rows"] if r["project_number"] == "OK")
        self.assertEqual((ok["ghl_stage"], ok["flag"]), ("Sale Cancelled", False))

    def test_html_shows_note_escaped(self):
        html = page_mod.render_momentum_pipeline_html()
        # The note travels in ghl_stage / match, both rendered through esc();
        # unconfirmed rows are flag True, so the row gets mp-flag (red) and the check badge.
        self.assertIn("td(esc(r.ghl_stage) + esc(stages))", html)
        self.assertIn("td(esc(dash(r.match)) + (r.uncertain ? ' <span class=\"mp-check\">check</span>' : \"\"))", html)
        self.assertIn("(r.flag ? ' class=\"mp-flag\"' : \"\")", html)
        self.assertIn("&amp;", html[html.index("function esc("):html.index("function esc(") + 400])
        # Unconfirmed GHL matches get their own red flag label and a meta sentence.
        self.assertIn('(r.unconfirmed ? "Unconfirmed match" : "Not cancelled")', html)
        self.assertIn('<span class="mp-redflag">', html)
        self.assertIn('(rc.unconfirmed ? " " + rc.unconfirmed + " are kept red because the GHL match is not reliable." : "")', html)

    def test_pipeline_stage_names_stream_with_snap_id(self):
        # Pipeline doc without an "id" field: snap.id is used.
        pipelines = [{"_doc_id": "p1", "stages": [{"id": "stage-demo", "name": "Demo-Negotiating"}]},
                     {"_doc_id": "p-other", "stages": [{"id": "stage-demo", "name": "Wrong Pipeline"}]}]
        _out, row, db = one_link_check("Gannon O'Connor", "2026-08-18", [("c-oc", "Gannon", "Oconnor", "2026-08-20")],
                                       stage_id="stage-demo", pipelines=pipelines)
        self.assertEqual((row["ghl_stage"], row["flag"]), ("Demo-Negotiating", True))
        self.assertIn(("ghl_pipelines_v2", None, ()), db.queries)
        self.assertEqual((db.reads, db.writes), (0, 0))


class LastNameVariantExtraTests(unittest.TestCase):
    def test_multi_word_last_name_tails(self):
        v = mp.last_name_variants("Maria De La Cruz")
        for want in ("Cruz", "De La Cruz", "de la cruz", "DE LA CRUZ", "La Cruz", "la cruz"):
            self.assertIn(want, v)
        self.assertEqual(len(v), len(set(v)))
        self.assertLessEqual(len(v), mp.LAST_NAME_MAX_VARIANTS)
        self.assertIn("De La Cruz", mp.last_name_variants("De La Cruz, Maria"))

    def test_mc_mac_case_variants(self):
        self.assertIn("McDonald", mp.last_name_variants("JOHN MCDONALD"))
        self.assertIn("MacDonald", mp.last_name_variants("john macdonald"))
        self.assertNotIn("MacDonald", mp.last_name_variants("JOHN MCDONALD"))  # same prefix only
        self.assertNotIn("McX", mp.last_name_variants("Al Mcx"))

    def test_variants_bounded_for_long_names(self):
        for name in ("Maria Del Carmen De La Cruz Gonzalez", "Bartholomew Vanderwoodsenberg", "Ann McWilliamson-Christopherson"):
            v = mp.last_name_variants(name)
            self.assertEqual(len(v), len(set(v)))
            self.assertLessEqual(len(v), 45, name)

    def test_retention_check_finds_mixed_case_and_tail_spellings(self):
        _o, row, _db = one_link_check("JOHN MCDONALD", "2026-08-11", [("c-mc", "John", "McDonald", "2026-08-11")])
        self.assertEqual((row["contact_id"], row["match"], row["flag"]), ("c-mc", "exact", False))
        _o, row, _db = one_link_check("Maria De La Cruz", "2026-08-11", [("c-dlc", "Maria", "De La Cruz", "2026-08-11")])
        self.assertEqual((row["contact_id"], row["match"], row["flag"]), ("c-dlc", "exact", False))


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
