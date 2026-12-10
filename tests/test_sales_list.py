# -*- coding: utf-8 -*-

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
METRICS = API / "metrics"
for path in (str(API), str(METRICS)):
    if path not in sys.path:
        sys.path.append(path)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sales = load_module("sales", METRICS / "sales.py")
essential = load_module("essential_sales", METRICS / "essential_sales.py")
sales_list = load_module("sales_list", METRICS / "sales_list.py")
notes_handler = load_module("sales_list_notes", METRICS / "sales_list_notes.py")
welcome_handler = load_module(
    "sales_list_welcome_calls", METRICS / "sales_list_welcome_calls.py"
)
nav = load_module("dashboard_nav_sales_list", API / "dashboard_nav.py")
page = load_module("sales_list_page", API / "sales_list.py")
index = load_module("hs_index_sales_list", API / "index.py")


class FakeSnap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return None if self._data is None else dict(self._data)


class FakeDoc:
    def __init__(self, store, doc_id):
        self.id = doc_id
        self._store = store

    def get(self):
        return FakeSnap(self.id, self._store.get(self.id))

    def set(self, data, merge=True):
        current = dict(self._store.get(self.id) or {})
        incoming = dict(data)
        if merge:
            current.update(incoming)
            self._store[self.id] = current
        else:
            self._store[self.id] = incoming


class FakeCollection:
    def __init__(self, store):
        self._store = store

    def document(self, doc_id):
        return FakeDoc(self._store, doc_id)


class FakeDb:
    def __init__(self, notes=None):
        self.notes = notes if notes is not None else {}

    def collection(self, name):
        if name != "sales_list_notes_v1":
            raise AssertionError(f"unexpected collection {name}")
        return FakeCollection(self.notes)

    def get_all(self, refs):
        return [ref.get() for ref in refs]


def sample_rows():
    return [
        {
            "contactId": "c-ess",
            "submissionDate": "2026-08-01",
            "client": "Essential Client",
            "salesperson": "Alex Rivera",
            "installer": "Essential",
            "email": "ess@example.com",
            "phone": "+15855550101",
            "address": "Rochester, New York 14606",
            "notes": "GHL appointment note",
        },
        {
            "contactId": "c-mom",
            "submissionDate": "2026-08-02",
            "client": "Momentum Client",
            "salesperson": "Alex Rivera",
            "installer": "Momentum Solar",
            "email": "mom@example.com",
            "phone": "716-555-0102",
            "address": "Buffalo, New York 14221",
            "notes": "",
        },
        {
            "contactId": "c-roc",
            "submissionDate": "2026-08-03",
            "client": "Roc Client",
            "salesperson": "Pat Lee",
            "installer": "3rd Roc",
            "email": "",
            "phone": "5855550103",
            "address": "Henrietta, NY 14467",
            "notes": "",
        },
        {
            "contactId": "c-other",
            "submissionDate": "2026-08-04",
            "client": "Other Client",
            "salesperson": "Jordan",
            "installer": "Unknown Shop",
            "email": "other@example.com",
            "phone": "",
            "address": "12 Main St, Albany, NY",
            "notes": "",
        },
    ]


def sample_essential_payload(rows=None, result=4):
    return {
        "year": 2026,
        "month": 8,
        "timezone": "America/New_York",
        "window_start_local": "2026-08-01T00:00:00-04:00",
        "window_end_local": "2026-09-01T00:00:00-04:00",
        "result": result,
        "count_method": "locked",
        "rows": rows if rows is not None else sample_rows(),
        "debug": {
            "opportunities_scanned": 80,
            "distinct_contact_ids": result,
            "join": "ghl_opportunities_v2.contactId -> ghl_contacts_v2.id",
        },
        "contract": {
            "base_collection": "ghl_opportunities_v2",
            "fields": {
                "notes": "ghl_contacts_v2.customFields[Q2NUde7fCBQWp7GU76ca] Appointment Notes only",
                "installer": "ghl_contacts_v2.customFields[JbTL2wtTiUUZ5wPZswDn]",
            },
        },
    }


class InstallerFilterTests(unittest.TestCase):
    def test_normalizes_common_aliases(self):
        self.assertEqual(sales_list.normalize_installer_tab("Essential"), "essential")
        self.assertEqual(sales_list.normalize_installer_tab("  ESSENTIAL SOLAR "), "essential")
        self.assertEqual(sales_list.normalize_installer_tab("Momentum"), "momentum")
        self.assertEqual(sales_list.normalize_installer_tab("momentum-solar"), "momentum")
        self.assertEqual(sales_list.normalize_installer_tab("3rd Roc"), "3rd_roc")
        self.assertEqual(sales_list.normalize_installer_tab("3rdROC"), "3rd_roc")
        self.assertEqual(sales_list.normalize_installer_tab("Third Rock"), "3rd_roc")
        self.assertEqual(sales_list.normalize_installer_tab("3rd Rochester"), "3rd_roc")
        self.assertIsNone(sales_list.normalize_installer_tab(""))
        self.assertIsNone(sales_list.normalize_installer_tab("Unknown Shop"))

    def test_parse_installer_filter_defaults_to_all(self):
        self.assertEqual(sales_list.parse_installer_filter(""), "all")
        self.assertEqual(sales_list.parse_installer_filter("ALL"), "all")
        self.assertEqual(sales_list.parse_installer_filter("Essential"), "essential")
        self.assertEqual(sales_list.parse_installer_filter("not-a-tab"), "all")

    def test_apply_installer_filter_keeps_matching_aliases(self):
        apply = sales_list.apply_sales_list_filters(sample_rows(), installer="essential")
        self.assertEqual([r["contactId"] for r in apply], ["c-ess"])
        momentum = sales_list.apply_sales_list_filters(sample_rows(), installer="momentum")
        self.assertEqual([r["contactId"] for r in momentum], ["c-mom"])
        roc = sales_list.apply_sales_list_filters(sample_rows(), installer="3rd Roc")
        self.assertEqual([r["contactId"] for r in roc], ["c-roc"])
        everyone = sales_list.apply_sales_list_filters(sample_rows(), installer="all")
        self.assertEqual(len(everyone), 4)


class SalespersonFilterTests(unittest.TestCase):
    def test_casefold_match_and_all(self):
        alex = sales_list.apply_sales_list_filters(sample_rows(), salesperson="alex rivera")
        self.assertEqual([r["contactId"] for r in alex], ["c-ess", "c-mom"])
        all_rows = sales_list.apply_sales_list_filters(sample_rows(), salesperson="All")
        self.assertEqual(len(all_rows), 4)
        none = sales_list.apply_sales_list_filters(sample_rows(), salesperson="Nobody")
        self.assertEqual(none, [])

    def test_installer_and_salesperson_compose(self):
        rows = sales_list.apply_sales_list_filters(
            sample_rows(),
            installer="momentum",
            salesperson="Alex Rivera",
        )
        self.assertEqual([r["contactId"] for r in rows], ["c-mom"])

    def test_unique_salespeople_sorted_casefold(self):
        self.assertEqual(
            sales_list.unique_salespeople(sample_rows()),
            ["Alex Rivera", "Jordan", "Pat Lee"],
        )


class NotesMergeUpsertTests(unittest.TestCase):
    def test_merge_uses_stored_note_or_empty_string(self):
        merged = sales_list.merge_dashboard_notes(
            sample_rows(),
            {"c-ess": "Follow up Friday", "c-mom": ""},
        )
        by_id = {row["contactId"]: row["dashboardNote"] for row in merged}
        self.assertEqual(by_id["c-ess"], "Follow up Friday")
        self.assertEqual(by_id["c-mom"], "")
        self.assertEqual(by_id["c-roc"], "")
        self.assertEqual(by_id["c-other"], "")
        self.assertNotIn("EXAMPLE", "".join(by_id.values()))
        self.assertEqual(merged[0]["notes"], "GHL appointment note")
        self.assertEqual(merged[0]["email"], "ess@example.com")
        self.assertEqual(merged[0]["phone"], "+15855550101")

    def test_merge_overlays_email_and_phone_when_set(self):
        merged = sales_list.merge_contact_overlays(
            sample_rows(),
            {
                "c-ess": {"note": "Keep", "email": "new@happy.solar", "phone": "585-555-9999"},
                "c-mom": {"note": "", "email": ""},
            },
        )
        by_id = {row["contactId"]: row for row in merged}
        self.assertEqual(by_id["c-ess"]["dashboardNote"], "Keep")
        self.assertEqual(by_id["c-ess"]["email"], "new@happy.solar")
        self.assertEqual(by_id["c-ess"]["phone"], "585-555-9999")
        self.assertEqual(by_id["c-mom"]["email"], "")
        self.assertEqual(by_id["c-mom"]["phone"], "716-555-0102")
        self.assertEqual(by_id["c-roc"]["email"], "")
        self.assertEqual(by_id["c-roc"]["phone"], "5855550103")

    def test_load_and_upsert_round_trip(self):
        db = FakeDb()
        saved = sales_list.upsert_sales_list_note(db, contact_id="c-ess", note="Site check")
        self.assertEqual(saved["contactId"], "c-ess")
        self.assertEqual(saved["note"], "Site check")
        self.assertTrue(saved["updated_at"].endswith("Z"))
        self.assertEqual(db.notes["c-ess"]["contactId"], "c-ess")
        self.assertEqual(db.notes["c-ess"]["note"], "Site check")

        loaded = sales_list.load_notes_by_contact_ids(db, ["c-ess", "missing", ""])
        self.assertEqual(loaded, {"c-ess": "Site check"})

        cleared = sales_list.upsert_sales_list_note(db, contact_id="c-ess", note="")
        self.assertEqual(cleared["note"], "")
        self.assertEqual(sales_list.load_notes_by_contact_ids(db, ["c-ess"])["c-ess"], "")

    def test_partial_email_phone_upsert_does_not_wipe_note(self):
        db = FakeDb()
        sales_list.upsert_sales_list_note(db, contact_id="c-ess", note="Keep this")
        saved = sales_list.upsert_sales_list_overlay(
            db,
            contact_id="c-ess",
            email="patched@happy.solar",
            phone="5855550000",
        )
        self.assertEqual(saved["email"], "patched@happy.solar")
        self.assertEqual(saved["phone"], "5855550000")
        self.assertNotIn("note", saved)
        self.assertEqual(db.notes["c-ess"]["note"], "Keep this")
        self.assertEqual(db.notes["c-ess"]["email"], "patched@happy.solar")
        overlays = sales_list.load_overlays_by_contact_ids(db, ["c-ess"])
        self.assertEqual(overlays["c-ess"]["note"], "Keep this")
        self.assertEqual(overlays["c-ess"]["email"], "patched@happy.solar")
        self.assertEqual(overlays["c-ess"]["phone"], "5855550000")

    def test_upsert_requires_contact_id(self):
        with self.assertRaises(ValueError):
            sales_list.upsert_sales_list_note(FakeDb(), contact_id="  ", note="x")
        with self.assertRaises(ValueError):
            sales_list.upsert_sales_list_overlay(FakeDb(), contact_id="c-ess")

    def test_notes_collection_is_sales_list_notes_v1(self):
        self.assertEqual(sales_list.NOTES_COLLECTION, "sales_list_notes_v1")
        self.assertEqual(notes_handler.NOTES_COLLECTION, "sales_list_notes_v1")

    def test_wc_and_asi_tyler_round_trip_in_sales_list_notes(self):
        db = FakeDb()
        sales_list.upsert_sales_list_note(db, contact_id="c-ess", note="Keep this")
        saved = sales_list.upsert_sales_list_overlay(
            db,
            contact_id="c-ess",
            wc="Called",
            asi_tyler="yes",
        )
        self.assertEqual(saved["wc"], "Called")
        self.assertEqual(saved["asiTyler"], "Yes")
        self.assertEqual(db.notes["c-ess"]["note"], "Keep this")
        self.assertNotIn("note", saved)
        overlays = sales_list.load_overlays_by_contact_ids(db, ["c-ess"])
        self.assertEqual(overlays["c-ess"]["wc"], "Called")
        self.assertEqual(overlays["c-ess"]["asiTyler"], "Yes")
        merged = sales_list.merge_contact_overlays(
            sample_rows(),
            {"c-ess": overlays["c-ess"], "c-mom": {"note": "", "wc": "", "asiTyler": "No"}},
        )
        by_id = {row["contactId"]: row for row in merged}
        self.assertEqual(by_id["c-ess"]["wc"], "Called")
        self.assertEqual(by_id["c-ess"]["asiTyler"], "Yes")
        self.assertEqual(by_id["c-ess"]["dashboardNote"], "Keep this")
        self.assertEqual(by_id["c-mom"]["wc"], "")
        self.assertEqual(by_id["c-mom"]["asiTyler"], "No")
        self.assertEqual(by_id["c-roc"]["asiTyler"], "")
        cleared = sales_list.upsert_sales_list_overlay(db, contact_id="c-ess", wc="", asi_tyler="")
        self.assertEqual(cleared["wc"], "")
        self.assertEqual(cleared["asiTyler"], "")
        reloaded = sales_list.load_overlays_by_contact_ids(db, ["c-ess"])["c-ess"]
        self.assertEqual(reloaded["wc"], "")
        self.assertEqual(reloaded["asiTyler"], "")
        self.assertEqual(reloaded["note"], "Keep this")

    def test_asi_tyler_and_wc_are_validated(self):
        db = FakeDb()
        with self.assertRaises(ValueError):
            sales_list.upsert_sales_list_overlay(db, contact_id="c-ess", asi_tyler="Maybe")
        with self.assertRaises(ValueError):
            sales_list.upsert_sales_list_overlay(db, contact_id="c-ess", wc="x" * 201)
        with self.assertRaises(ValueError):
            sales_list.upsert_sales_list_overlay(db, contact_id="c-ess", asi_tyler={"yes": True})
        self.assertEqual(db.notes, {})
        self.assertEqual(sales_list.normalize_asi_tyler(" NO "), "No")
        self.assertEqual(sales_list.normalize_asi_tyler(""), "")
        self.assertEqual(sales_list.stored_asi_tyler("maybe"), "")

    def test_notes_post_persists_wc_and_asi_tyler(self):
        import io
        import json

        db = FakeDb()
        original = notes_handler.get_db
        notes_handler.get_db = lambda: db
        raw = json.dumps({"contactId": "c-ess", "wc": "WC-1", "asiTyler": "No"}).encode()
        inst = notes_handler.handler.__new__(notes_handler.handler)
        inst.headers = {"Content-Length": str(len(raw))}
        inst.rfile = io.BytesIO(raw)
        inst.wfile = io.BytesIO()
        inst.send_response = lambda status: setattr(inst, "status", status)
        inst.send_header = lambda *_args: None
        inst.end_headers = lambda: None
        try:
            inst._upsert()
            self.assertEqual(inst.status, 200)
            self.assertEqual(db.notes["c-ess"]["wc"], "WC-1")
            self.assertEqual(db.notes["c-ess"]["asiTyler"], "No")
            body = json.loads(inst.wfile.getvalue().decode())
            self.assertTrue(body["ok"])
            self.assertEqual(body["asiTyler"], "No")
            self.assertFalse(body["ghl_writeback"])

            raw_bad = json.dumps(
                {"contactId": "c-ess", "asiTyler": "Maybe", "phone": "5550001111"}
            ).encode()
            inst.headers = {"Content-Length": str(len(raw_bad))}
            inst.rfile = io.BytesIO(raw_bad)
            inst.wfile = io.BytesIO()
            inst._upsert()
            self.assertEqual(inst.status, 400)
            error_body = inst.wfile.getvalue().decode()
            self.assertNotIn("5550001111", error_body)
            self.assertIn("asiTyler", error_body)
            self.assertEqual(db.notes["c-ess"]["asiTyler"], "No")
        finally:
            notes_handler.get_db = original


class SalesGrainParityTests(unittest.TestCase):
    def _compute(self, **filters):
        captured = {}

        def fake_compute_essential_sales(db, contract, **kwargs):
            captured["db"] = db
            captured["contract"] = contract
            captured["kwargs"] = kwargs
            return sample_essential_payload()

        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = fake_compute_essential_sales
        try:
            payload = sales_list.compute_sales_list(
                db=FakeDb(),
                contract=sales.SalesMetricContract(),
                year=2026,
                month=8,
                tz="America/New_York",
                timeframe="month",
                start=None,
                end=None,
                notes_by_contact={"c-ess": "Keep this"},
                **filters,
            )
        finally:
            sales_list.compute_essential_sales = original
        return payload, captured

    def test_all_no_salesperson_matches_essential_sales_grain(self):
        payload, captured = self._compute(installer="all", salesperson="")
        self.assertEqual(captured["kwargs"]["year"], 2026)
        self.assertEqual(captured["kwargs"]["month"], 8)
        self.assertEqual(captured["kwargs"]["tz"], "America/New_York")
        self.assertIsNone(captured["kwargs"]["start"])
        self.assertIsNone(captured["kwargs"]["end"])
        self.assertEqual(payload["timeframe"], "month")
        self.assertEqual(captured["contract"].stage_ids, sales.SalesMetricContract().stage_ids)
        self.assertEqual(payload["result"], 4)
        self.assertEqual(payload["debug"]["sales_result"], 4)
        self.assertEqual(payload["sales_count"], 4)
        self.assertEqual(payload["filtered_row_count"], 4)
        self.assertEqual(len(payload["rows"]), 4)
        self.assertEqual(
            payload["filters"],
            {
                "installer": "all",
                "salesperson": "",
                "timeframe": "month",
                "start": None,
                "end": None,
                "q": "",
                "sort": "submissionDate",
                "order": "asc",
            },
        )
        self.assertIsNone(payload["contract"]["installer_filter"])
        self.assertEqual(
            payload["contract"]["dashboard_notes"]["collection"],
            "sales_list_notes_v1",
        )
        self.assertFalse(payload["contract"]["dashboard_notes"]["ghl_writeback"])
        self.assertEqual(payload["rows"][0]["dashboardNote"], "Keep this")
        self.assertEqual(payload["rows"][1]["dashboardNote"], "")

        essential_payload = sample_essential_payload()
        self.assertEqual(payload["result"], essential_payload["result"])
        self.assertEqual(
            [row["contactId"] for row in payload["rows"]],
            [row["contactId"] for row in essential_payload["rows"]],
        )

    def test_filters_do_not_change_locked_debug_grain(self):
        payload, captured = self._compute(installer="essential", salesperson="Alex Rivera")
        self.assertEqual(captured["kwargs"]["year"], 2026)
        self.assertEqual(payload["debug"]["sales_result"], 4)
        self.assertEqual(payload["result"], 1)
        self.assertEqual(payload["sales_count"], 1)
        self.assertEqual(payload["filtered_row_count"], 1)
        self.assertEqual(payload["rows"][0]["contactId"], "c-ess")
        self.assertEqual(payload["filters"]["installer"], "essential")
        self.assertEqual(payload["filters"]["salesperson"], "Alex Rivera")
        self.assertIn("dashboardNote", [c["key"] for c in payload["columns"]])
        self.assertIn("welcomeCall", [c["key"] for c in payload["columns"]])
        self.assertEqual([c["key"] for c in payload["columns"][:3]], ["submissionDate", "client", "installer"])
        self.assertEqual(payload["columns"][3]["key"], "welcomeCall")
        self.assertEqual(payload["columns"][16]["key"], "notes")
        self.assertEqual(payload["columns"][17]["key"], "dashboardNote")
        keys = [column["key"] for column in payload["columns"]]
        self.assertEqual(keys[keys.index("asi") + 1], "asiTyler")
        self.assertEqual(payload["columns"][keys.index("asiTyler")]["label"], "ASI Tyler")

    def test_start_end_pass_through_to_compute_sales(self):
        captured = {}

        def fake_compute_essential_sales(db, contract, **kwargs):
            captured.update(kwargs)
            return sample_essential_payload(rows=[], result=0)

        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = fake_compute_essential_sales
        try:
            sales_list.compute_sales_list(
                db=FakeDb(),
                contract=sales.SalesMetricContract(),
                year=2026,
                month=8,
                tz="America/New_York",
                start="2026-08-01",
                end="2026-08-15",
                notes_by_contact={},
            )
        finally:
            sales_list.compute_essential_sales = original
        self.assertEqual(captured["start"], "2026-08-01")
        self.assertEqual(captured["end"], "2026-08-15")


class TimeframeWindowTests(unittest.TestCase):
    def test_default_timeframe_is_all_time(self):
        now = datetime(2026, 9, 17, 15, 0, tzinfo=ZoneInfo("America/New_York"))
        window = sales_list.resolve_sales_list_window(now=now)
        self.assertEqual(window["timeframe"], "all")
        self.assertEqual(window["start"], "2018-01-01")
        self.assertEqual(window["end"], "2026-09-18")

        captured = {}

        def fake_compute_essential_sales(db, contract, **kwargs):
            captured.update(kwargs)
            return sample_essential_payload()

        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = fake_compute_essential_sales
        try:
            payload = sales_list.compute_sales_list(
                db=FakeDb(),
                contract=sales.SalesMetricContract(),
                tz="America/New_York",
                now=now,
                notes_by_contact={},
            )
        finally:
            sales_list.compute_essential_sales = original

        self.assertEqual(payload["timeframe"], "all")
        self.assertEqual(payload["filters"]["timeframe"], "all")
        self.assertEqual(payload["filters"]["installer"], "all")
        self.assertEqual(captured["start"], "2018-01-01")
        self.assertEqual(captured["end"], "2026-09-18")
        self.assertEqual(payload["debug"]["resolved_start"], "2018-01-01")
        self.assertEqual(payload["debug"]["resolved_end"], "2026-09-18")

    def test_month_still_uses_year_month_without_start_end(self):
        window = sales_list.resolve_sales_list_window(timeframe="month", year=2026, month=8)
        self.assertEqual(window["timeframe"], "month")
        self.assertEqual(window["year"], 2026)
        self.assertEqual(window["month"], 8)
        self.assertIsNone(window["start"])
        self.assertIsNone(window["end"])

    def test_year_window_is_calendar_year_in_new_york(self):
        now = datetime(2026, 9, 17, 15, 0, tzinfo=ZoneInfo("America/New_York"))
        self.assertEqual(sales_list.parse_timeframe("year"), "year")
        self.assertEqual(sales_list.parse_timeframe("this-year"), "year")
        self.assertEqual(sales_list.parse_timeframe("this_year"), "year")
        self.assertEqual(sales_list.year_date_bounds(2026), ("2026-01-01", "2026-12-31"))
        self.assertEqual(sales_list.year_date_bounds(2024), ("2024-01-01", "2024-12-31"))

        window = sales_list.resolve_sales_list_window(timeframe="year", now=now)
        self.assertEqual(window["timeframe"], "year")
        self.assertEqual(window["year"], 2026)
        self.assertEqual(window["start"], "2026-01-01")
        self.assertEqual(window["end"], "2026-12-31")

        explicit = sales_list.resolve_sales_list_window(timeframe="year", year=2025, now=now)
        self.assertEqual(explicit["year"], 2025)
        self.assertEqual(explicit["start"], "2025-01-01")
        self.assertEqual(explicit["end"], "2025-12-31")

        captured = {}

        def fake_compute_essential_sales(db, contract, **kwargs):
            captured.update(kwargs)
            captured["stages"] = contract.stage_ids
            return sample_essential_payload()

        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = fake_compute_essential_sales
        try:
            payload = sales_list.compute_sales_list(
                db=FakeDb(),
                contract=sales.SalesMetricContract(),
                timeframe="year",
                tz="America/New_York",
                now=now,
                notes_by_contact={},
            )
        finally:
            sales_list.compute_essential_sales = original

        self.assertEqual(payload["timeframe"], "year")
        self.assertEqual(payload["filters"]["timeframe"], "year")
        self.assertEqual(captured["start"], "2026-01-01")
        self.assertEqual(captured["end"], "2026-12-31")
        self.assertEqual(captured["stages"], sales.SalesMetricContract().stage_ids)
        self.assertEqual(payload["debug"]["resolved_start"], "2026-01-01")
        self.assertEqual(payload["debug"]["resolved_end"], "2026-12-31")

    def test_recent_calendar_months_lists_last_24(self):
        now = datetime(2026, 9, 17, tzinfo=ZoneInfo("America/New_York"))
        months = sales_list.recent_calendar_months(now)
        self.assertEqual(len(months), 24)
        self.assertEqual(months[0]["value"], "2026-09")
        self.assertEqual(months[0]["label"], "Sep 2026")
        self.assertEqual(months[1]["value"], "2026-08")
        self.assertEqual(months[1]["label"], "Aug 2026")
        self.assertEqual(months[-1]["value"], "2024-10")
        self.assertEqual(months[-1]["label"], "Oct 2024")

    def test_quarter_window_maps_to_start_end(self):
        q1 = sales_list.resolve_sales_list_window(timeframe="quarter", year=2026, quarter=1)
        self.assertEqual(q1["start"], "2026-01-01")
        self.assertEqual(q1["end"], "2026-03-31")
        q2 = sales_list.quarter_date_bounds(2026, 2)
        self.assertEqual(q2, ("2026-04-01", "2026-06-30"))
        q3 = sales_list.quarter_date_bounds(2026, 3)
        self.assertEqual(q3, ("2026-07-01", "2026-09-30"))
        q4 = sales_list.quarter_date_bounds(2026, 4)
        self.assertEqual(q4, ("2026-10-01", "2026-12-31"))

        captured = {}

        def fake_compute_essential_sales(db, contract, **kwargs):
            captured.update(kwargs)
            captured["stages"] = contract.stage_ids
            return sample_essential_payload()

        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = fake_compute_essential_sales
        try:
            payload = sales_list.compute_sales_list(
                db=FakeDb(),
                contract=sales.SalesMetricContract(),
                timeframe="quarter",
                year=2026,
                quarter=3,
                tz="America/New_York",
                notes_by_contact={},
            )
        finally:
            sales_list.compute_essential_sales = original

        self.assertEqual(payload["timeframe"], "quarter")
        self.assertEqual(payload["quarter"], 3)
        self.assertEqual(captured["start"], "2026-07-01")
        self.assertEqual(captured["end"], "2026-09-30")
        self.assertEqual(captured["stages"], sales.SalesMetricContract().stage_ids)

    def test_all_all_time_grain_matches_essential_sales_same_window(self):
        now = datetime(2026, 9, 17, tzinfo=ZoneInfo("America/New_York"))
        window = sales_list.resolve_sales_list_window(timeframe="all", now=now)
        captured = {}

        def fake_compute_essential_sales(db, contract, **kwargs):
            captured["kwargs"] = kwargs
            captured["stages"] = contract.stage_ids
            return sample_essential_payload(result=12)

        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = fake_compute_essential_sales
        try:
            payload = sales_list.compute_sales_list(
                db=FakeDb(),
                contract=sales.SalesMetricContract(),
                timeframe="all",
                installer="all",
                salesperson="",
                tz="America/New_York",
                now=now,
                notes_by_contact={},
            )
        finally:
            sales_list.compute_essential_sales = original

        self.assertEqual(captured["kwargs"]["start"], window["start"])
        self.assertEqual(captured["kwargs"]["end"], window["end"])
        self.assertEqual(captured["stages"], sales.SalesMetricContract().stage_ids)
        self.assertEqual(payload["result"], 12)
        self.assertEqual(payload["debug"]["sales_result"], 12)
        self.assertEqual(payload["filters"]["installer"], "all")
        self.assertEqual(payload["timeframe"], "all")


class GhlContactLinkTests(unittest.TestCase):
    def test_builds_gohighlevel_contact_url(self):
        url = sales_list.ghl_contact_url("pu9YNEjiZjZAIMlDnvNe")
        self.assertEqual(
            url,
            "https://app.gohighlevel.com/v2/location/MMKRDviKggXzlcHQTnvZ/contacts/detail/pu9YNEjiZjZAIMlDnvNe",
        )
        self.assertEqual(sales_list.ghl_contact_url(""), "")
        self.assertEqual(sales_list.ghl_contact_url("  "), "")
        self.assertEqual(sales_list.ghl_contact_url("../evil"), "")
        self.assertEqual(sales_list.ghl_contact_url("id/with/slash"), "")

    def test_attach_skips_missing_contact_id(self):
        attach = sales_list.attach_ghl_contact_urls(
            [
                {"contactId": "c-ess", "client": "Essential Client"},
                {"contactId": "", "client": "No Id"},
                {"client": "Missing key"},
            ]
        )
        self.assertTrue(attach[0]["ghlContactUrl"].endswith("/contacts/detail/c-ess"))
        self.assertEqual(attach[1]["ghlContactUrl"], "")
        self.assertEqual(attach[2]["ghlContactUrl"], "")
        self.assertEqual(attach[1]["client"], "No Id")

    def test_compute_includes_ghl_url_on_rows(self):
        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = lambda db, contract, **kwargs: sample_essential_payload()
        try:
            payload = sales_list.compute_sales_list(
                db=FakeDb(),
                contract=sales.SalesMetricContract(),
                timeframe="month",
                year=2026,
                month=8,
                tz="America/New_York",
                notes_by_contact={},
            )
        finally:
            sales_list.compute_essential_sales = original
        self.assertEqual(payload["ghl_location_id"], "MMKRDviKggXzlcHQTnvZ")
        self.assertTrue(payload["rows"][0]["ghlContactUrl"].endswith("/contacts/detail/c-ess"))
        self.assertIn("/v2/location/", payload["contract"]["ghl_contact_url"])


class ColumnOrderTests(unittest.TestCase):
    def test_client_second_and_installer_third(self):
        keys = [key for key, _label in sales_list.SALES_LIST_COLUMNS]
        self.assertEqual(keys[:3], ["submissionDate", "client", "installer"])
        self.assertEqual(keys, list(sales_list.SALES_LIST_COLUMN_KEYS))
        self.assertEqual(len(keys), len(set(keys)))
        essential_keys = [key for key, _label in essential.ESSENTIAL_COLUMNS]
        self.assertEqual(
            set(keys) - {"dashboardNote", "asiTyler", "saleType", "welcomeCall"},
            set(essential_keys),
        )
        self.assertEqual(keys[3], "welcomeCall")
        self.assertEqual(dict(sales_list.SALES_LIST_COLUMNS)["welcomeCall"], "Welcome Call")
        self.assertEqual(keys[keys.index("asi") + 1], "asiTyler")
        self.assertEqual(dict(sales_list.SALES_LIST_COLUMNS)["asiTyler"], "ASI Tyler")
        self.assertEqual(essential_keys[0], "submissionDate")
        self.assertNotEqual(essential_keys[1], "client")
        self.assertNotEqual(essential_keys[2], "installer")

    def test_sale_type_column_follows_finance_type(self):
        keys = [key for key, _label in sales_list.SALES_LIST_COLUMNS]
        self.assertEqual(keys[keys.index("financeType") + 1], "saleType")
        self.assertEqual(dict(sales_list.SALES_LIST_COLUMNS)["saleType"], "Sale Type")

    def test_sale_type_read_from_contact_field_and_blank_for_old_sales(self):
        fid = essential.SALE_TYPE_FIELD_ID
        self.assertEqual(fid, "qONu0oPd1gCmKl9KvFWI")
        row = essential.build_essential_row(
            contact={"customFields": [{"id": fid, "value": "Solar+Empower+ Tier 1"}]},
            contact_id="c1", sold_date="2026-12-04", salesperson="x")
        self.assertEqual(row["saleType"], "Solar+Empower+ Tier 1")
        old = essential.build_essential_row(contact={"customFields": []}, contact_id="c2", sold_date="2026-01-01", salesperson="x")
        self.assertEqual(old["saleType"], "")
        self.assertTrue(sales_list.row_matches_search(row, "comfort") is False)
        self.assertTrue(sales_list.row_matches_search(row, "tier 1"))


class SearchAndSortTests(unittest.TestCase):
    def test_empty_query_returns_full_set(self):
        rows = sample_rows()
        self.assertEqual(sales_list.search_sales_list_rows(rows, ""), rows)
        self.assertEqual(sales_list.search_sales_list_rows(rows, "   "), rows)

    def test_search_matches_identity_fields(self):
        rows = sample_rows()
        self.assertEqual(
            [r["contactId"] for r in sales_list.search_sales_list_rows(rows, "essential client")],
            ["c-ess"],
        )
        self.assertEqual(
            [r["contactId"] for r in sales_list.search_sales_list_rows(rows, "albany")],
            ["c-other"],
        )
        self.assertEqual(
            [r["contactId"] for r in sales_list.search_sales_list_rows(rows, "mom@example.com")],
            ["c-mom"],
        )
        self.assertEqual(
            [r["contactId"] for r in sales_list.search_sales_list_rows(rows, "585-555-0101")],
            ["c-ess"],
        )
        self.assertEqual(
            [r["contactId"] for r in sales_list.search_sales_list_rows(rows, "pat lee")],
            ["c-roc"],
        )
        self.assertEqual(sales_list.search_sales_list_rows(rows, "nobody-here"), [])

    def test_sort_date_sold_default_oldest_first(self):
        rows = list(reversed(sample_rows()))
        oldest = sales_list.sort_sales_list_rows(rows, order="asc")
        newest = sales_list.sort_sales_list_rows(rows, order="desc")
        self.assertEqual([r["contactId"] for r in oldest], ["c-ess", "c-mom", "c-roc", "c-other"])
        self.assertEqual([r["contactId"] for r in newest], ["c-other", "c-roc", "c-mom", "c-ess"])
        self.assertEqual(sales_list.parse_sort_order("newest"), "desc")
        self.assertEqual(sales_list.parse_sort_order(""), "asc")

    def test_compute_applies_search_and_sort_without_breaking_grain(self):
        captured = {}

        def fake_compute_essential_sales(db, contract, **kwargs):
            captured.update(kwargs)
            return sample_essential_payload()

        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = fake_compute_essential_sales
        try:
            payload = sales_list.compute_sales_list(
                db=FakeDb(),
                contract=sales.SalesMetricContract(),
                timeframe="month",
                year=2026,
                month=8,
                tz="America/New_York",
                installer="all",
                query="rochester",
                sort_order="desc",
                notes_by_contact={"c-ess": {"note": "Keep", "email": "overlay@happy.solar"}},
            )
        finally:
            sales_list.compute_essential_sales = original

        self.assertEqual(payload["result"], 4)
        self.assertEqual(payload["sales_count"], 4)
        self.assertEqual(payload["filtered_row_count"], 1)
        self.assertEqual(payload["rows"][0]["contactId"], "c-ess")
        self.assertEqual(payload["rows"][0]["email"], "overlay@happy.solar")
        self.assertEqual(payload["filters"]["q"], "rochester")
        self.assertEqual(payload["filters"]["order"], "desc")
        self.assertEqual(payload["debug"]["sales_result"], 4)


class NavAndPageTests(unittest.TestCase):
    def test_nav_includes_sales_list_without_essential_sales(self):
        html = nav.render_dashboard_nav("sales_list")
        self.assertIn('href="/api/sales_list"', html)
        self.assertIn("Sales List", html)
        self.assertNotIn('href="/api/essential_sales"', html)
        self.assertNotIn("Essential Sales", html)
        self.assertIn("navlink active", html)
        self.assertLess(html.find("Sales Dashboard"), html.find("Sales List"))
        self.assertLess(html.find("Sales List"), html.find("Rep Daily Recap"))

    def test_page_defaults_to_all_time_and_all_installers(self):
        html = page.render_html()
        self.assertIn('var defaultTimeframe = "all";', html)
        self.assertIn('var defaultInstaller = "all";', html)
        self.assertIn('data-timeframe="all"', html)
        self.assertIn('data-timeframe="year"', html)
        self.assertIn("This year", html)
        self.assertIn("Month…", html)
        self.assertNotIn('data-timeframe="quarter"', html)
        self.assertNotIn('id="yearFilter"', html)
        self.assertNotIn('id="quarterFilter"', html)
        self.assertIn("params.set('year'", html)
        self.assertIn("timeframe: timeframe", html)
        self.assertIn("if (timeframe === 'month')", html)
        self.assertIn("monthSel.value = ''", html)
        self.assertNotIn("year: yearSel.value,\n    month: monthSel.value,\n    installer: installer", html)
        options = page.recent_month_options(datetime.now(ZoneInfo("America/New_York")))
        self.assertEqual(len(options), 24)
        self.assertIn(f'value="{options[0]["value"]}"', html)
        self.assertIn(str(options[0]["label"]), html)
        self.assertNotIn(f'value="{options[0]["value"]}" selected', html)
        fixed = page.recent_month_options(datetime(2026, 9, 17, tzinfo=ZoneInfo("America/New_York")))
        self.assertEqual(fixed[0]["label"], "Sep 2026")
        self.assertEqual(fixed[0]["value"], "2026-09")
        self.assertEqual(fixed[-1]["value"], "2024-10")

    def test_page_wires_metrics_and_notes_write(self):
        html = page.render_html(
            timeframe="month",
            year=2026,
            month=8,
            installer="essential",
            salesperson="Alex Rivera",
        )
        self.assertIn("/api/metrics/sales_list?", html)
        self.assertIn("/api/metrics/sales_list_notes", html)
        self.assertIn('data-installer="3rd_roc"', html)
        self.assertIn("Dashboard notes", html)
        self.assertIn("var defaultInstaller = \"essential\";", html)
        self.assertIn('var defaultTimeframe = "month";', html)
        self.assertIn('value="2026-08" selected', html)
        self.assertIn("Aug 2026", html)
        self.assertIn("Alex Rivera", html)
        self.assertIn("renderVisible()", html)
        self.assertIn('id="searchBox"', html)
        self.assertIn('id="sortBtn"', html)
        self.assertIn("c.key === 'wc' || c.key === 'email' || c.key === 'phone'", html)
        self.assertIn("c.key === 'asiTyler'", html)
        self.assertIn('data-field="asiTyler"', html)
        self.assertIn(">Yes</option>", html)
        self.assertIn(">No</option>", html)
        self.assertIn("data-field=\"' + esc(c.key) + '\"", html)
        self.assertIn("saveField(field)", html)
        self.assertIn("Oldest first", html)
        self.assertIn("dashboardNote", html)
        self.assertIn("allColumns", html)
        self.assertIn("renderTable(document.getElementById('salesTable'), allColumns, rows)", html)
        self.assertIn("ghlContactHref", html)
        self.assertIn('target="_blank"', html)
        self.assertIn('rel="noopener"', html)
        self.assertIn("c.key === 'client'", html)
        self.assertIn('data-installer="essential"', html)
        self.assertIn('data-timeframe="year"', html)
        self.assertIn("textarea class=\"dash-note\"", html)
        self.assertIn('id="month"', html)
        self.assertIn("This year", html)

    def test_page_has_welcome_call_panel(self):
        html = page.render_html()
        self.assertIn('class="welcome-btn"', html)
        self.assertIn(">Welcome Call</button>", html)
        self.assertIn('id="welcomePanel"', html)
        self.assertIn('id="welcomeOutcome"', html)
        self.assertIn('id="welcomeNotes"', html)
        self.assertIn('id="welcomeRisk"', html)
        self.assertIn('id="welcomeLoggedBy"', html)
        self.assertIn("/api/metrics/sales_list_welcome_calls", html)
        self.assertIn("wc-needs", html)
        self.assertIn("wc-risk-high", html)
        self.assertIn("Needs call", html)
        for outcome in sales_list.WELCOME_CALL_OUTCOMES:
            self.assertIn(f"<option>{outcome}</option>", html)
        for risk in sales_list.WELCOME_CALL_RISKS:
            self.assertIn(f"<option>{risk}</option>", html)
        panel = html[html.find('id="welcomePanel"') : html.find('id="welcomeHistory"')]
        self.assertNotIn("phone", panel.lower())
        self.assertNotIn("email", panel.lower())
        self.assertNotIn("address", panel.lower())
        opener = html[html.find("function openWelcome") : html.find("async function saveWelcome")]
        self.assertIn("row.client", opener)
        self.assertNotIn("row.phone", opener)
        self.assertNotIn("row.email", opener)
        self.assertNotIn("row.address", opener)
        saver = html[html.find("async function saveWelcome") : html.find("async function load")]
        self.assertIn("loggedBy: loggedBy", saver)
        self.assertNotIn("phone:", saver)
        self.assertNotIn("email:", saver)
        self.assertNotIn("address:", saver)


class DispatchTests(unittest.TestCase):
    def test_index_dispatches_sales_list_routes(self):
        self.assertEqual(index.dispatch_route("/api/sales_list"), "sales_list")
        self.assertEqual(index.dispatch_file("sales_list"), API / "sales_list.py")
        self.assertEqual(index.dispatch_route("/api/metrics/sales_list"), "metrics/sales_list")
        self.assertEqual(index.dispatch_file("metrics/sales_list"), METRICS / "sales_list.py")
        self.assertEqual(
            index.dispatch_route("/api/metrics/sales_list_notes"),
            "metrics/sales_list_notes",
        )
        self.assertEqual(
            index.dispatch_file("metrics/sales_list_notes"),
            METRICS / "sales_list_notes.py",
        )
        self.assertEqual(
            index.dispatch_route("/api/metrics/sales_list_welcome_calls"),
            "metrics/sales_list_welcome_calls",
        )
        self.assertEqual(
            index.dispatch_file("metrics/sales_list_welcome_calls"),
            METRICS / "sales_list_welcome_calls.py",
        )

    def test_index_delegates_post_to_notes_handler(self):
        called = {}
        notes_mod = index._load_api_module(METRICS / "sales_list_notes.py")
        orig = notes_mod.handler.do_POST

        def _capture(self):
            called["path"] = self.path
            called["command"] = self.command

        notes_mod.handler.do_POST = _capture
        try:
            req = MagicMock()
            req.path = "/api?hs=metrics/sales_list_notes"
            req.command = "POST"
            self.assertTrue(index.delegate_to_api_module(req, "metrics/sales_list_notes"))
            self.assertEqual(called["path"], "/api/metrics/sales_list_notes")
            self.assertEqual(called["command"], "POST")
        finally:
            notes_mod.handler.do_POST = orig
            index._MODULE_CACHE.pop(str(METRICS / "sales_list_notes.py"), None)


class CountingDb(FakeDb):
    def __init__(self, notes=None):
        super().__init__(notes)
        self.get_all_calls = 0
        self.point_reads = 0

    def get_all(self, refs):
        self.get_all_calls += 1
        return [FakeSnap(ref.id, self.notes.get(ref.id)) for ref in refs]

    def collection(self, name):
        db = self
        base = super().collection(name)

        class _Docs(FakeCollection):
            def document(self, doc_id):
                doc = FakeDoc(self._store, doc_id)
                original_get = doc.get

                def counted_get():
                    db.point_reads += 1
                    return original_get()

                doc.get = counted_get
                return doc

        return _Docs(base._store)


def _welcome(outcome, risk, logged_by, notes, logged_at, entry_id="e1"):
    return {
        "id": entry_id,
        "loggedBy": logged_by,
        "loggedAt": logged_at,
        "outcome": outcome,
        "notes": notes,
        "risk": risk,
    }


class WelcomeCallTests(unittest.TestCase):
    def test_appends_history_in_order_without_wiping_notes(self):
        db = FakeDb()
        sales_list.upsert_sales_list_note(db, contact_id="c-ess", note="Keep this")
        first = sales_list.append_welcome_call(
            db,
            contact_id="c-ess",
            outcome="no answer - attempt 1",
            risk="low",
            logged_by="  Evan  ",
            notes="Left a voicemail\nCall back tomorrow",
            logged_at="2026-12-01T15:00:00Z",
        )
        second = sales_list.append_welcome_call(
            db,
            contact_id="c-ess",
            outcome="Completed",
            risk="High risk",
            logged_by="Sam Lee",
            notes="Wants a follow-up next week",
            logged_at="2026-12-02T15:00:00Z",
        )
        stored = db.notes["c-ess"]["welcomeCalls"]
        self.assertEqual(stored[0]["outcome"], "No Answer - Attempt 1")
        self.assertEqual(stored[0]["risk"], "Low risk")
        self.assertEqual(stored[0]["loggedBy"], "Evan")
        self.assertEqual(stored[0]["notes"], "Left a voicemail\nCall back tomorrow")
        self.assertEqual(stored[0]["loggedAt"], "2026-12-01T15:00:00Z")
        self.assertEqual(stored[1]["outcome"], "Completed")
        self.assertEqual(stored[1]["risk"], "High risk")
        self.assertEqual(stored[1]["loggedBy"], "Sam Lee")
        self.assertEqual(second["latest"]["outcome"], "Completed")
        self.assertEqual(first["welcomeCalls"][0]["outcome"], "No Answer - Attempt 1")
        self.assertEqual(len(second["welcomeCalls"]), 2)
        self.assertNotEqual(stored[0]["id"], stored[1]["id"])
        self.assertEqual(db.notes["c-ess"]["note"], "Keep this")
        self.assertNotIn("phone", db.notes["c-ess"])
        self.assertNotIn("email", db.notes["c-ess"])

        sales_list.upsert_sales_list_overlay(db, contact_id="c-ess", wc="Called", asi_tyler="Yes")
        self.assertEqual(len(db.notes["c-ess"]["welcomeCalls"]), 2)
        self.assertEqual(db.notes["c-ess"]["wc"], "Called")

    def test_list_load_batches_welcome_calls_onto_rows(self):
        db = CountingDb(
            {
                "c-ess": {
                    "contactId": "c-ess",
                    "note": "Keep this",
                    "email": "hidden@example.com",
                    "phone": "+15855550101",
                    "welcomeCalls": [
                        _welcome(
                            "No Answer - Attempt 1",
                            "Low risk",
                            "Evan",
                            "Voicemail",
                            "2026-12-01T15:00:00Z",
                            "a",
                        ),
                        {
                            "outcome": "not a real outcome",
                            "risk": "Low risk",
                            "loggedBy": "Skip",
                            "notes": "bad",
                            "loggedAt": "2026-12-01T16:00:00Z",
                        },
                        _welcome(
                            "No Answer - Attempt 2",
                            "High risk",
                            "Evan",
                            "Still no answer",
                            "2026-12-03T15:00:00Z",
                            "b",
                        ),
                    ],
                },
                "c-mom": {"contactId": "c-mom", "note": ""},
            }
        )
        loaded = sales_list.load_overlays_by_contact_ids(db, ["c-ess", "c-mom", "c-ess", ""])
        self.assertEqual(db.get_all_calls, 1)
        self.assertEqual(db.point_reads, 0)
        self.assertEqual(
            [call["outcome"] for call in loaded["c-ess"]["welcomeCalls"]],
            ["No Answer - Attempt 1", "No Answer - Attempt 2"],
        )
        self.assertEqual(loaded["c-mom"]["welcomeCalls"], [])
        self.assertNotIn("hidden@example.com", str(loaded["c-ess"]["welcomeCalls"]))

        original = sales_list.compute_essential_sales
        sales_list.compute_essential_sales = lambda db, contract, **kwargs: sample_essential_payload()
        try:
            payload = sales_list.compute_sales_list(
                db=db,
                contract=sales.SalesMetricContract(),
                timeframe="month",
                year=2026,
                month=8,
                tz="America/New_York",
            )
        finally:
            sales_list.compute_essential_sales = original
        self.assertEqual(db.get_all_calls, 2)
        self.assertEqual(db.point_reads, 0)
        by_id = {row["contactId"]: row for row in payload["rows"]}
        self.assertEqual(by_id["c-ess"]["welcomeCallOutcome"], "No Answer - Attempt 2")
        self.assertEqual(by_id["c-ess"]["welcomeCallRisk"], "High risk")
        self.assertEqual(by_id["c-ess"]["welcomeCallBy"], "Evan")
        self.assertEqual(len(by_id["c-ess"]["welcomeCalls"]), 2)
        self.assertEqual(by_id["c-mom"]["welcomeCallOutcome"], "")
        self.assertEqual(by_id["c-mom"]["welcomeCallRisk"], "")
        self.assertEqual(by_id["c-roc"]["welcomeCalls"], [])
        self.assertEqual(payload["contract"]["welcome_calls"]["collection"], "sales_list_notes_v1")
        self.assertEqual(payload["contract"]["welcome_calls"]["field"], "welcomeCalls")
        self.assertFalse(payload["contract"]["welcome_calls"]["ghl_writeback"])
        self.assertEqual(
            [row["contactId"] for row in sales_list.search_sales_list_rows(payload["rows"], "high risk")],
            ["c-ess"],
        )
        self.assertEqual(
            [row["contactId"] for row in sales_list.search_sales_list_rows(payload["rows"], "voicemail")],
            ["c-ess"],
        )

    def test_rejects_invalid_welcome_call_without_writing(self):
        db = FakeDb({"c-ess": {"contactId": "c-ess", "note": "Keep"}})
        with self.assertRaises(ValueError):
            sales_list.append_welcome_call(
                db, contact_id="c-ess", outcome="Called", risk="Low risk", logged_by="Evan"
            )
        with self.assertRaises(ValueError):
            sales_list.append_welcome_call(
                db,
                contact_id="c-ess",
                outcome="Completed",
                risk="Maybe",
                logged_by="Evan",
            )
        with self.assertRaises(ValueError):
            sales_list.append_welcome_call(
                db, contact_id="c-ess", outcome="Completed", risk="Low risk", logged_by="  "
            )
        with self.assertRaises(ValueError):
            sales_list.append_welcome_call(
                db,
                contact_id="c-ess",
                outcome="Completed",
                risk="Low risk",
                logged_by="Evan",
                notes="x" * 4001,
            )
        with self.assertRaises(ValueError):
            sales_list.append_welcome_call(
                db, contact_id="", outcome="Completed", risk="Low risk", logged_by="Evan"
            )
        self.assertNotIn("welcomeCalls", db.notes["c-ess"])
        self.assertEqual(db.notes["c-ess"]["note"], "Keep")

    def test_welcome_post_and_get_hide_customer_contact_fields(self):
        import io
        import json

        db = FakeDb(
            {
                "c-ess": {
                    "contactId": "c-ess",
                    "note": "Keep this",
                    "email": "secret@example.com",
                    "phone": "+15855550199",
                    "address": "12 Secret St",
                    "welcomeCalls": [
                        _welcome(
                            "Completed",
                            "Medium risk",
                            "Evan",
                            "Talked through the install",
                            "2026-12-01T15:00:00Z",
                        )
                    ],
                }
            }
        )
        original = welcome_handler.get_db
        welcome_handler.get_db = lambda: db
        try:
            inst = welcome_handler.handler.__new__(welcome_handler.handler)
            inst.path = "/api/metrics/sales_list_welcome_calls?contactId=c-ess"
            inst.wfile = io.BytesIO()
            inst.send_response = lambda status: setattr(inst, "status", status)
            inst.send_header = lambda *_args: None
            inst.end_headers = lambda: None
            inst.do_GET()
            self.assertEqual(inst.status, 200)
            body = json.loads(inst.wfile.getvalue().decode())
            encoded = inst.wfile.getvalue().decode()
            self.assertTrue(body["ok"])
            self.assertFalse(body["ghl_writeback"])
            self.assertEqual(body["collection"], "sales_list_notes_v1")
            self.assertEqual(body["latest"]["outcome"], "Completed")
            self.assertEqual(body["latest"]["risk"], "Medium risk")
            self.assertNotIn("phone", body)
            self.assertNotIn("email", body)
            self.assertNotIn("address", body)
            self.assertNotIn("secret@example.com", encoded)
            self.assertNotIn("+15855550199", encoded)
            self.assertNotIn("12 Secret St", encoded)

            raw = json.dumps(
                {
                    "contactId": "c-ess",
                    "outcome": "No Answer - Attempt 3",
                    "risk": "high",
                    "loggedBy": "Pat Lee",
                    "notes": "Third try",
                    "phone": "+15855550199",
                    "email": "secret@example.com",
                    "address": "12 Secret St",
                }
            ).encode()
            inst.headers = {"Content-Length": str(len(raw))}
            inst.rfile = io.BytesIO(raw)
            inst.wfile = io.BytesIO()
            inst.do_POST()
            self.assertEqual(inst.status, 200)
            saved = json.loads(inst.wfile.getvalue().decode())
            self.assertEqual(len(saved["welcomeCalls"]), 2)
            self.assertEqual(saved["welcomeCalls"][0]["outcome"], "Completed")
            self.assertEqual(saved["latest"]["outcome"], "No Answer - Attempt 3")
            self.assertEqual(saved["latest"]["loggedBy"], "Pat Lee")
            self.assertEqual(saved["latest"]["risk"], "High risk")
            posted = inst.wfile.getvalue().decode()
            self.assertNotIn("phone", saved)
            self.assertNotIn("email", saved)
            self.assertNotIn("address", saved)
            self.assertNotIn("secret@example.com", posted)
            self.assertNotIn("+15855550199", posted)
            self.assertNotIn("12 Secret St", posted)
            self.assertEqual(db.notes["c-ess"]["email"], "secret@example.com")
            self.assertEqual(db.notes["c-ess"]["phone"], "+15855550199")
            self.assertEqual(db.notes["c-ess"]["address"], "12 Secret St")
            for entry in db.notes["c-ess"]["welcomeCalls"]:
                self.assertNotIn("phone", entry)
                self.assertNotIn("email", entry)
                self.assertNotIn("address", entry)

            raw_bad = json.dumps(
                {
                    "contactId": "c-ess",
                    "outcome": "Nope",
                    "risk": "Low risk",
                    "loggedBy": "Pat Lee",
                    "phone": "+15855550199",
                }
            ).encode()
            inst.headers = {"Content-Length": str(len(raw_bad))}
            inst.rfile = io.BytesIO(raw_bad)
            inst.wfile = io.BytesIO()
            inst.do_POST()
            self.assertEqual(inst.status, 400)
            error_body = inst.wfile.getvalue().decode()
            self.assertNotIn("+15855550199", error_body)
            self.assertIn("outcome", error_body)
            self.assertEqual(len(db.notes["c-ess"]["welcomeCalls"]), 2)
        finally:
            welcome_handler.get_db = original


if __name__ == "__main__":
    unittest.main()
