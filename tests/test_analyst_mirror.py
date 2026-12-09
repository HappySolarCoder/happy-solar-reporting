# -*- coding: utf-8 -*-
"""Analyst mirror: classification, PII drops, watermark, reconcile, write target."""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import sys
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
ENGINE_PATH = API / "metrics" / "analyst_mirror.py"
ROUTE_PATH = API / "analyst_mirror.py"
SPEC_PATH = API / "analyst_mirror_spec.py"

PLAN_COLLECTIONS = (
    "ghl_opportunities_v2",
    "ghl_opportunity_cycles_v1",
    "ghl_contacts_v2",
    "ghl_opportunity_stage_history_v1",
    "ghl_appointment_events_v2",
    "ghl_call_logs_v1",
    "ghl_selfgen_rebooks_v1",
    "ghl_empower_stage_events",
    "ghl_pipelines_v2",
    "ghl_pipelines",
    "ghl_custom_fields_v2",
    "ghl_users_v2",
    "ghl_users",
    "ghl_contacts",
    "ghl_opportunities",
    "ghl_sync",
    "ghl_sync_v2",
    "manual_opportunity_created_at_overrides_v1",
    "notification_events_v1",
    "kixie_calls",
    "kixie_sms",
    "raydar_leads_v1",
    "raydar_field_knock_events_v1",
    "raydar_users_v1",
    "raydar_dispositions_v1",
    "raydar_sync_v1",
    "monday_projects_v1",
    "monday_boards_v1",
    "monday_config_v1",
    "monday_sync_v1",
    "monday_hold_cancelled_call_tracker_v1",
    "rehash_call_tracker_v1",
    "rehash_call_tracker_events_v1",
    "roster_people_v1",
    "empower_bump_events_v1",
    "empower_bump_opps_v1",
    "empower_links",
    "nyhep_empower_stage_events",
    "nyhep_empower_portal",
    "nyhep_empower_portal_snapshots",
    "enerflo_project_sync_v1",
    "enerflo_webhook_events_v1",
    "leads",
    "sales_list_notes_v1",
    "web_funnel_named_fills_v1",
    "web_funnel_calculator_leads_v1",
    "web_funnel_daily_v1",
    "fb_quick_form_processed_v1",
    "goals_monthly_v1",
    "buffalo_overrides_monthly",
    "bot_kpi_cost_week_v1",
    "settings_cache_v1",
    "copilot_active",
    "copilot_audit",
    "copilot_conversations",
    "copilot_idempotency",
    "copilot_quota",
    "copilot_revisions",
    "agent_memory_v1",
    "agent_memory_sync_v1",
    "agent_secret_v1",
    "data_glossary_v1",
    "meta_ads_insights_daily_v1",
    "meta_ads_entities_v1",
    "meta_ads_sync_v1",
    "indeed_spend_daily_v1",
    "marketing_lead_attribution_v1",
    "marketing_attribution_sync_v1",
    "recruiting_applications_v1",
    "recruiting_candidates_v1",
    "recruiting_jobs_v1",
    "recruiting_pipeline_daily_v1",
    "recruiting_warehouse_sync_v1",
)

WATERMARKS = {
    "ghl_opportunities_v2": ("updatedAt", "iso_string"),
    "ghl_contacts_v2": ("dateUpdated", "iso_string"),
    "ghl_opportunity_stage_history_v1": ("observedAt", "timestamp"),
    "ghl_call_logs_v1": ("syncedAt", "timestamp"),
    "ghl_appointment_events_v2": ("dateAdded", "iso_string"),
    "kixie_calls": ("receivedAt", "iso_string"),
    "raydar_leads_v1": ("syncedAt", "iso_string"),
    "raydar_field_knock_events_v1": ("syncedAt", "iso_string"),
    "raydar_users_v1": ("syncedAt", "iso_string"),
    "monday_projects_v1": ("syncedAt", "iso_string", "timestamp"),
    "notification_events_v1": ("updatedAt", "timestamp"),
    "rehash_call_tracker_v1": ("updatedAt", "timestamp"),
    "rehash_call_tracker_events_v1": ("updatedAt", "timestamp"),
    "empower_links": ("updated_at", "iso_string"),
    "ghl_opportunity_cycles_v1": ("updatedAt", "iso_string"),
    "ghl_selfgen_rebooks_v1": ("observedAt", "timestamp"),
    "empower_bump_events_v1": ("createdAt", "timestamp"),
}

DAILY = {"ghl_opportunities_v2", "ghl_contacts_v2"}
WEEKLY = {"raydar_leads_v1", "kixie_calls", "monday_projects_v1"}


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


spec = load("analyst_mirror_spec_under_test", SPEC_PATH)
engine = load("analyst_mirror_engine_under_test", ENGINE_PATH)
route = load("analyst_mirror_route_under_test", ROUTE_PATH)


class Snap:
    def __init__(self, doc_id: str, data: dict):
        self.id = doc_id
        self._data = data
        self.exists = True

    def to_dict(self):
        return copy.deepcopy(self._data)


class Ref:
    def __init__(self, db: "DB", collection_name: str, doc_id: str):
        self.db = db
        self.collection_name = collection_name
        self.id = doc_id

    def get(self):
        data = self.db.docs.get(self.collection_name, {}).get(self.id)
        snap = Snap(self.id, data if data is not None else {})
        snap.exists = data is not None
        return snap


class Count:
    def __init__(self, value: int):
        self.value = value

    def get(self):
        cell = type("Cell", (), {})()
        cell.value = self.value
        return [[cell]]


class Query:
    def __init__(self, rows, db: "DB"):
        self.rows = list(rows)
        self.db = db
        self._filters = []
        self._orders = []
        self._limit = None
        self._start = None
        self._select = None

    def _clone(self) -> "Query":
        other = Query(self.rows, self.db)
        other._filters = list(self._filters)
        other._orders = list(self._orders)
        other._limit = self._limit
        other._start = self._start
        other._select = None if self._select is None else list(self._select)
        return other

    def where(self, field=None, op=None, value=None, *, filter=None):
        if filter is not None:
            field = filter.field_path
            op = filter.op_string
            value = filter.value
        other = self._clone()
        other._filters.append((field, op, value))
        return other

    def order_by(self, field):
        other = self._clone()
        other._orders.append(field)
        return other

    def limit(self, count):
        other = self._clone()
        other._limit = count
        return other

    def select(self, fields):
        other = self._clone()
        other._select = list(fields)
        return other

    def start_after(self, cursor):
        other = self._clone()
        other._start = cursor
        return other

    def stream(self):
        if self._filters and self.db.fail_filtered:
            raise RuntimeError("page_failed")
        if self._select in ([], ["__name__"]):
            self.db.id_streams += 1
            if self.db.fail_id_stream and self.db.id_streams >= self.db.fail_id_stream:
                raise RuntimeError("listing_failed")
        rows = list(self.rows)
        for field, op, bound in self._filters:
            if op != ">=":
                raise AssertionError(op)
            # Firestore inequalities only match values of the bound's own type.
            def same_type(value):
                if isinstance(bound, datetime):
                    return isinstance(value, datetime)
                return type(value) is type(bound)
            rows = [row for row in rows if row[1].get(field) is not None and same_type(row[1].get(field)) and row[1].get(field) >= bound]

        def sort_value(row, field):
            if field == "__name__":
                return (0, row[0])
            value = row[1].get(field)
            if value is None:
                return (1, "")
            return (0, value)

        if self._orders:
            rows.sort(key=lambda row: tuple(sort_value(row, field) for field in self._orders))
        if isinstance(self._start, dict) and "__name__" in self._start:
            cursor_id = str(self._start["__name__"])
            rows = [row for row in rows if row[0] > cursor_id]
        elif self._start is not None:
            cursor_id = str(getattr(self._start, "id", self._start))
            index = next((i + 1 for i, row in enumerate(rows) if row[0] == cursor_id), None)
            if index is not None:
                rows = rows[index:]
        if self._limit is not None:
            rows = rows[: self._limit]
        snaps = []
        for doc_id, data in rows:
            if self._select in ([], ["__name__"]):
                projected = {}
            elif self._select:
                projected = {key: data[key] for key in self._select if key in data}
            else:
                projected = data
            snaps.append(Snap(doc_id, projected))
        return snaps


class Batch:
    def __init__(self, db: "DB"):
        self.db = db
        self.ops = []

    def set(self, ref: Ref, data: dict):
        self.ops.append(("set", ref.collection_name, ref.id, copy.deepcopy(data)))

    def delete(self, ref: Ref):
        self.ops.append(("delete", ref.collection_name, ref.id, None))

    def commit(self):
        if self.db.fail_commit:
            raise RuntimeError("commit_failed")
        for kind, collection, doc_id, data in self.ops:
            bucket = self.db.docs.setdefault(collection, {})
            if kind == "set":
                bucket[doc_id] = data
            else:
                bucket.pop(doc_id, None)
        self.db.commits.append(list(self.ops))
        if self.db.clock is not None and self.db.advance_on_commit:
            self.db.clock.now += self.db.advance_on_commit


class Col:
    def __init__(self, db: "DB", name: str):
        self.db = db
        self.id = name

    def document(self, doc_id: str) -> Ref:
        return Ref(self.db, self.id, str(doc_id))

    def _query(self) -> Query:
        items = [(doc_id, copy.deepcopy(data)) for doc_id, data in self.db.docs.get(self.id, {}).items()]
        return Query(items, self.db)

    def where(self, field=None, op=None, value=None, *, filter=None):
        return self._query().where(field, op, value, filter=filter)

    def order_by(self, field):
        return self._query().order_by(field)

    def limit(self, count):
        return self._query().limit(count)

    def select(self, fields):
        return self._query().select(fields)

    def count(self):
        return Count(len(self.db.docs.get(self.id, {})))


class DB:
    def __init__(self, docs=None):
        self.docs = copy.deepcopy(docs or {})
        self.commits = []
        self.fail_commit = False
        self.fail_filtered = False
        self.fail_id_stream = None
        self.id_streams = 0
        self.clock = None
        self.advance_on_commit = 0

    def collection(self, name: str) -> Col:
        return Col(self, name)

    def collections(self):
        return [Col(self, name) for name in self.docs]

    def batch(self):
        return Batch(self)


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


def _safe_field(entry: dict) -> str:
    keep = entry.get("keep")
    if keep:
        for key in keep:
            if key not in set(entry.get("drop") or ()) and not str(key).endswith("LowerCase"):
                return key
    return "status"


class SpecTests(unittest.TestCase):
    def test_spec_covers_the_plan_and_unknown_collections_block(self):
        self.assertEqual(set(PLAN_COLLECTIONS), set(spec.COLLECTIONS))
        for name in PLAN_COLLECTIONS:
            entry = spec.spec_for(name)
            self.assertIn(entry["class"], {"safe", "mirror", "block"}, name)
            self.assertIn(entry["reconcile"], {"daily", "weekly", "monthly"}, name)
            self.assertIn("keep", entry)
            self.assertIn("transform", entry)
            self.assertIn("watermark", entry)
        unknown = spec.spec_for("brand_new_collection")
        self.assertEqual(unknown["class"], "block")
        self.assertTrue(unknown.get("unclassified"))
        self.assertIsNone(unknown["watermark"])

    def test_watermark_fields_match_the_verified_table(self):
        for name, expected in WATERMARKS.items():
            self.assertEqual(spec.COLLECTIONS[name]["watermark"], expected, name)
        for name, entry in spec.COLLECTIONS.items():
            if name not in WATERMARKS:
                self.assertIsNone(entry["watermark"], name)

    def test_reconcile_cadence(self):
        for name, entry in spec.COLLECTIONS.items():
            if entry["class"] == "block":
                continue
            if name in DAILY:
                self.assertEqual(entry["reconcile"], "daily", name)
            elif name in WEEKLY:
                self.assertEqual(entry["reconcile"], "weekly", name)
            else:
                self.assertEqual(entry["reconcile"], "monthly", name)

    def test_new_warehouse_collections_are_safe_passthrough(self):
        for name in spec.NEW_SAFE:
            entry = spec.COLLECTIONS[name]
            self.assertEqual(entry["class"], "safe", name)
            self.assertIsNone(entry["keep"])
            self.assertIsNone(entry["transform"])

    def test_recruiting_collections_are_closed_keep_lists_without_applicant_pii(self):
        pii = ("name", "email", "emails", "phone", "phones", "phoneE164", "street", "address", "zip", "state",
               "resumeRefs", "resume", "payload", "screenerQA", "dedupeKeys", "tags", "body")
        self.assertEqual(set(spec.RECRUITING_KEEP), {n for n in spec.COLLECTIONS if n.startswith("recruiting_")})
        for name, keep in spec.RECRUITING_KEEP.items():
            entry = spec.COLLECTIONS[name]
            self.assertEqual(entry["class"], "mirror", name)
            self.assertEqual(entry["keep"], keep, name)
            for key in pii:
                self.assertNotIn(key, keep, name)
                self.assertTrue(spec.dropped_key(entry, key), name + ":" + key)
            for key in keep:
                self.assertFalse(spec.dropped_key(entry, key), name + ":" + key)
                for word in ("name", "email", "phone", "address", "street", "zip", "resume"):
                    self.assertNotIn(word, key.lower().replace("job_title", "").replace("zoho_candidate_id", ""), name + ":" + key)

    def test_custom_field_allowlist_is_the_plan_list(self):
        self.assertEqual(len(spec.CUSTOM_FIELD_IDS), 42)
        self.assertIn("P9oBjgbZjJdeE0OkBj9T", spec.CUSTOM_FIELD_IDS)
        self.assertEqual(spec.CUSTOM_FIELD_ALLOWLIST["P9oBjgbZjJdeE0OkBj9T"], "Date Sold")

    def test_each_mirror_transform_drops_its_drop_list(self):
        for name, entry in spec.COLLECTIONS.items():
            if entry["class"] != "mirror":
                continue
            original = {_safe_field(entry): "kept"}
            for field in entry["drop"]:
                original[field] = "drop-me"
            for prefix in entry.get("drop_prefix") or ():
                original[prefix + "Lat"] = "drop-me"
            for suffix in entry.get("drop_suffix") or ():
                original["email" + suffix] = "drop-me"
            if name == "web_funnel_named_fills_v1":
                original["landingPage"] = "https://www.happyslr.com/estimate?utm_id=99&fbclid=1&email=a@b.com"
            if name == "raydar_leads_v1":
                original["lat"] = 42.6
                original["lng"] = -5.6
                original["dispositionHistory"] = [
                    {
                        "disposition": "sat",
                        "timestamp": "2026-12-01T00:00:00Z",
                        "userId": "rep-1",
                        "notes": "homeowner said no",
                        "phone": "415-555-0199",
                    }
                ]
            if name in {"ghl_opportunities_v2", "ghl_opportunity_cycles_v1"}:
                original["contactId"] = "contact-1"
                original["attributions"] = [
                    {"utmSource": "google", "url": "https://secret.example/a@b.com", "referrer": "https://ref"}
                ]
                original["customFields"] = [
                    {"id": "P9oBjgbZjJdeE0OkBj9T", "value": "2026-12-01", "email": "a@b.com"},
                    {"id": "NOT_ALLOWED_NOTES", "value": "call them at 415-555-0199"},
                ]
            if name == "ghl_contacts_v2":
                original["attributionSource"] = {"utmSource": "fb", "email": "a@b.com", "sessionSource": "Paid"}
                original["customFields"] = [{"id": "NOT_ALLOWED_NOTES", "value": "secret"}]
            if name == "monday_projects_v1":
                original["boardId"] = "board-1"
                original["columnValues"] = [
                    {"id": "status", "type": "status", "text": "Won", "value": "a@b.com"},
                    {"id": "email_col", "type": "email", "text": "a@b.com"},
                ]
                original["columnText"] = {"status": "Won", "email_col": "a@b.com"}
            ctx = {"monday_column_types": {"board-1": {"status": "status", "email_col": "email"}}}
            projected = spec.mirror_doc(entry, original, ctx)
            blob = json.dumps(projected, default=str)
            for field in entry["drop"]:
                self.assertNotIn(field, projected, name)
            for prefix in entry.get("drop_prefix") or ():
                self.assertFalse(any(str(key).startswith(prefix) for key in projected), name)
            self.assertNotIn("drop-me", blob, name)
            self.assertNotIn("a@b.com", blob, name)
            self.assertNotIn("415-555-0199", blob, name)
            if entry["keep"] is not None and _safe_field(entry) in original:
                if _safe_field(entry) in {"columnValues", "columnText", "customFields", "attributions"}:
                    continue
                self.assertIn(_safe_field(entry), projected, name)

    def test_geohash_precision_5_and_named_fill_path(self):
        self.assertEqual(spec.geohash_encode(42.6, -5.6, 5), "ezs42")
        entry = spec.COLLECTIONS["web_funnel_named_fills_v1"]
        projected = spec.mirror_doc(
            entry,
            {
                "leadId": "lead-1",
                "landingPage": "https://www.happyslr.com/estimate?utm_id=99&fbclid=abc&gclid=def&email=person@example.com",
                "name": "Pat Homeowner",
                "email": "person@example.com",
            },
        )
        self.assertEqual(projected["landing_path"], "/estimate")
        self.assertEqual(projected["utm_id"], "99")
        self.assertTrue(projected["has_fbclid"])
        self.assertTrue(projected["has_gclid"])
        self.assertNotIn("landingPage", projected)
        self.assertNotIn("person@example.com", json.dumps(projected))
        self.assertEqual(spec.mirror_doc(spec.COLLECTIONS["raydar_leads_v1"], {"lat": 42.6, "lng": -5.6, "status": "open"})["geo_cell"], "ezs42")

    def test_validator_catches_email_and_phone_in_an_allowed_field(self):
        contact = spec.COLLECTIONS["ghl_contacts_v2"]
        emailed = spec.mirror_doc(contact, {"id": "c1", "source": "person@example.com", "email": "hidden@example.com"})
        self.assertEqual(spec.find_violations(contact, emailed), ["source"])
        phoned = spec.mirror_doc(contact, {"id": "c1", "source": "call (415) 555-0134", "phone": "415-555-0199"})
        self.assertEqual(spec.find_violations(contact, phoned), ["source"])
        self.assertEqual(spec.find_violations(contact, {"id": "c1", "source": "website"}), [])
        kixie = spec.COLLECTIONS["kixie_calls"]
        allowed_id = spec.mirror_doc(kixie, {"callid": "4155550134", "direction": "inbound", "agentName": "Sam"})
        self.assertEqual(spec.find_violations(kixie, allowed_id), [])
        extra = dict(allowed_id)
        extra["email"] = "person@example.com"
        self.assertIn("email", spec.find_violations(kixie, extra))

    def test_shift_watermark_moves_back_two_hours_and_not_backwards(self):
        shifted = engine.shift_watermark("2026-12-09T15:00:00.000Z", "iso_string")
        self.assertEqual(shifted, "2026-12-09T13:00:00.000Z")
        moment = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(engine.shift_watermark(moment, "timestamp"), moment - timedelta(hours=2))
        self.assertEqual(engine.shift_watermark(1_700_000_000_000, "epoch_ms"), 1_700_000_000_000 - 7_200_000)
        current = "2026-12-09T15:00:00.000Z"
        self.assertEqual(engine.pick_newer(current, "2026-12-01T00:00:00.000Z", "iso_string"), current)


class MirrorRunTests(unittest.TestCase):
    def test_watermark_advances_only_after_pages_commit(self):
        source = DB(
            {
                "ghl_opportunities_v2": {
                    "opp-1": {
                        "updatedAt": "2026-12-09T15:00:00.000Z",
                        "contactId": "contact-1",
                        "status": "open",
                        "name": "Pat Homeowner",
                        "email": "person@example.com",
                        "contact": {"phone": "415-555-0199"},
                    }
                }
            }
        )
        analyst = DB({"_mirror_state": {"ghl_opportunities_v2": {"watermark": "2026-12-01T00:00:00.000Z"}}})
        options = engine.RunOptions(collections=("ghl_opportunities_v2",))
        result = engine.run_mirror(source, analyst, options)
        stored = analyst.docs["ghl_opportunities_v2"]["opp-1"]
        self.assertEqual(stored["contactId"], "contact-1")
        self.assertNotIn("name", stored)
        self.assertNotIn("email", stored)
        self.assertNotIn("contact", stored)
        self.assertIn("_mirrored_at", stored)
        self.assertEqual(
            analyst.docs["_mirror_state"]["ghl_opportunities_v2"]["watermark"],
            "2026-12-09T15:00:00.000Z",
        )
        self.assertEqual(source.commits, [])
        self.assertEqual(result["collections"]["ghl_opportunities_v2"]["written"], 1)

        failed = DB(
            {
                "_mirror_state": {
                    "ghl_opportunities_v2": {"watermark": "2026-12-01T00:00:00.000Z"}
                }
            }
        )
        source.fail_filtered = True
        source.commits.clear()
        failed_options = engine.RunOptions(collections=("ghl_opportunities_v2",), reconcile=True)
        failed_result = engine.run_mirror(source, failed, failed_options)
        self.assertEqual(
            failed.docs["_mirror_state"]["ghl_opportunities_v2"]["watermark"],
            "2026-12-01T00:00:00.000Z",
        )
        self.assertNotIn("ghl_opportunities_v2", failed.docs)
        self.assertTrue(failed_result["collections"]["ghl_opportunities_v2"]["page_failed"])
        self.assertEqual(failed_result["reconcile"].get("_skipped"), "page_failure")
        self.assertEqual(source.commits, [])

    def test_reconcile_does_not_delete_after_a_partial_listing(self):
        original = engine.PAGE_SIZE
        original_ids = engine.ID_PAGE_SIZE
        engine.PAGE_SIZE = 2
        engine.ID_PAGE_SIZE = 2
        try:
            source_docs = {
                "roster_people_v1": {
                    "p1": {"person_key": "p1", "name": "Alex"},
                    "p2": {"person_key": "p2", "name": "Blair"},
                    "p3": {"person_key": "p3", "name": "Casey"},
                    "p4": {"person_key": "p4", "name": "Drew"},
                    "p5": {"person_key": "p5", "name": "Eden"},
                }
            }
            source = DB(source_docs)
            source.fail_id_stream = 2
            analyst = DB(
                {
                    "roster_people_v1": {
                        "p1": {"person_key": "p1"},
                        "orphan": {"person_key": "gone"},
                    }
                }
            )
            options = engine.RunOptions(collections=("roster_people_v1",), reconcile=True)
            result = engine.run_mirror(source, analyst, options)
            self.assertEqual(result["reconcile"]["roster_people_v1"]["skipped"], "partial_listing")
            self.assertIn("orphan", analyst.docs["roster_people_v1"])
            self.assertEqual(source.commits, [])
            self.assertFalse(any(op[0] == "delete" for batch in analyst.commits for op in batch))
        finally:
            engine.PAGE_SIZE = original
            engine.ID_PAGE_SIZE = original_ids

    def test_reconcile_deletes_analyst_only_ids(self):
        source = DB({"roster_people_v1": {"p1": {"person_key": "p1", "name": "Alex", "email": "a@b.com"}}})
        analyst = DB(
            {
                "roster_people_v1": {
                    "p1": {"person_key": "p1"},
                    "orphan": {"person_key": "gone"},
                }
            }
        )
        options = engine.RunOptions(collections=("roster_people_v1",), reconcile=True)
        result = engine.run_mirror(source, analyst, options)
        self.assertEqual(result["reconcile"]["roster_people_v1"]["deleted"], 1)
        self.assertNotIn("orphan", analyst.docs["roster_people_v1"])
        self.assertIn("p1", analyst.docs["roster_people_v1"])
        self.assertNotIn("email", analyst.docs["roster_people_v1"]["p1"])
        self.assertEqual(source.commits, [])

    def test_hourly_collection_filter_does_not_reconcile(self):
        sunday = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(sunday.astimezone(ZoneInfo("America/Phoenix")).weekday(), 6)
        source = DB()
        analyst = DB({"kixie_calls": {"orphan": {"callid": "1"}}})
        options = engine.RunOptions(
            collections=("kixie_calls",),
            reconcile=False,
        )
        result = engine.run_mirror(source, analyst, options, now=sunday)
        self.assertEqual(result["reconcile"], {})
        self.assertIn("orphan", analyst.docs["kixie_calls"])
        self.assertEqual(source.commits, [])

    def test_full_backfill_saves_cursor_and_does_not_publish_watermark_early(self):
        original = engine.PAGE_SIZE
        engine.PAGE_SIZE = 1
        clock = Clock()
        source = DB(
            {
                "ghl_opportunities_v2": {
                    "a": {"updatedAt": "2026-12-09T18:00:00.000Z", "contactId": "c-a", "status": "open"},
                    "b": {"updatedAt": "2026-12-01T00:00:00.000Z", "contactId": "c-b", "status": "open"},
                    "c": {"updatedAt": "2026-12-02T00:00:00.000Z", "contactId": "c-c", "status": "open"},
                }
            }
        )
        analyst = DB()
        analyst.clock = clock
        analyst.advance_on_commit = 100
        options = engine.RunOptions(collections=("ghl_opportunities_v2",), full=True, deadline_s=80)
        try:
            first = engine.run_mirror(source, analyst, options, clock=clock)
            state = analyst.docs["_mirror_state"]["ghl_opportunities_v2"]
            self.assertEqual(state.get("backfill_cursor"), "a")
            self.assertNotIn("watermark", state)
            self.assertEqual(first["collections"]["ghl_opportunities_v2"].get("backfill_cursor"), "a")
            self.assertEqual(source.commits, [])
            clock.now = 0
            analyst.advance_on_commit = 0
            engine.run_mirror(source, analyst, options, clock=clock)
            finished = analyst.docs["_mirror_state"]["ghl_opportunities_v2"]
            self.assertTrue(finished.get("backfill_done"))
            self.assertNotIn("backfill_cursor", finished)
            # Handoff is the backfill start minus a margin, never later than the newest value seen.
            self.assertLessEqual(finished["watermark"], "2026-12-09T18:00:00.000Z")
            self.assertNotIn("backfill_started_at", finished)
            self.assertEqual(set(analyst.docs["ghl_opportunities_v2"]), {"a", "b", "c"})
        finally:
            engine.PAGE_SIZE = original

    def test_pii_skip_logs_field_path_only(self):
        source = DB(
            {
                "ghl_contacts_v2": {
                    "contact1": {
                        "id": "contact1",
                        "dateUpdated": "2026-12-09T15:00:00.000Z",
                        "source": "secret-person@example.com",
                        "email": "secret-person@example.com",
                        "phone": "415-555-0199",
                    }
                }
            }
        )
        analyst = DB(
            {"_mirror_state": {"ghl_contacts_v2": {"watermark": "2026-12-01T00:00:00.000Z"}}}
        )
        options = engine.RunOptions(collections=("ghl_contacts_v2",))
        buf = StringIO()
        with redirect_stdout(buf):
            result = engine.run_mirror(source, analyst, options)
        logs = buf.getvalue()
        self.assertIn("ghl_contacts_v2/contact1/source", logs)
        self.assertNotIn("secret-person@example.com", logs)
        self.assertNotIn("415-555-0199", logs)
        self.assertEqual(result["status"], "degraded")
        self.assertNotIn("ghl_contacts_v2", analyst.docs)
        self.assertEqual(source.commits, [])

    def test_unknown_collection_is_logged_and_not_copied(self):
        source = DB({"zz_new_collection": {"secret": "person@example.com"}, "ghl_pipelines_v2": {"pipe": {"name": "Solar"}}})
        analyst = DB()
        options = engine.RunOptions(dry_run=True)
        buf = StringIO()
        with redirect_stdout(buf):
            result = engine.run_mirror(source, analyst, options)
        self.assertIn("unclassified: zz_new_collection", buf.getvalue())
        self.assertIn("zz_new_collection", result["unclassified"])
        self.assertNotIn("person@example.com", buf.getvalue())
        self.assertEqual(analyst.commits, [])
        self.assertEqual(source.commits, [])

    def test_dry_run_reports_keys_without_writes(self):
        source = DB(
            {
                "web_funnel_named_fills_v1": {
                    "fill-1": {
                        "leadId": "fill-1",
                        "landingPage": "https://www.happyslr.com/estimate?fbclid=1",
                        "email": "person@example.com",
                        "phone": "415-555-0199",
                    }
                }
            }
        )
        analyst = DB()
        options = engine.RunOptions(collections=("web_funnel_named_fills_v1",), dry_run=True)
        result = engine.run_mirror(source, analyst, options)
        outcome = result["collections"]["web_funnel_named_fills_v1"]
        self.assertEqual(outcome["pii_output_keys"], [])
        self.assertIn("leadId", outcome["output_keys"])
        self.assertIn("landing_path", outcome["output_keys"])
        self.assertNotIn("email", outcome["output_keys"])
        self.assertNotIn("landingPage", outcome["output_keys"])
        self.assertEqual(analyst.commits, [])
        self.assertEqual(source.commits, [])


class SourceGuardTests(unittest.TestCase):
    def test_writes_target_analyst_and_not_happy_solar(self):
        src = ENGINE_PATH.read_text(encoding="utf-8")
        route_src = ROUTE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("FIREBASE_SERVICE_ACCOUNT_JSON", src + route_src)
        self.assertNotIn("FIRESTORE_DATABASE_ID", src + route_src)
        self.assertIn('READ_DATABASE = "happy-solar"', src)
        self.assertIn('WRITE_DATABASE = "analyst"', src)
        tree = ast.parse(src)
        parents = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent

        def owner(node):
            cur = node
            while cur is not None and not isinstance(cur, ast.FunctionDef):
                cur = parents.get(cur)
            return cur.name if isinstance(cur, ast.FunctionDef) else ""

        writes = {"set": [], "delete": [], "update": []}
        streams = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            attr = node.func.attr
            if attr in writes:
                writes[attr].append(owner(node))
            if attr == "stream":
                line = src.splitlines()[node.lineno - 1]
                streams.append((owner(node), line))
        self.assertEqual(set(writes["set"]), {"commit_analyst_writes"})
        self.assertEqual(set(writes["delete"]), {"delete_analyst_docs"})
        self.assertEqual(writes["update"], [])
        for name, line in streams:
            if "full" in name or "reconcile" in name:
                continue
            self.assertIn(".limit(", line, line)

    def test_route_requires_cron_secret_and_kill_switch(self):
        self.assertIn("CRON_SECRET", ENGINE_PATH.read_text(encoding="utf-8"))
        self.assertIn("ANALYST_MIRROR_ENABLED", ENGINE_PATH.read_text(encoding="utf-8"))
        with patch.dict("os.environ", {"CRON_SECRET": "sekret", "ANALYST_MIRROR_ENABLED": "false"}, clear=False):
            status, body = route.handle_request({"Authorization": "Bearer sekret"}, "dry_run=1")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"skipped": "disabled"})
        with patch.dict("os.environ", {"CRON_SECRET": "sekret", "ANALYST_MIRROR_ENABLED": "true"}, clear=False):
            status, body = route.handle_request({}, "")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_vercel_schedule_and_duration(self):
        vercel = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
        crons = vercel["crons"]
        paths = [item["path"] for item in crons]
        self.assertIn("/api/warm_cache", paths)
        self.assertIn("/api/analyst_mirror", paths)
        daily = next(item for item in crons if item["path"] == "/api/analyst_mirror")
        self.assertEqual(daily["schedule"], "15 13 * * *")
        hourly = next(item for item in crons if item["path"].startswith("/api/analyst_mirror?collections=ghl_"))
        self.assertEqual(hourly["schedule"], "5 * * * *")
        self.assertIn("ghl_opportunities_v2", hourly["path"])
        self.assertNotIn("reconcile", hourly["path"])
        function = vercel["functions"]["api/analyst_mirror.py"]
        self.assertGreaterEqual(function["maxDuration"], 90)
        self.assertEqual(function["includeFiles"], "api/**")


class QaFixTests(unittest.TestCase):
    def test_doc_ids_keyed_by_phone_or_email_are_flagged(self):
        self.assertTrue(spec.doc_id_has_pii("kixie_calls", "+15855550100_1733700000000"))
        self.assertTrue(spec.doc_id_has_pii("web_funnel_calculator_leads_v1", "phone_5855550100"))
        self.assertTrue(spec.doc_id_has_pii("leads", "someone@example.com"))
        self.assertFalse(spec.doc_id_has_pii("ghl_empower_stage_events", "a1b234cd5e6789012345"))
        self.assertFalse(spec.doc_id_has_pii("raydar_leads_v1", "12a34b56-cd78-9e01-ab23-4567890123c4"))
        self.assertFalse(spec.doc_id_has_pii("monday_projects_v1", "18123456789"))

    def test_enerflo_sync_drops_match_evidence(self):
        entry = spec.spec_for("enerflo_project_sync_v1")
        doc = {"result": {"ok": True, "matchScore": 9, "matchedName": "X Y", "matchedAddress": "1 Main St", "matchedPhone": "5855550100", "opportunityId": "o1", "homeowner": "Z"}, "customerName": "Q"}
        out = spec.mirror_doc(entry, doc, {})
        self.assertEqual(set(out["result"]), {"ok", "matchScore", "opportunityId"})
        self.assertEqual(spec.find_violations(entry, out), [])

    def test_web_funnel_daily_drops_test_identifiers(self):
        entry = spec.spec_for("web_funnel_daily_v1")
        doc = {"filters": {"test_address": "1 Main St", "test_address_grain": "x", "test_traffic": ["a@b.co"], "hosts": ["h"]}, "dropped": {"test_address": 2, "bots": 1}, "visits": 3, "sessions": 4}
        out = spec.mirror_doc(entry, doc, {})
        self.assertEqual(out["filters"], {"hosts": ["h"]})
        self.assertEqual(out["dropped"], {"bots": 1})
        self.assertNotIn("visits", out)  # closed keep list
        self.assertEqual(out["sessions"], 4)

    def test_web_funnel_daily_mirrors_labeled_ga4_and_lead_counts(self):
        entry = spec.spec_for("web_funnel_daily_v1")
        out = spec.mirror_doc(entry, {"date": "2026-12-03", "ga4_form_submits": 0, "leads_named_fills": 2, "completed_forms": 0}, {})
        self.assertEqual(out["ga4_form_submits"], 0)
        self.assertEqual(out["leads_named_fills"], 2)

    def test_frozen_keep_lists_drop_unknown_new_fields(self):
        for name in spec.FROZEN_KEEP:
            entry = spec.spec_for(name)
            self.assertIsNotNone(entry["keep"], name)
            self.assertTrue(spec.dropped_key(entry, "customerName"), name)
            self.assertTrue(spec.dropped_key(entry, "address"), name)

    def test_numeric_ids_inside_lists_are_not_phone_hits(self):
        entry = spec.spec_for("ghl_opportunities_v2")
        doc = {"stageTime": {"stages": [{"stageId": "1234567890"}]}}
        self.assertEqual(spec.find_violations(entry, doc), [])
        self.assertEqual(spec.find_violations(spec.spec_for("goals_monthly_v1"), {"x": ["585-555-0100"]}), ["x.0"])

    def test_monday_identifying_titles_are_excluded(self):
        self.assertTrue(spec.MONDAY_EXCLUDED_TITLE_RE.search("Meter Number 1"))
        self.assertFalse(spec.MONDAY_EXCLUDED_TITLE_RE.search("S-Rep"))

    def test_monday_text_drops_staff_emails_and_phone_shaped_numbers(self):
        self.assertEqual(spec.clean_monday_text("Pat Rep, pat@example.com"), "Pat Rep")
        self.assertIsNone(spec.clean_monday_text("5855550100"))
        self.assertEqual(spec.clean_monday_text("42"), "42")

    def test_commits_are_chunked(self):
        commits = []

        class Batch:
            def __init__(self):
                self.ops = []
            def set(self, ref, data):
                self.ops.append(ref)
            def commit(self):
                commits.append(len(self.ops))

        class Col:
            def document(self, doc_id):
                return doc_id

        class Db:
            def batch(self):
                return Batch()
            def collection(self, name):
                return Col()

        engine.commit_analyst_writes(Db(), "x", [(str(i), {}) for i in range(250)])
        self.assertEqual(commits, [100, 100, 50])

    def test_monday_mixed_watermark_refreshes_timestamp_docs(self):
        old_str = "2026-07-07T10:00:00.000000+00:00"
        source = DB({"monday_projects_v1": {
            "s1": {"boardId": "b", "syncedAt": old_str, "state": "a"},
            "t1": {"boardId": "b", "syncedAt": datetime(2026, 7, 2, tzinfo=timezone.utc), "state": "old"},
        }})
        analyst = DB({"_mirror_state": {"monday_projects_v1": {"watermark": "2026-07-08T17:40:59.315330+00:00", "backfill_done": True}}})
        # A Timestamp-typed doc changes after the watermark.
        source.docs["monday_projects_v1"]["t1"] = {"boardId": "b", "syncedAt": datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc), "state": "new"}
        engine.run_mirror(source, analyst, engine.RunOptions(collections=("monday_projects_v1",)))
        self.assertEqual(analyst.docs["monday_projects_v1"]["t1"]["state"], "new")
        wm = analyst.docs["_mirror_state"]["monday_projects_v1"]["watermark"]
        self.assertTrue(str(wm).startswith("2026-12-09T08:00:00"), wm)
        self.assertTrue(str(wm).endswith("+00:00"), wm)

    def test_ghl_users_full_overwrite_each_run(self):
        self.assertIsNone(spec.spec_for("ghl_users_v2")["watermark"])
        source = DB({"ghl_users_v2": {"u1": {"id": "u1", "name": "New Name", "email": "x@example.com"}}})
        analyst = DB({"ghl_users_v2": {"u1": {"id": "u1", "name": "Old Name"}}, "_mirror_state": {"ghl_users_v2": {"backfill_done": True}}})
        engine.run_mirror(source, analyst, engine.RunOptions(collections=("ghl_users_v2",)))
        self.assertEqual(analyst.docs["ghl_users_v2"]["u1"]["name"], "New Name")
        self.assertNotIn("email", analyst.docs["ghl_users_v2"]["u1"])

    def test_reconcile_listing_stops_at_deadline(self):
        with self.assertRaises(engine.ListingFailed):
            engine.collect_ids(object(), lambda: True)


if __name__ == "__main__":
    unittest.main()
