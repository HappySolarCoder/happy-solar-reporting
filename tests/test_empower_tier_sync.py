# -*- coding: utf-8 -*-

"""Approved Income Tier -> opportunity Empower Tier. Synthetic fixtures only.

The opportunity field is written through the existing shadow sync. A blank or
unmapped portal tier is omitted, so an opportunity value already stored is
left alone. These tests must not open a live GoHighLevel request.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))

import empower_ghl_sync  # noqa: E402
from metrics.empower_ids import (  # noqa: E402
    EMPOWER_PIPELINE_ID,
    EMPOWER_TIER_OPTIONS,
    FIELD_EMPOWER_TIER,
    FIELD_EMPOWER_YES,
    GHL_STAGE_ID_BY_NAME,
)

run_shadow_sync = empower_ghl_sync.run_shadow_sync


PHOENIX = ZoneInfo("America/Phoenix")
NOW = datetime(2026, 12, 10, 9, 25, tzinfo=PHOENIX)
TODAY = NOW.date()
# Contact custom field of the same display name. The sync must not write it.
CONTACT_EMPOWER_TIER = "qB7rjZU70B1K4f1uvUOz"
OPP_ID = "opp-tier"
ENROLLMENT_ID = "E-TIER"
_SAVED_GHL_KEY = None
_GHL_PATCHES = []


def _block_live_ghl(*_args, **_kwargs):
    raise AssertionError("tests must not open a live GHL request")


def setUpModule():
    global _SAVED_GHL_KEY
    _SAVED_GHL_KEY = os.environ.pop("GHL_API_KEY", None)
    _GHL_PATCHES.append(patch("urllib.request.urlopen", _block_live_ghl))
    for item in _GHL_PATCHES:
        item.start()


def tearDownModule():
    while _GHL_PATCHES:
        _GHL_PATCHES.pop().stop()
    if _SAVED_GHL_KEY is None:
        os.environ.pop("GHL_API_KEY", None)
    else:
        os.environ["GHL_API_KEY"] = _SAVED_GHL_KEY


def _project(tier, **extra):
    row = {
        "id": ENROLLMENT_ID,
        "customer": "Tier Sample",
        "status": "Open",
        "step": "Workscope Submission",
        "stepStatus": "New",
        "onTodo": True,
        "program": "EmPower+",
        "installer": "",
        "tier": tier,
    }
    row.update(extra)
    return row


def _opp(custom_fields):
    return {
        "id": OPP_ID,
        "pipelineId": EMPOWER_PIPELINE_ID,
        "contactId": "c-tier",
        "status": "open",
        "pipelineStageId": GHL_STAGE_ID_BY_NAME["Workscope Submission"],
        "customFields": custom_fields,
        "pipeline_name": "Empower+",
    }


def _link():
    return {
        "enrollment_id": ENROLLMENT_ID,
        "opp_id": OPP_ID,
        "pipeline_id": EMPOWER_PIPELINE_ID,
        "status": "linked",
        "confidence": "exact",
        "method": "id",
        "other_pipeline": False,
    }


def _matching_fields(project, opp_tier):
    """Every allowed field already equal, except Empower Tier is opp_tier.

    An empty opp_tier leaves the field off the opportunity.
    """
    desired = empower_ghl_sync.desired_fields(project, None, stall="", today=TODAY)
    fields = [
        {"id": field_id, "fieldValueString": value}
        for field_id, value in desired.items()
        if field_id != FIELD_EMPOWER_TIER
    ]
    if opp_tier:
        fields.append({"id": FIELD_EMPOWER_TIER, "fieldValue": opp_tier})
    return fields


def _plan(project, opp_tier, *, client=None, dry_run=True):
    return run_shadow_sync(
        [project],
        [_opp(_matching_fields(project, opp_tier))],
        existing_links={ENROLLMENT_ID: _link()},
        now=NOW,
        dry_run=dry_run,
        client=client,
    )


def _tier_values(body):
    rows = body.get("customFields") or []
    return [row for row in rows if row.get("id") == FIELD_EMPOWER_TIER]


class EmpowerTierMappingTests(unittest.TestCase):
    def test_field_id_is_the_opportunity_field_and_is_writable(self):
        self.assertEqual(FIELD_EMPOWER_TIER, "iAnc1oufbV4g8NEIZfDu")
        self.assertIn(FIELD_EMPOWER_TIER, empower_ghl_sync.WRITABLE_FIELD_IDS)
        self.assertIn(FIELD_EMPOWER_TIER, empower_ghl_sync.WRITABLE_FIELDS)
        self.assertNotIn(FIELD_EMPOWER_TIER, empower_ghl_sync.NEVER_WRITE_FIELD_IDS)
        self.assertNotEqual(FIELD_EMPOWER_TIER, CONTACT_EMPOWER_TIER)
        self.assertNotIn(CONTACT_EMPOWER_TIER, empower_ghl_sync.WRITABLE_FIELD_IDS)
        self.assertEqual(EMPOWER_TIER_OPTIONS, ("Tier 1", "Tier 3"))
        sync_source = (API / "empower_ghl_sync.py").read_text(encoding="utf-8")
        ids_source = (API / "metrics" / "empower_ids.py").read_text(encoding="utf-8")
        self.assertNotIn(CONTACT_EMPOWER_TIER, sync_source)
        self.assertNotIn(CONTACT_EMPOWER_TIER, ids_source)

    def test_portal_labels_and_option_spellings_map(self):
        cases = {
            "Tier I - Low Income": "Tier 1",
            "Tier III - Moderate Income": "Tier 3",
            "Tier 1": "Tier 1",
            "Tier 3": "Tier 3",
            "Tier I": "Tier 1",
            "Tier III": "Tier 3",
            "tier 1": "Tier 1",
            " tier 3 ": "Tier 3",
            "TIER I": "Tier 1",
            "tier iii": "Tier 3",
            "Tier-I": "Tier 1",
            "tier_III": "Tier 3",
            "  TiEr   1  ": "Tier 1",
            "tier   iii   -   moderate income": "Tier 3",
            "Tier I.": "Tier 1",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(empower_ghl_sync.empower_tier_option(raw), expected)

    def test_unknown_and_blank_portal_tiers_map_to_nothing(self):
        for raw in (
            "",
            "   ",
            None,
            "Tier II",
            "Tier II - Something",
            "Tier 2",
            "Tier IV",
            "Tier 13",
            "Tier 10",
            "EmPower+ - Low Income",
            "Market Rate",
            "unknown",
            "Low Income",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(empower_ghl_sync.empower_tier_option(raw), "")

    def test_desired_fields_include_only_a_mapped_tier(self):
        mapped = empower_ghl_sync.desired_fields(
            _project("Tier I - Low Income"), None, stall="ignored", today=TODAY
        )
        self.assertEqual(mapped[FIELD_EMPOWER_TIER], "Tier 1")
        self.assertNotIn(FIELD_EMPOWER_YES, mapped)
        blank = empower_ghl_sync.desired_fields(_project(""), None, stall="", today=TODAY)
        self.assertNotIn(FIELD_EMPOWER_TIER, blank)
        unknown = empower_ghl_sync.desired_fields(_project("Tier II"), None, stall="", today=TODAY)
        self.assertNotIn(FIELD_EMPOWER_TIER, unknown)
        legacy = empower_ghl_sync.desired_fields(
            _project("EmPower+ - Low Income"), None, stall="", today=TODAY
        )
        self.assertNotIn(FIELD_EMPOWER_TIER, legacy)


class EmpowerTierWriteRuleTests(unittest.TestCase):
    def setUp(self):
        for name in (
            "EMPOWER_AUTO_CREATE_OPPS",
            "EMPOWER_FORWARD_STAGE_MOVES",
            "EMPOWER_SHADOW_SYNC_ON_INGEST",
        ):
            os.environ.pop(name, None)

    def test_empty_or_unmapped_portal_tier_leaves_the_opp_value(self):
        for portal, current in (("", "Tier 1"), ("   ", "Tier 3"), ("Tier II", "Tier 1"), (None, "Tier 3")):
            with self.subTest(portal=portal, current=current):
                project = _project(portal)
                plan = _plan(project, current)
                self.assertEqual(plan["puts"], [])
                self.assertEqual(plan["tierChanges"], [])
                desired = empower_ghl_sync.desired_fields(project, None, stall="", today=TODAY)
                self.assertNotIn(FIELD_EMPOWER_TIER, desired)
                changes = empower_ghl_sync.changed_custom_fields(
                    {FIELD_EMPOWER_TIER: current},
                    desired,
                )
                self.assertNotIn(FIELD_EMPOWER_TIER, {row["id"] for row in changes})

    def test_different_mapped_tier_updates_the_opp(self):
        plan = _plan(_project("Tier III - Moderate Income"), "Tier 1")
        self.assertEqual(len(plan["puts"]), 1)
        put = plan["puts"][0]
        body = put["body"]
        self.assertEqual(set(body), {"customFields"})
        self.assertEqual(
            {row["id"]: row["fieldValue"] for row in body["customFields"]},
            {FIELD_EMPOWER_TIER: "Tier 3"},
        )
        self.assertEqual(put["tierChange"], {"from": "Tier 1", "to": "Tier 3", "text": "Tier 1 -> Tier 3"})
        self.assertEqual(
            plan["tierChanges"],
            [
                {
                    "oppId": OPP_ID,
                    "enrollmentId": ENROLLMENT_ID,
                    "from": "Tier 1",
                    "to": "Tier 3",
                    "text": "Tier 1 -> Tier 3",
                }
            ],
        )

    def test_empty_opp_is_set_from_the_portal(self):
        plan = _plan(_project("  tier i - low income  "), "")
        put = plan["puts"][0]
        sent = {row["id"]: row["fieldValue"] for row in put["body"]["customFields"]}
        self.assertEqual(sent, {FIELD_EMPOWER_TIER: "Tier 1"})
        self.assertEqual(put["tierChange"]["from"], "")
        self.assertEqual(put["tierChange"]["to"], "Tier 1")
        self.assertEqual(put["tierChange"]["text"], "(empty) -> Tier 1")
        self.assertEqual(plan["tierChanges"][0]["enrollmentId"], ENROLLMENT_ID)
        self.assertEqual(plan["tierChanges"][0]["oppId"], OPP_ID)

    def test_equal_tier_is_not_written(self):
        for portal, current in (
            ("Tier I - Low Income", "Tier 1"),
            ("Tier 1", "Tier 1"),
            ("Tier III - Moderate Income", "Tier 3"),
            ("Tier 3", "Tier 3"),
            ("Tier I", "Tier I"),
            ("tier 1", "  TIER 1  "),
            ("Tier III", "tier iii"),
        ):
            with self.subTest(portal=portal, current=current):
                plan = _plan(_project(portal), current)
                self.assertEqual(plan["puts"], [])
                self.assertEqual(plan["tierChanges"], [])
                self.assertTrue(
                    empower_ghl_sync._values_match(
                        FIELD_EMPOWER_TIER,
                        current.strip(),
                        empower_ghl_sync.empower_tier_option(portal),
                    )
                )

    def test_closed_and_held_programs_do_not_write_a_tier(self):
        closed = _plan(_project("Tier I - Low Income", status="Cancelled"), "")
        self.assertEqual(closed["puts"], [])
        self.assertEqual(closed["tierChanges"], [])
        comfort = _plan(_project("Tier I - Low Income", program="Comfort Home"), "")
        self.assertEqual(comfort["puts"], [])
        rea = _plan(_project("Tier III - Moderate Income", program="REA"), "")
        self.assertEqual(rea["puts"], [])

    def test_put_body_never_contains_an_empty_tier(self):
        body = empower_ghl_sync.opportunity_put_body(
            [
                {"id": FIELD_EMPOWER_TIER, "fieldValue": ""},
                {"id": FIELD_EMPOWER_TIER, "fieldValue": "   "},
                {"id": FIELD_EMPOWER_TIER, "fieldValue": None},
                {"id": FIELD_EMPOWER_TIER},
                {"id": FIELD_EMPOWER_TIER, "fieldValue": "Tier II"},
                {"id": FIELD_EMPOWER_TIER, "fieldValue": "EmPower+ - Low Income"},
                {"id": CONTACT_EMPOWER_TIER, "fieldValue": "Tier 1"},
                {"id": FIELD_EMPOWER_TIER, "fieldValue": "Tier I - Low Income"},
                {"id": FIELD_EMPOWER_YES, "fieldValue": "Yes"},
            ],
            "",
        )
        self.assertEqual(body, {"customFields": [{"id": FIELD_EMPOWER_TIER, "fieldValue": "Tier 1"}]})
        encoded = json.dumps(body)
        self.assertNotIn(CONTACT_EMPOWER_TIER, encoded)
        self.assertNotIn('""', encoded)
        for row in body["customFields"]:
            self.assertTrue(str(row["fieldValue"]).strip())
            self.assertIn(row["fieldValue"], EMPOWER_TIER_OPTIONS)
        changes = empower_ghl_sync.changed_custom_fields(
            {FIELD_EMPOWER_TIER: "Tier 1"},
            {FIELD_EMPOWER_TIER: ""},
        )
        self.assertEqual(changes, [])
        self.assertEqual(
            empower_ghl_sync.opportunity_put_body(changes, ""),
            {},
        )

    def test_dry_run_shows_the_tier_change_and_does_not_call_ghl(self):
        calls = []

        def client(method, path, body):
            calls.append((method, path, body))
            raise AssertionError(method)

        plan = _plan(_project("Tier III"), "Tier 1", client=client, dry_run=True)
        self.assertTrue(plan["dryRun"])
        self.assertEqual(calls, [])
        self.assertEqual(plan["tierChanges"][0]["text"], "Tier 1 -> Tier 3")
        self.assertNotIn("pipelineStageId", plan["puts"][0]["body"])

    def test_log_line_has_ids_and_tier_values_only(self):
        buf = StringIO()
        with patch.dict(os.environ, {"GHL_API_KEY": "present-test-key"}):
            with redirect_stderr(buf):
                plan = _plan(_project("Tier I - Low Income"), "")
        text = buf.getvalue()
        self.assertIn(f"opp={OPP_ID}", text)
        self.assertIn(f"enrollment={ENROLLMENT_ID}", text)
        self.assertIn("from=", text)
        self.assertIn("to=Tier 1", text)
        self.assertNotIn("present-test-key", text)
        self.assertNotIn("GHL_API_KEY", text)
        self.assertNotIn("Authorization", text)
        self.assertNotIn("Bearer", text)
        self.assertNotIn(FIELD_EMPOWER_TIER, text)
        self.assertNotIn(CONTACT_EMPOWER_TIER, text)
        self.assertEqual(plan["tierChanges"][0]["to"], "Tier 1")
        update = StringIO()
        with redirect_stderr(update):
            _plan(_project("Tier 3"), "Tier 1")
        self.assertIn("from=Tier 1 to=Tier 3", update.getvalue())


class _FakeDb:
    def __init__(self):
        self.docs = {}

    def collection(self, name):
        return _FakeCollection(self, name)


class _FakeCollection:
    def __init__(self, db, name):
        self.db = db
        self.name = name

    def document(self, doc_id):
        return _FakeDoc(self.db, self.name, doc_id)

    def where(self, field, op, value):
        return _FakeQuery(self.db, self.name, [(field, op, value)])


class _FakeQuery:
    def __init__(self, db, name, filters):
        self.db = db
        self.name = name
        self.filters = filters

    def order_by(self, field, direction=None):
        return self

    def stream(self):
        rows = []
        for (collection, doc_id), data in self.db.docs.items():
            if collection != self.name or not isinstance(data, dict):
                continue
            if all(_match(data.get(field), op, value) for field, op, value in self.filters):
                rows.append(_FakeSnap(data, doc_id))
        return rows


def _match(stored, op, value):
    if op == "==":
        return stored == value
    if op == ">=":
        return stored is not None and stored >= value
    return False


class _FakeDoc:
    def __init__(self, db, collection, doc_id):
        self.db = db
        self.id = doc_id
        self.key = (collection, doc_id)

    def set(self, payload, merge=False):
        self.db.docs[self.key] = json.loads(json.dumps(payload, default=str))


class _FakeSnap:
    def __init__(self, data, doc_id=None):
        self.id = doc_id
        self._data = data

    def to_dict(self):
        return json.loads(json.dumps(self._data, default=str))


class EmpowerTierFlowTests(unittest.TestCase):
    def setUp(self):
        for name in (
            "EMPOWER_AUTO_CREATE_OPPS",
            "EMPOWER_FORWARD_STAGE_MOVES",
            "EMPOWER_SHADOW_SYNC_ON_INGEST",
            "GHL_API_KEY",
        ):
            os.environ.pop(name, None)

    def test_after_ingest_puts_the_tier_only_when_shadow_sync_is_on(self):
        project = _project("Tier III - Moderate Income")
        # Prefill the Phoenix day after_ingest will stamp, so the only diff is the tier.
        live_today = datetime.now(PHOENIX).date()
        desired = empower_ghl_sync.desired_fields(project, None, stall="", today=live_today)
        fields = [
            {"id": field_id, "fieldValueString": value}
            for field_id, value in desired.items()
            if field_id != FIELD_EMPOWER_TIER
        ]
        fields.append({"id": FIELD_EMPOWER_TIER, "fieldValue": "Tier 1"})
        db = _FakeDb()
        opp = _opp(fields)
        db.docs[("ghl_opportunities_v2", OPP_ID)] = opp
        calls = []

        def recorder(method, path, body, api_key):
            self.assertNotIn("present-test-key", json.dumps(body))
            calls.append((method, path, body))
            return {"ok": True}

        quiet = StringIO()
        with redirect_stderr(quiet):
            off = empower_ghl_sync.after_ingest(db, {"projects": [project]}, None)
        self.assertEqual(calls, [])
        self.assertEqual(off["ghlPuts"], 0)
        self.assertEqual(quiet.getvalue(), "")

        logged = StringIO()
        with patch.dict(
            os.environ,
            {"EMPOWER_SHADOW_SYNC_ON_INGEST": "true", "GHL_API_KEY": "present-test-key"},
        ):
            with patch.object(empower_ghl_sync, "ghl_http", side_effect=recorder):
                with redirect_stderr(logged):
                    on = empower_ghl_sync.after_ingest(db, {"projects": [project]}, None)
        self.assertEqual(logged.getvalue().count("empower_ghl_sync tier"), 1)
        self.assertIn("from=Tier 1 to=Tier 3", logged.getvalue())
        self.assertNotIn("present-test-key", logged.getvalue())
        self.assertEqual([row[0] for row in calls], ["PUT"])
        self.assertEqual(calls[0][1], f"/opportunities/{OPP_ID}")
        body = calls[0][2]
        self.assertEqual(set(body), {"customFields"})
        self.assertEqual(
            {row["id"]: row["fieldValue"] for row in body["customFields"]},
            {FIELD_EMPOWER_TIER: "Tier 3"},
        )
        for row in body["customFields"]:
            self.assertTrue(str(row["fieldValue"]).strip())
        self.assertEqual(on["ghlPuts"], 1)
        self.assertNotIn("pipelineStageId", body)

    def test_dry_run_post_returns_the_tier_plan_without_a_put(self):
        project = _project("Tier I - Low Income")
        live_today = datetime.now(PHOENIX).date()
        desired = empower_ghl_sync.desired_fields(project, None, stall="", today=live_today)
        fields = [
            {"id": field_id, "fieldValueString": value}
            for field_id, value in desired.items()
            if field_id != FIELD_EMPOWER_TIER
        ]
        opp = _opp(fields)
        payload = json.dumps({"dry_run": True, "opportunities": [opp]}).encode("utf-8")
        calls = []

        def recorder(*args, **kwargs):
            calls.append(args)
            raise AssertionError("dry run must not call GHL")

        with patch("empower_portal.view_identity", return_value=object()):
            with patch("empower_portal_ingest.get_db", return_value=object()):
                with patch("empower_portal_ingest.load_latest", return_value={"projects": [project]}):
                    with patch("metrics.nyhep_stage_events.load_open_events", return_value={}):
                        with patch("empower_ghl_sync.load_links", return_value={ENROLLMENT_ID: _link()}):
                            with patch("empower_ghl_sync.load_open_ghl_events", return_value={}):
                                with patch.object(empower_ghl_sync, "ghl_http", side_effect=recorder):
                                    status, raw = _invoke(payload)
        self.assertEqual(status, 200)
        body = json.loads(raw.decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertTrue(body["plan"]["dryRun"])
        self.assertEqual(calls, [])
        self.assertEqual(body["plan"]["tierChanges"][0]["text"], "(empty) -> Tier 1")
        sent = body["plan"]["puts"][0]["body"]["customFields"]
        self.assertEqual(sent, [{"id": FIELD_EMPOWER_TIER, "fieldValue": "Tier 1"}])

    def test_vercel_cron_does_not_run_the_sync(self):
        vercel = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
        paths = [row.get("path", "") for row in vercel.get("crons") or []]
        self.assertTrue(paths)
        self.assertFalse(any("empower_ghl_sync" in path for path in paths))


def _invoke(body: bytes):
    handler = empower_ghl_sync.handler
    inst = handler.__new__(handler)
    inst.path = "/api/empower_ghl_sync?dry_run=1"
    inst.headers = {"Content-Length": str(len(body))}
    inst.rfile = BytesIO(body)
    inst.wfile = BytesIO()
    captured = {}
    inst.send_response = lambda status, captured=captured: captured.__setitem__("status", status)
    inst.send_header = lambda key, value: None
    inst.end_headers = lambda: None
    inst.do_POST()
    return captured["status"], inst.wfile.getvalue()


if __name__ == "__main__":
    unittest.main()
