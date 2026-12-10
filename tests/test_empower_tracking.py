# -*- coding: utf-8 -*-

"""EmPower+ link layer, shadow sync, and alerts. Synthetic fixtures only.

Funnel-count exclusion of pipeline 5hPKCGzAskcC6LEZuc1H is a separate change.
These tests prove this tracking path does not write the collections those
metrics read, and that auto-create stays off unless the env flag is true.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import sys
import unittest
from datetime import date, datetime, timezone
from contextlib import redirect_stderr
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))

from metrics.empower_alerts import (  # noqa: E402
    alert_doc_id,
    apply_alerts,
    build_digest_messages,
    deliver_digest,
    evaluate_jobs,
)
from metrics.empower_ghl_events import diff_ghl_stage_events, event_doc_id, open_map_from_docs  # noqa: E402
import empower_ghl_sync  # noqa: E402

auto_create_enabled = empower_ghl_sync.auto_create_enabled
run_shadow_sync = empower_ghl_sync.run_shadow_sync
from metrics.empower_ids import (  # noqa: E402
    CONTACT_FIELD_EMPOWER_TIER,
    EMPOWER_PIPELINE_ID,
    EMPOWER_TIER_OPTIONS,
    FIELD_DUE,
    FIELD_EMPOWER_TIER,
    FIELD_EMPOWER_YES,
    FIELD_ENROLLMENT_ID,
    FIELD_ENROLLMENT_STATUS,
    FIELD_LAST_SYNCED,
    FIELD_PROGRAM,
    FIELD_STALL,
    FIELD_STEP,
    FIELD_STEP_SINCE,
    FIELD_STEP_STATUS,
    FIELD_TRADE_ALLY,
    FIELD_WITH,
    FUNNEL_COLLECTIONS,
    GHL_STAGE_ID_BY_NAME,
    GHL_ONLY_STAGE_NAMES,
    GHL_STAGES,
    NYHEP_STAGE_POS,
)
from metrics.empower_linker import (  # noqa: E402
    build_link_health,
    custom_field_map,
    find_contact_without_empower_opp,
    guarded_set,
    match_job,
    names_match,
    names_suggest,
)
from metrics.empower_portal_metrics import contains_forbidden_keys, strip_portal_fields  # noqa: E402
from copilot.auth import sign_bloom_token  # noqa: E402


PHOENIX = ZoneInfo("America/Phoenix")
BUFFALO = "GQtUlcTmLJ61HZjrGEPC"
BLOOM_SECRET = "bloom-test-secret"
SETTINGS_PASSWORD = "settings-test-password"
_SAVED_GHL_KEY = None
_GHL_PATCHES = []


def _block_live_ghl(*_args, **_kwargs):
    raise AssertionError("tests must not open a live GHL request")


def setUpModule():
    """A developer key in the environment must not leak into these tests."""
    global _SAVED_GHL_KEY
    _SAVED_GHL_KEY = os.environ.pop("GHL_API_KEY", None)
    _GHL_PATCHES.append(patch("urllib.request.urlopen", _block_live_ghl))
    _GHL_PATCHES.append(patch("metrics.empower_linker.readonly_opener_from_env", return_value=None))
    for item in _GHL_PATCHES:
        item.start()


def tearDownModule():
    while _GHL_PATCHES:
        _GHL_PATCHES.pop().stop()
    if _SAVED_GHL_KEY is None:
        os.environ.pop("GHL_API_KEY", None)
    else:
        os.environ["GHL_API_KEY"] = _SAVED_GHL_KEY


def load_handler(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def invoke(module, method: str, path: str, headers=None, body: bytes = b""):
    cls = module.handler
    inst = cls.__new__(cls)
    inst.path = path
    inst.headers = headers or {}
    inst.rfile = BytesIO(body)
    inst.wfile = BytesIO()
    captured = {}

    def send_header(key, value, captured=captured):
        captured.setdefault("headers", {})[key] = value

    inst.send_response = lambda status, captured=captured: captured.__setitem__("status", status)
    inst.send_header = send_header
    inst.end_headers = lambda: None
    getattr(inst, f"do_{method}")()
    return captured["status"], captured.get("headers", {}), inst.wfile.getvalue()


def bloom_headers(role: str) -> dict:
    now = int(datetime.now(timezone.utc).timestamp())
    token = sign_bloom_token(
        {
            "aud": "goose-copilot",
            "exp": now + 300,
            "iat": now - 10,
            "iss": "happy-solar-bloom",
            "role": role,
            "status": "active",
            "sub": "user_test",
            "v": 1,
        },
        BLOOM_SECRET,
    )
    return {"Authorization": f"Bearer {token}"}


def basic_headers() -> dict:
    token = base64.b64encode(f"qa:{SETTINGS_PASSWORD}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


class FakeDb:
    def __init__(self):
        self.docs = {}
        self.writes = []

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

    def get(self):
        return _FakeSnap(self.db.docs.get(self.key), self.id)

    def set(self, payload, merge=False):
        self.db.writes.append({"key": self.key, "merge": merge})
        self.db.docs[self.key] = json.loads(json.dumps(payload))


class _FakeSnap:
    def __init__(self, data, doc_id=None):
        self.exists = data is not None
        self.id = doc_id
        self._data = data

    def to_dict(self):
        if not isinstance(self._data, dict):
            return {}
        return json.loads(json.dumps(self._data))


def _opp(opp_id, pipeline, contact_id, **extra):
    row = {
        "id": opp_id,
        "pipelineId": pipeline,
        "contactId": contact_id,
        "status": "open",
        "pipelineStageId": GHL_STAGE_ID_BY_NAME["Audit Confirmed"],
        "customFields": [],
        "pipeline_name": "Empower+" if pipeline == EMPOWER_PIPELINE_ID else "Buffalo",
    }
    row.update(extra)
    return row


def _contact(contact_id, **extra):
    row = {"id": contact_id}
    row.update(extra)
    return row


class MatcherTests(unittest.TestCase):
    def _world(self):
        contacts = {
            "c-id": _contact("c-id"),
            "c-phone": _contact("c-phone", phone="(555) 111-2222"),
            "c-mail": _contact("c-mail", email="pat.sample@example.com"),
            "c-addr": _contact("c-addr", address1="10 Oak Street", postalCode="14201-0000"),
            "c-name": _contact("c-name", firstName="Quinn", lastName="Audit"),
            "c-buf": _contact("c-buf", phone="5553334444"),
        }
        opps = [
            _opp(
                "opp-id",
                EMPOWER_PIPELINE_ID,
                "c-id",
                customFields=[{"id": FIELD_ENROLLMENT_ID, "value": "E-ALL"}],
            ),
            _opp("opp-line", EMPOWER_PIPELINE_ID, "c-phone"),
            _opp("opp-note", EMPOWER_PIPELINE_ID, "c-mail"),
            _opp("opp-addr", EMPOWER_PIPELINE_ID, "c-addr"),
            _opp("opp-name", EMPOWER_PIPELINE_ID, "c-name"),
            _opp("opp-buf", BUFFALO, "c-buf", pipeline_name="Buffalo"),
        ]
        return opps, contacts

    def test_match_priority_and_portal_fields_stay_clean(self):
        opps, contacts = self._world()
        project = {
            "id": "E-ALL",
            "customer": "Audit, Quinn",
            "status": "Open",
            "step": "Workscope Review",
        }
        match = {
            "id": "E-ALL",
            "phone": "5551112222",
            "email": "PAT.SAMPLE@example.com",
            "street": "10 Oak Ave",
            "zip": "14201",
        }
        winner = match_job(project, match, opps, contacts)
        self.assertEqual(winner["method"], "id")
        self.assertEqual(winner["opp_id"], "opp-id")
        self.assertEqual(winner["confidence"], "exact")
        self.assertEqual(winner["status"], "linked")
        self.assertNotIn("phone", winner)
        self.assertNotIn("email", winner)

        phone = match_job(
            {"id": "E-PHONE", "customer": "Nia Sample", "status": "Open"},
            {"phone": "1-555-111-2222"},
            opps,
            contacts,
        )
        self.assertEqual((phone["method"], phone["opp_id"], phone["confidence"], phone["status"]), ("phone", "opp-line", "exact", "linked"))
        self.assertTrue(phone["phone_sha256"])
        self.assertNotIn("5551112222", json.dumps(phone))

        mail = match_job(
            {"id": "E-MAIL", "customer": "Nia Sample", "status": "Open"},
            {"email": "pat.sample@example.com"},
            opps,
            contacts,
        )
        self.assertEqual(mail["method"], "email")
        self.assertEqual(mail["opp_id"], "opp-note")
        self.assertEqual(mail["status"], "linked")

        address = match_job(
            {"id": "E-ADDR", "customer": "Someone Else", "status": "Open"},
            {"street": "10 Oak Ave", "zip": "14201"},
            opps,
            contacts,
        )
        self.assertEqual(address["method"], "address")
        self.assertEqual(address["confidence"], "suggested")
        self.assertEqual(address["status"], "needs_confirmation")
        self.assertIsNone(address["opp_id"])
        self.assertEqual(address["suggested_opp_id"], "opp-addr")

        named = match_job(
            {"id": "E-NAME", "customer": "Audit, Quinn", "status": "Open"},
            {},
            opps,
            contacts,
        )
        self.assertEqual(named["method"], "name")
        self.assertEqual(named["confidence"], "suggested")
        self.assertIsNone(named["opp_id"])
        self.assertEqual(named["suggested_opp_id"], "opp-name")

        other = match_job(
            {"id": "E-BUF", "customer": "Nia Sample", "status": "Open"},
            {"phone": "555-333-4444"},
            opps,
            contacts,
        )
        self.assertTrue(other["other_pipeline"])
        self.assertEqual(other["confidence"], "exact")
        self.assertEqual(other["status"], "linked")
        self.assertEqual(other["pipeline_name"], "Buffalo")

        dirty = {
            "id": "E-CLEAN",
            "customer": "Nia Sample",
            "phone": "555-0100",
            "email": "a@example.com",
            "address": "1 Main",
            "contact": "hidden",
        }
        cleaned = strip_portal_fields({"projects": [dirty], "changes": [], "history": []})
        self.assertFalse(contains_forbidden_keys(cleaned["projects"]))
        self.assertFalse(contains_forbidden_keys(cleaned))
        encoded = json.dumps(cleaned).lower()
        self.assertNotIn("phone", encoded)
        self.assertNotIn("email", encoded)
        self.assertNotIn("address", encoded)

        payload = {
            "snapshot": "2026-11-17_pm",
            "checkedAt": "check",
            "projects": [{"id": "E-CLEAN", "customer": "Nia Sample", "status": "Open", "step": "Workscope Review"}],
            "changes": [],
            "history": [],
            "matches": [{"id": "E-CLEAN", "phone": "5551112222", "email": "a@example.com", "street": "10 Oak", "zip": "14201"}],
        }
        stored = portal_metrics_validate(payload)
        self.assertNotIn("matches", stored)
        self.assertFalse(contains_forbidden_keys(stored["projects"]))
        self.assertFalse(contains_forbidden_keys(stored["changes"]))

        health = build_link_health(
            [{"id": "E-BUF", "customer": "Nia Sample", "status": "Open", "step": "Workscope Review", "city": "Buffalo"}],
            [other],
            opps,
            as_of=date(2026, 11, 17),
            today=date(2026, 11, 18),
        )
        public = json.dumps(health).lower()
        self.assertNotIn("phone", public)
        self.assertNotIn("email", public)
        self.assertEqual(health["otherPipeline"][0]["pipelineName"], "Buffalo")
        self.assertEqual(health["suggested"], [])

    def test_one_letter_last_name_is_only_a_suggestion(self):
        self.assertFalse(names_match("Maren, Quinn", "Quinn Marenn"))
        self.assertTrue(names_suggest("Maren, Quinn", "Quinn Marenn"))
        self.assertEqual(names_suggest("Maren, Quinn", "Quinn Marenn"), True)
        self.assertFalse(names_suggest("Maren, Quinn", "Quinn Marexx"))
        self.assertFalse(names_suggest("Maren, Quinn", "Casey Marenn"))
        opps = [_opp("opp-near", EMPOWER_PIPELINE_ID, "c-near")]
        contacts = {"c-near": _contact("c-near", firstName="Quinn", lastName="Marenn")}
        suggested = match_job(
            {"id": "E-NEAR", "customer": "Maren, Quinn", "status": "Open"},
            {},
            opps,
            contacts,
        )
        self.assertEqual(suggested["method"], "name")
        self.assertEqual(suggested["confidence"], "suggested")
        self.assertEqual(suggested["status"], "needs_confirmation")
        self.assertIsNone(suggested["opp_id"])
        self.assertEqual(suggested["suggested_opp_id"], "opp-near")

        health = build_link_health(
            [
                {"id": "E-NEAR", "customer": "Nia Sample", "status": "Open", "step": "Workscope Review"},
                {"id": "E-SHUT", "customer": "Remy Review", "status": "Closed", "step": "Payment"},
                {"id": "E-STOP", "customer": "Casey Assign", "status": "Cancelled", "step": "Payment"},
                {"id": "E-KEPT", "customer": "Wynn Scope", "status": "Closed", "step": "Payment"},
            ],
            [
                suggested,
                {
                    "enrollment_id": "E-KEPT",
                    "status": "linked",
                    "opp_id": "opp-kept",
                    "pipeline_id": EMPOWER_PIPELINE_ID,
                    "other_pipeline": False,
                },
            ],
            opps,
            as_of=date(2026, 11, 17),
            today=date(2026, 11, 18),
        )
        closed_ids = [row["id"] for row in health["closedOrCancelled"]]
        self.assertEqual(closed_ids, ["E-SHUT", "E-STOP"])
        self.assertTrue(all(row["priority"] == "low" for row in health["closedOrCancelled"]))
        self.assertNotIn("E-KEPT", closed_ids)
        self.assertNotIn("E-NEAR", closed_ids)
        self.assertIn("E-NEAR", [row["id"] for row in health["suggested"]])


class ContactSearchTests(unittest.TestCase):
    def _opener(self, routes):
        calls = []

        def opener(request):
            self.assertEqual(request.get_method(), "GET")
            calls.append(request.full_url)
            for needle, payload in routes:
                if needle in request.full_url:
                    return payload
            return {"contacts": [], "opportunities": []}

        opener.calls = calls
        return opener

    def test_phone_then_email_then_name_are_read_only_gets(self):
        solo = self._opener(
            [
                ("query=5552223333", {"contacts": [{"id": "c-solo", "phone": "5552223333"}]}),
                ("contact_id=c-solo", {"opportunities": []}),
            ]
        )
        found = find_contact_without_empower_opp(
            {"phone": "555-222-3333", "email": "solo@example.com"},
            "Nia Sample",
            opener=solo,
        )
        self.assertEqual(found["method"], "phone")
        self.assertEqual(found["contact"]["id"], "c-solo")
        self.assertTrue(all("contacts/" in url or "opportunities/search" in url for url in solo.calls))
        self.assertEqual(len(solo.calls), 2)
        self.assertNotIn("solo@example.com", solo.calls[0])

        other = self._opener(
            [
                ("query=other%40example.com", {"contacts": [{"id": "c-other", "email": "other@example.com"}]}),
                (
                    "contact_id=c-other",
                    {
                        "opportunities": [
                            {
                                "id": "opp-buffalo",
                                "pipelineId": BUFFALO,
                                "contactId": "c-other",
                                "pipeline_name": "Buffalo",
                            }
                        ]
                    },
                ),
            ]
        )
        classified = match_job(
            {"id": "E-OTHER", "customer": "Nia Sample", "status": "Open"},
            {"email": "other@example.com"},
            [],
            {},
            opener=other,
        )
        self.assertEqual(classified["bucket"], "ghl_other_pipeline")
        self.assertEqual(classified["status"], "unmatched_nyhep")
        self.assertIsNone(classified["opp_id"])
        self.assertEqual(classified["suggested_opp_id"], "opp-buffalo")
        self.assertTrue(all(request_method == "GET" for request_method in ["GET"]))
        self.assertTrue(all("POST" not in url.split("?")[0] for url in other.calls))

        named = self._opener(
            [
                ("query=Maren%2C+Quinn", {"contacts": [{"id": "c-name", "firstName": "Quinn", "lastName": "Marenn"}]}),
                ("contact_id=c-name", {"opportunities": []}),
            ]
        )
        name_hit = match_job(
            {"id": "E-NAME2", "customer": "Maren, Quinn", "status": "Open"},
            {},
            [],
            {},
            opener=named,
        )
        self.assertEqual(name_hit["bucket"], "ghl_contact_only")
        self.assertEqual(name_hit["method"], "name")
        self.assertEqual(name_hit["confidence"], "suggested")
        self.assertNotEqual(name_hit["status"], "linked")
        health = build_link_health(
            [{"id": "E-OTHER", "customer": "Nia Sample", "status": "Open", "city": "Buffalo", "step": "Enrollment Acceptance"},
             {"id": "E-NAME2", "customer": "Nia Sample", "status": "Open", "city": "Buffalo", "step": "Enrollment Acceptance"}],
            [classified, name_hit],
            [],
            as_of=date(2026, 11, 17),
            today=date(2026, 11, 18),
        )
        public = json.dumps(health).lower()
        self.assertNotIn("phone", public)
        self.assertNotIn("email", public)
        self.assertEqual(health["ghlOtherPipeline"][0]["id"], "E-OTHER")
        self.assertEqual(health["ghlContactOnly"][0]["id"], "E-NAME2")


def portal_metrics_validate(payload):
    from empower_portal_ingest import validate_payload

    return validate_payload(payload)


class LinkEndpointTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb()
        self.module = load_handler("hs_empower_portal_link_test", API / "empower_portal_link.py")
        self.env = patch.dict(
            os.environ,
            {"COPILOT_BLOOM_TOKEN_SECRET": BLOOM_SECRET, "SETTINGS_PASSWORD": SETTINGS_PASSWORD},
        )

    def _post(self, headers, body):
        raw = json.dumps(body).encode("utf-8")
        sent = dict(headers)
        sent["Content-Length"] = str(len(raw))
        with self.env:
            with patch("empower_portal_ingest.get_db", return_value=self.db):
                return invoke(self.module, "POST", "/api/empower_portal_link", sent, raw)

    def test_confirm_reject_and_role_gate(self):
        self.db.docs[("empower_links", "E-1")] = {
            "enrollment_id": "E-1",
            "suggested_opp_id": "opp-addr",
            "status": "needs_confirmation",
            "confidence": "suggested",
            "method": "address",
        }
        status, _, raw = self._post(bloom_headers("closer"), {"action": "confirm", "enrollmentId": "E-1", "oppId": "opp-addr"})
        self.assertEqual(status, 401)
        self.assertEqual(self.db.writes, [])

        status, _, raw = self._post(bloom_headers("manager"), {"action": "confirm", "enrollmentId": "E-1", "oppId": "opp-addr"})
        self.assertEqual(status, 200, raw)
        saved = self.db.docs[("empower_links", "E-1")]
        self.assertEqual(saved["confidence"], "confirmed")
        self.assertEqual(saved["status"], "linked")
        self.assertEqual(saved["confirmed_by"], "bloom:user_test")
        self.assertTrue(saved["confirmed_at"])

        self.db.docs[("empower_links", "E-2")] = {
            "enrollment_id": "E-2",
            "suggested_opp_id": "opp-addr",
            "status": "needs_confirmation",
            "confidence": "suggested",
            "method": "address",
        }
        status, _, raw = self._post(bloom_headers("coach"), {"action": "reject", "enrollmentId": "E-2"})
        self.assertEqual(status, 200, raw)
        saved = self.db.docs[("empower_links", "E-2")]
        self.assertEqual(saved["confidence"], "rejected")
        self.assertIsNone(saved["suggested_opp_id"])
        self.assertIn("opp-addr", saved["rejected_opp_ids"])

        status, _, raw = self._post(basic_headers(), {"action": "manual_link", "enrollmentId": "E-9", "oppId": "opp-manual"})
        self.assertEqual(status, 200, raw)
        saved = self.db.docs[("empower_links", "E-9")]
        self.assertEqual(saved["opp_id"], "opp-manual")
        self.assertEqual(saved["method"], "manual")
        self.assertEqual(saved["confidence"], "confirmed")
        self.assertEqual(saved["confirmed_by"], "settings_admin")


class ShadowSyncTests(unittest.TestCase):
    def setUp(self):
        self._ghl_key = patch.dict(os.environ, {"GHL_API_KEY": ""}, clear=False)
        self._ghl_key.start()
        self.addCleanup(self._ghl_key.stop)
        os.environ.pop("EMPOWER_AUTO_CREATE_OPPS", None)
        os.environ.pop("EMPOWER_FORWARD_STAGE_MOVES", None)
        os.environ.pop("EMPOWER_ALERTS_ENABLED", None)
        os.environ.pop("EMPOWER_INTERNAL_TEXTS_ENABLED", None)

    def test_field_diff_is_idempotent_and_never_moves_stage(self):
        self.assertFalse(auto_create_enabled())
        project = {
            "id": "E-SYNC",
            "customer": "Nia Sample",
            "status": "Open",
            "step": "Assessment Review",
            "stepStatus": "Waiting",
            "onTodo": False,
            "due": "12/1/2026",
            "tier": "EmPower+ - Low Income",
            "installer": "Happy Home",
            "program": "EmPower+",
        }
        orphan = {
            "id": "E-NEW",
            "customer": "Remy Review",
            "status": "Open",
            "step": "Contractor Assignment",
        }
        opp = _opp("opp-sync", EMPOWER_PIPELINE_ID, "c-sync", customFields=[])
        link = {
            "enrollment_id": "E-SYNC",
            "opp_id": "opp-sync",
            "pipeline_id": EMPOWER_PIPELINE_ID,
            "status": "linked",
            "confidence": "exact",
            "method": "id",
            "other_pipeline": False,
        }
        event = {
            "enrollment_id": "E-SYNC",
            "stage": "Assessment Review",
            "ended_at": None,
            "first_seen_at": "2026-11-20T09:00:00-07:00",
            "on_todo": False,
            "enrollment_status": "Open",
        }
        now = datetime(2026, 11, 25, 9, 0, tzinfo=PHOENIX)
        writes = []

        def client(method, path, body):
            writes.append((method, path, body))
            if method == "PUT":
                opp["customFields"] = body["customFields"]
            if method == "POST":
                raise AssertionError(path)
            return {"ok": True}

        db = FakeDb()
        first = run_shadow_sync(
            [project, orphan],
            [opp],
            links=[link],
            nyhep_events=[event],
            existing_links={"E-SYNC": link},
            now=now,
            dry_run=False,
            client=client,
            db=db,
            as_of=date(2026, 11, 25),
        )
        self.assertEqual(len(first["puts"]), 1)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][0], "PUT")
        body = writes[0][2]
        self.assertEqual(set(body), {"customFields"})
        encoded = json.dumps(body)
        self.assertNotIn("pipelineStageId", encoded)
        sent = {row["id"]: row["fieldValue"] for row in body["customFields"]}
        self.assertNotIn("field_value", encoded)
        self.assertNotIn(FIELD_STALL, sent)
        self.assertNotIn(FIELD_STEP_SINCE, sent)
        self.assertNotIn(FIELD_EMPOWER_YES, sent)
        self.assertEqual(sent[FIELD_ENROLLMENT_ID], "E-SYNC")
        self.assertEqual(sent[FIELD_PROGRAM], "EmPower+")
        self.assertEqual(sent[FIELD_TRADE_ALLY], "A Happy Day LLC")
        self.assertEqual(first["autoCreates"], [])
        self.assertIn("E-NEW", {row["enrollmentId"] for row in first["skippedAutoCreates"]})
        collections = {key[0] for key in db.docs}
        self.assertTrue(collections)
        self.assertTrue(collections.isdisjoint(FUNNEL_COLLECTIONS))

        second = run_shadow_sync(
            [project, orphan],
            [opp],
            links=[link],
            nyhep_events=[event],
            existing_links={"E-SYNC": link, "E-NEW": {"enrollment_id": "E-NEW", "status": "unmatched_nyhep"}},
            now=now,
            dry_run=False,
            client=client,
            db=FakeDb(),
            as_of=date(2026, 11, 25),
        )
        self.assertEqual(second["puts"], [])
        self.assertEqual(len(writes), 1)
        self.assertEqual([item[0] for item in writes], ["PUT"])

        with self.assertRaises(RuntimeError):
            guarded_set(FakeDb(), "ghl_opportunities_v2", "opp-sync", {"id": "opp-sync"})

    def test_present_ghl_api_key_never_reaches_ghl(self):
        from metrics.empower_linker import sync_links

        calls = []

        def trap(*args, **kwargs):
            calls.append(args)
            raise AssertionError("live GHL during tests")

        project = {"id": "E-SYNC", "customer": "Nia Sample", "status": "Open", "step": "Assessment Review"}
        opp = _opp("opp-sync", EMPOWER_PIPELINE_ID, "c-sync", customFields=[])
        with patch.dict(os.environ, {"GHL_API_KEY": "present-test-key"}):
            self.assertEqual(os.environ.get("GHL_API_KEY"), "present-test-key")
            with patch("urllib.request.urlopen", trap):
                run_shadow_sync(
                    [project],
                    [opp],
                    now=datetime(2026, 11, 25, 9, 0, tzinfo=PHOENIX),
                    dry_run=True,
                )
                sync_links(
                    [project],
                    [{"id": "E-SYNC", "phone": "5551112222"}],
                    [opp],
                    {},
                    now="2026-11-25T09:00:00-07:00",
                )
        self.assertEqual(calls, [])


WORKSCOPE_SUBMITTED = GHL_STAGE_ID_BY_NAME["Workscope Submission"]
INSTALL_SCHEDULED = GHL_STAGE_ID_BY_NAME["Final Project Submission"]
DEC1_NOW = datetime(2026, 12, 1, 15, 26, tzinfo=PHOENIX)
# Linked rows from the Dec 1 2026 ~3:26 PM Phoenix dry run / apply plan.
# Portal step is Workscope Submission for each of the six. 1177685 had no due date.
DEC1_LINKED = (
    ("1177818", "ebQDU71VLzj5YvdPytEg", "Portal Creation Needed", "2026-12-30"),
    ("1177258", "RXdUYWMO8THjpFr3lAgo", "Portal Creation Needed", "2026-12-16"),
    ("1162886", "OR7dCJ6LmZIVytamM10l", "Portal Creation Needed", "2026-12-23"),
    ("1177685", "SJGA3ZMYjyLtHSEBm7Rm", "Portal Creation Needed", ""),
    ("1176845", "VJELjw9HlwpT9Ij1Sj5J", "Awaiting Income Qualification", "2026-12-18"),
    ("1175522", "CCOZPapACKNJeASzoPHY", "Audit Confirmed", "2026-11-29"),
)
# Former id-holds (lifted Dec 2, 2026, 7:56 PM). Still used as Comfort Home fixtures;
# program="Comfort Home" is what holds them now, not the id lists.
HELD_ENROLLMENT = "1176564"
HELD_OPP = "JKz9f2thfRtVeXtFGA4y"
NEVER_FIELD_IDS = {FIELD_STALL, FIELD_STEP_SINCE, FIELD_EMPOWER_YES}


def _exact_link(enrollment_id, opp_id, *, other=False):
    return {
        "enrollment_id": enrollment_id,
        "opp_id": opp_id,
        "contact_id": "",
        "pipeline_id": EMPOWER_PIPELINE_ID,
        "pipeline_name": "Buffalo" if other else "Empower+",
        "method": "phone",
        "confidence": "exact",
        "status": "linked",
        "other_pipeline": other,
        "suggested_opp_id": None,
        "suggested_reason": "",
        "bucket": "other_pipeline" if other else "linked",
    }


def _open_project(enrollment_id, step="Workscope Submission", **extra):
    row = {
        "id": enrollment_id,
        "customer": "Snapshot Row",
        "status": "Open",
        "step": step,
        "stepStatus": "New",
        "program": "EmPower+",
    }
    row.update(extra)
    return row


def _yes_field():
    return {"id": FIELD_EMPOWER_YES, "value": "", "fieldValueString": "Yes"}


class ForwardStageMoveTests(unittest.TestCase):
    """Stage moves stay off unless EMPOWER_FORWARD_STAGE_MOVES is the string true.

    GHL_API_KEY is set for the whole class. urllib is patched by setUpModule,
    so a live GoHighLevel call fails the test.
    """

    def setUp(self):
        self._env = patch.dict(os.environ, {"GHL_API_KEY": "present-test-key"}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        for name in (
            "EMPOWER_AUTO_CREATE_OPPS",
            "EMPOWER_FORWARD_STAGE_MOVES",
            "EMPOWER_ALERTS_ENABLED",
            "EMPOWER_INTERNAL_TEXTS_ENABLED",
            "EMPOWER_SHADOW_SYNC_ON_INGEST",
        ):
            os.environ.pop(name, None)
        self.assertEqual(os.environ.get("GHL_API_KEY"), "present-test-key")
        self.assertFalse(empower_ghl_sync.forward_stage_moves_enabled())
        self.assertFalse(empower_ghl_sync.auto_create_enabled())

    def _run(self, projects, opps, links, *, moves=False, now=DEC1_NOW, client=None, dry_run=True):
        env = {"EMPOWER_FORWARD_STAGE_MOVES": "true"} if moves else {}
        with patch.dict(os.environ, env, clear=False):
            if not moves:
                os.environ.pop("EMPOWER_FORWARD_STAGE_MOVES", None)
            return run_shadow_sync(
                projects,
                opps,
                existing_links={row["enrollment_id"]: row for row in links},
                now=now,
                dry_run=dry_run,
                client=client,
            )

    def _assert_body(self, body, *, stage_id=""):
        self.assertTrue(set(body) <= {"customFields", "pipelineStageId"})
        encoded = json.dumps(body)
        self.assertNotIn("field_value", encoded)
        self.assertNotIn("assignedTo", encoded)
        self.assertNotIn("followers", encoded)
        self.assertNotIn("tags", encoded)
        self.assertNotIn("phone", encoded)
        self.assertNotIn("email", encoded)
        self.assertNotIn("address", encoded)
        if stage_id:
            self.assertEqual(body.get("pipelineStageId"), stage_id)
        else:
            self.assertNotIn("pipelineStageId", body)
        for row in body.get("customFields") or []:
            self.assertEqual(set(row), {"id", "fieldValue"})
            self.assertNotIn(row["id"], NEVER_FIELD_IDS)
            self.assertTrue(str(row["fieldValue"]).strip())

    def test_forward_move_when_mapped_is_ahead_and_flag_off_does_not(self):
        project = _open_project("E-AHEAD", due="12/18/2026")
        opp = _opp(
            "opp-ahead",
            EMPOWER_PIPELINE_ID,
            "c-ahead",
            pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"],
            assignedTo="owner-keep",
            followers=["follower-keep"],
            tags=["tag-keep"],
            customFields=[_yes_field(), {"id": FIELD_STALL, "fieldValueString": "old stall"}],
        )
        link = _exact_link("E-AHEAD", "opp-ahead")
        writes = []

        def client(method, path, body):
            self.assertEqual(method, "PUT")
            writes.append(body)
            opp["customFields"] = list(body.get("customFields") or [])
            if body.get("pipelineStageId"):
                opp["pipelineStageId"] = body["pipelineStageId"]
            return {"ok": True}

        held = self._run([project], [opp], [link], moves=False, dry_run=False, client=client)
        self.assertFalse(held["forwardStageMovesEnabled"])
        self.assertEqual(held["autoCreates"], [])
        self.assertEqual(len(writes), 1)
        self._assert_body(writes[0])
        self.assertNotIn(FIELD_EMPOWER_YES, {row["id"] for row in writes[0]["customFields"]})
        opp["pipelineStageId"] = GHL_STAGE_ID_BY_NAME["Portal Creation Needed"]
        opp["customFields"] = [_yes_field(), {"id": FIELD_STALL, "fieldValueString": "old stall"}]

        moved = self._run([project], [opp], [link], moves=True, dry_run=False, client=client)
        self.assertTrue(moved["forwardStageMovesEnabled"])
        self.assertEqual(len(writes), 2)
        self._assert_body(writes[1], stage_id=WORKSCOPE_SUBMITTED)
        sent = {row["id"]: row["fieldValue"] for row in writes[1]["customFields"]}
        self.assertEqual(sent[FIELD_DUE], "2026-12-18")
        self.assertEqual(moved["puts"][0]["stageMove"]["fromStage"], "Portal Creation Needed")
        self.assertEqual(moved["puts"][0]["stageMove"]["toStage"], "Workscope Submission")
        self.assertEqual(moved["autoCreates"], [])

        again = self._run([project], [opp], [link], moves=True, dry_run=False, client=client)
        self.assertEqual(again["puts"], [])
        self.assertEqual(len(writes), 2)

    def test_equal_stays_and_ahead_moves_back_to_portal_stage(self):
        equal_project = _open_project("E-EQ")
        equal_opp = _opp("opp-eq", EMPOWER_PIPELINE_ID, "c-eq", pipelineStageId=WORKSCOPE_SUBMITTED, customFields=[])
        behind_project = _open_project("E-BEHIND")
        behind_opp = _opp(
            "opp-behind",
            EMPOWER_PIPELINE_ID,
            "c-behind",
            pipelineStageId=GHL_STAGE_ID_BY_NAME["Payment"],
            customFields=[],
        )
        plan = self._run(
            [equal_project, behind_project],
            [equal_opp, behind_opp],
            [_exact_link("E-EQ", "opp-eq"), _exact_link("E-BEHIND", "opp-behind")],
            moves=True,
        )
        self.assertEqual(len(plan["puts"]), 2)
        puts = {put["enrollmentId"]: put for put in plan["puts"]}
        self._assert_body(puts["E-EQ"]["body"])
        self._assert_body(puts["E-BEHIND"]["body"], stage_id=WORKSCOPE_SUBMITTED)
        self.assertEqual(puts["E-BEHIND"]["stageMove"]["direction"], "back")
        self.assertEqual(puts["E-BEHIND"]["stageMove"]["fromStage"], "Payment")
        reasons = {row["enrollmentId"]: row["reason"] for row in plan["stageSkips"]}
        self.assertEqual(reasons["E-EQ"], "in_sync")
        self.assertNotIn("E-BEHIND", reasons)

    def test_portal_creation_stays_until_portal_is_past_it(self):
        for stage in ("Portal Creation Needed", "Income Documents Needed"):
            project = _open_project("E-NEW", step="Create an Enrollment")
            opp = _opp("opp-new", EMPOWER_PIPELINE_ID, "c-new", pipelineStageId=GHL_STAGE_ID_BY_NAME[stage], customFields=[])
            plan = self._run([project], [opp], [_exact_link("E-NEW", "opp-new")], moves=True)
            self.assertTrue(all("pipelineStageId" not in put["body"] for put in plan["puts"]))
            reasons = {row["enrollmentId"]: row["reason"] for row in plan["stageSkips"]}
            self.assertEqual(reasons["E-NEW"], "portal_creation")
        project = _open_project("E-NEW", step="Contractor Assignment")
        opp = _opp(
            "opp-new",
            EMPOWER_PIPELINE_ID,
            "c-new",
            pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"],
            customFields=[],
        )
        plan = self._run([project], [opp], [_exact_link("E-NEW", "opp-new")], moves=True)
        self.assertEqual(plan["puts"][0]["body"]["pipelineStageId"], GHL_STAGE_ID_BY_NAME["Contractor Assignment"])
        self.assertEqual(plan["puts"][0]["stageMove"]["direction"], "forward")

    def test_failed_put_is_counted_and_others_still_send(self):
        projects = [_open_project("E-A"), _open_project("E-B")]
        opps = [
            _opp("opp-a", EMPOWER_PIPELINE_ID, "c-a", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"], customFields=[]),
            _opp("opp-b", EMPOWER_PIPELINE_ID, "c-b", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"], customFields=[]),
        ]
        sent = []

        def client(method, path, body):
            if path.endswith("opp-a"):
                raise RuntimeError("boom")
            sent.append(path)
            return {}

        plan = self._run(projects, opps, [_exact_link("E-A", "opp-a"), _exact_link("E-B", "opp-b")], moves=True, dry_run=False, client=client)
        self.assertEqual(sent, ["/opportunities/opp-b"])
        status = {put["oppId"]: put.get("sent") for put in plan["puts"]}
        self.assertEqual(status, {"opp-a": False, "opp-b": True})

    def test_skips_comfort_home_held_opp_closed_rea_and_other_pipeline(self):
        projects = [
            _open_project(HELD_ENROLLMENT, step="Final Project Submission", program="Comfort Home", onTodo=True),
            _open_project("E-COMFORT", program="Comfort Home", tier="Comfort Home"),
            _open_project("E-REA", program="REA", tier="REA"),
            _open_project("E-CLOSED", status="Cancelled"),
            _open_project("E-OTHER"),
            _open_project("E-MISLABEL", program="EmPower+"),
        ]
        opps = [
            _opp(HELD_OPP, EMPOWER_PIPELINE_ID, "c-held", pipelineStageId=GHL_STAGE_ID_BY_NAME["Sales Appointment Demo"]),
            _opp("opp-comfort", EMPOWER_PIPELINE_ID, "c-comfort", pipelineStageId=GHL_STAGE_ID_BY_NAME["Sales Appointment Demo"]),
            _opp("opp-rea", EMPOWER_PIPELINE_ID, "c-rea", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"]),
            _opp("opp-closed", EMPOWER_PIPELINE_ID, "c-closed", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"]),
            _opp("opp-other", "buffalo-pipe", "c-other", pipelineStageId="other-stage", pipeline_name="Buffalo"),
            _opp("opp-mis", EMPOWER_PIPELINE_ID, "c-mis", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"]),
        ]
        # E-MISLABEL is EmPower+ and shares the former held opp id; that id hold is gone,
        # so this opportunity now follows the portal. Comfort Home / REA still hold.
        opps[-1]["id"] = HELD_OPP
        links = [
            _exact_link(HELD_ENROLLMENT, HELD_OPP),
            _exact_link("E-COMFORT", "opp-comfort"),
            _exact_link("E-REA", "opp-rea"),
            _exact_link("E-CLOSED", "opp-closed"),
            _exact_link("E-OTHER", "opp-other", other=True),
            _exact_link("E-MISLABEL", HELD_OPP),
        ]
        plan = self._run(projects, opps, links, moves=True)
        self.assertEqual({put["enrollmentId"] for put in plan["puts"]}, {"E-MISLABEL"})
        self.assertEqual(plan["autoCreates"], [])
        reasons = {row["enrollmentId"]: row["reason"] for row in plan["stageSkips"]}
        self.assertEqual(reasons[HELD_ENROLLMENT], "comfort_home")
        self.assertEqual(reasons["E-COMFORT"], "comfort_home")
        self.assertEqual(reasons["E-REA"], "rea")
        self.assertEqual(reasons["E-OTHER"], "other_pipeline")
        self.assertNotIn("E-MISLABEL", reasons)
        self.assertNotIn("E-CLOSED", reasons)
        flags = [row for row in plan["mappingFlags"] if row.get("enrollmentId") == HELD_ENROLLMENT]
        self.assertEqual(flags[0]["step"], "Final Project Submission")
        self.assertEqual(flags[0]["mappedStage"], "Final Project Submission")

    def test_unmapped_and_closed_ghl_do_not_move_audit_cancelled_matches_portal(self):
        projects = [
            _open_project("E-MAP", step="Not A Portal Step", stepStatus=""),
            _open_project("E-AUD"),
            _open_project("E-WON"),
        ]
        opps = [
            _opp("opp-map", EMPOWER_PIPELINE_ID, "c-map", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"]),
            _opp("opp-aud", EMPOWER_PIPELINE_ID, "c-aud", pipelineStageId=GHL_STAGE_ID_BY_NAME["Audit Cancelled"]),
            _opp("opp-won", EMPOWER_PIPELINE_ID, "c-won", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"], status="won"),
        ]
        plan = self._run(
            projects,
            opps,
            [_exact_link("E-MAP", "opp-map"), _exact_link("E-AUD", "opp-aud"), _exact_link("E-WON", "opp-won")],
            moves=True,
        )
        by_opp = {put["oppId"]: put["body"] for put in plan["puts"]}
        self._assert_body(by_opp["opp-map"])
        self._assert_body(by_opp["opp-won"])
        # Exact match (Dec 2, 6:49 PM): Audit Cancelled is no longer a hold.
        self._assert_body(by_opp["opp-aud"], stage_id=WORKSCOPE_SUBMITTED)
        reasons = {row["oppId"]: row["reason"] for row in plan["stageSkips"]}
        self.assertEqual(reasons["opp-map"], "unmapped_step")
        self.assertNotIn("opp-aud", reasons)
        self.assertEqual(reasons["opp-won"], "ghl_not_open")
        mapped_ids = {row["id"] for row in by_opp["opp-map"]["customFields"]}
        self.assertNotIn(FIELD_STEP_STATUS, mapped_ids)

    def test_empty_and_corrupt_dates_are_omitted(self):
        project = _open_project("E-EMPTY", stepStatus="", due="soon", installer="")
        corrupt = _open_project("E-BAD", due="2026-13-40")
        iso = _open_project("E-ISO", due="2026-12-18T00:00:00.000Z")
        mdy = _open_project("E-MDY", due="12/18/2026")
        opps = [
            _opp("opp-empty", EMPOWER_PIPELINE_ID, "c-e", pipelineStageId=WORKSCOPE_SUBMITTED),
            _opp("opp-bad", EMPOWER_PIPELINE_ID, "c-b", pipelineStageId=WORKSCOPE_SUBMITTED),
            _opp(
                "opp-iso",
                EMPOWER_PIPELINE_ID,
                "c-i",
                pipelineStageId=WORKSCOPE_SUBMITTED,
                customFields=[{"id": FIELD_DUE, "fieldValueString": "2026-12-18T00:00:00.000Z"}],
            ),
            _opp("opp-mdy", EMPOWER_PIPELINE_ID, "c-m", pipelineStageId=WORKSCOPE_SUBMITTED),
        ]
        # Pre-fill every allowed field except due so only a real new due date is a put.
        for opp, project_row in zip(opps, (project, corrupt, iso, mdy)):
            desired = empower_ghl_sync.desired_fields(project_row, None, stall="ignored stall", today=DEC1_NOW.date())
            self.assertNotIn(FIELD_STALL, desired)
            self.assertNotIn(FIELD_STEP_SINCE, desired)
            fields = [
                {"id": field_id, "fieldValueString": value}
                for field_id, value in desired.items()
                if field_id != FIELD_DUE
            ]
            fields.extend(opp.get("customFields") or [])
            opp["customFields"] = fields
        plan = self._run(
            [project, corrupt, iso, mdy],
            opps,
            [
                _exact_link("E-EMPTY", "opp-empty"),
                _exact_link("E-BAD", "opp-bad"),
                _exact_link("E-ISO", "opp-iso"),
                _exact_link("E-MDY", "opp-mdy"),
            ],
            moves=True,
        )
        by_opp = {put["oppId"]: put for put in plan["puts"]}
        self.assertNotIn("opp-empty", by_opp)
        self.assertNotIn("opp-bad", by_opp)
        self.assertNotIn("opp-iso", by_opp)
        self._assert_body(by_opp["opp-mdy"]["body"])
        sent = {row["id"]: row["fieldValue"] for row in by_opp["opp-mdy"]["body"]["customFields"]}
        self.assertEqual(sent, {FIELD_DUE: "2026-12-18"})

    def test_auto_create_stays_off_while_stage_moves_are_on(self):
        orphan = _open_project("E-NEW", step="Contractor Assignment")
        writes = []

        def client(method, path, body):
            writes.append((method, path, body))
            raise AssertionError(method)

        plan = self._run([orphan], [], [], moves=True, dry_run=False, client=client)
        self.assertEqual(writes, [])
        self.assertEqual(plan["autoCreates"], [])
        self.assertFalse(plan["autoCreateEnabled"])
        self.assertIn("E-NEW", {row["enrollmentId"] for row in plan["skippedAutoCreates"]})
        self.assertFalse(empower_ghl_sync.auto_create_enabled())

    def test_final_project_and_install_started_stay_on_install_scheduled(self):
        self.assertEqual(NYHEP_STAGE_POS["Final Project Submission"], 15)
        self.assertEqual(NYHEP_STAGE_POS["Install Started"], 15)
        self.assertEqual(GHL_STAGES[15], ("Final Project Submission", INSTALL_SCHEDULED))
        projects = [
            _open_project("E-FPS", step="Final Project Submission", onTodo=True),
            _open_project("E-INS", step="Install Started", onTodo=True),
        ]
        opps = [
            _opp("opp-fps", EMPOWER_PIPELINE_ID, "c-fps", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"]),
            _opp("opp-ins", EMPOWER_PIPELINE_ID, "c-ins", pipelineStageId=GHL_STAGE_ID_BY_NAME["Contractor Assignment"]),
        ]
        plan = self._run(
            projects,
            opps,
            [_exact_link("E-FPS", "opp-fps"), _exact_link("E-INS", "opp-ins")],
            moves=True,
        )
        note = plan["mappingFlags"][0]
        self.assertEqual(note["steps"], ["Final Project Submission", "Install Started"])
        self.assertEqual(note["mappedStage"], "Final Project Submission")
        self.assertIn("Mapping kept", note["note"])
        flagged = {row["enrollmentId"] for row in plan["mappingFlags"] if row.get("enrollmentId")}
        self.assertEqual(flagged, {"E-FPS", "E-INS"})
        for put in plan["puts"]:
            self._assert_body(put["body"], stage_id=INSTALL_SCHEDULED)
            self.assertEqual(put["stageMove"]["toStage"], "Final Project Submission")

    def test_dec1_snapshot_puts_then_second_run_is_a_noop(self):
        projects = []
        opps = []
        links = []
        for enrollment_id, opp_id, stage_name, due in DEC1_LINKED:
            project = _open_project(enrollment_id)
            if due:
                project["due"] = due
            else:
                project.pop("due", None)
            projects.append(project)
            opps.append(
                _opp(
                    opp_id,
                    EMPOWER_PIPELINE_ID,
                    "c-" + enrollment_id,
                    pipelineStageId=GHL_STAGE_ID_BY_NAME[stage_name],
                    assignedTo="owner-keep",
                    followers=["follower-keep"],
                    tags=["tag-keep"],
                    customFields=[_yes_field()],
                )
            )
            links.append(_exact_link(enrollment_id, opp_id))
        projects.append(_open_project(HELD_ENROLLMENT, step="Final Project Submission", program="Comfort Home", onTodo=True))
        opps.append(
            _opp(
                HELD_OPP,
                EMPOWER_PIPELINE_ID,
                "c-held",
                pipelineStageId=GHL_STAGE_ID_BY_NAME["Sales Appointment Demo"],
                customFields=[_yes_field()],
            )
        )
        links.append(_exact_link(HELD_ENROLLMENT, HELD_OPP))
        projects.append(_open_project("1141253", status="Cancelled", step="Workscope Submission"))
        opps.append(_opp("opp-cancelled", EMPOWER_PIPELINE_ID, "c-can", pipelineStageId=GHL_STAGE_ID_BY_NAME["Portal Creation Needed"]))
        links.append(_exact_link("1141253", "opp-cancelled"))
        projects.append(_open_project("1167859", step="Contractor Assignment"))

        plan = self._run(projects, opps, links, moves=True)
        self.assertTrue(plan["forwardStageMovesEnabled"])
        self.assertEqual(plan["autoCreates"], [])
        self.assertFalse(plan["autoCreateEnabled"])
        self.assertEqual({put["oppId"] for put in plan["puts"]}, {row[1] for row in DEC1_LINKED})
        self.assertNotIn(HELD_OPP, {put["oppId"] for put in plan["puts"]})
        holds = {row["enrollmentId"]: row["reason"] for row in plan["stageSkips"]}
        self.assertEqual(holds[HELD_ENROLLMENT], "comfort_home")
        # Exact match (Dec 2, 6:49 PM): opps in GHL-only stages move too.
        ghl_only_from = set()
        for put in plan["puts"]:
            enrollment_id = put["enrollmentId"]
            due = {row[0]: row[3] for row in DEC1_LINKED}[enrollment_id]
            if enrollment_id in ghl_only_from:
                self._assert_body(put["body"])
                self.assertNotIn("stageMove", put)
            else:
                self._assert_body(put["body"], stage_id=WORKSCOPE_SUBMITTED)
                self.assertEqual(put["stageMove"]["toStage"], "Workscope Submission")
                self.assertEqual(put["stageMove"]["fromStage"], {row[0]: row[2] for row in DEC1_LINKED}[enrollment_id])
            sent = {row["id"]: row["fieldValue"] for row in put["body"]["customFields"]}
            expected = {
                FIELD_ENROLLMENT_ID: enrollment_id,
                FIELD_STEP: "Workscope Submission",
                FIELD_STEP_STATUS: "New",
                FIELD_LAST_SYNCED: "2026-12-01",
                FIELD_PROGRAM: "EmPower+",
                FIELD_ENROLLMENT_STATUS: "Open",
                FIELD_WITH: "Us",
            }
            if due:
                expected[FIELD_DUE] = due
            self.assertEqual(sent, expected)

        by_id = {opp["id"]: opp for opp in opps}
        for put in plan["puts"]:
            opp = by_id[put["oppId"]]
            opp["pipelineStageId"] = put["body"].get("pipelineStageId") or opp["pipelineStageId"]
            opp["customFields"] = [
                {"id": row["id"], "value": "", "fieldValueString": row["fieldValue"]}
                for row in put["body"]["customFields"]
            ]
            opp["customFields"].append(_yes_field())
        second = self._run(projects, opps, links, moves=True)
        self.assertEqual(second["puts"], [])
        self.assertTrue(all(row["reason"] == "in_sync" for row in second["stageSkips"] if row["enrollmentId"] in {item[0] for item in DEC1_LINKED}))

        third = self._run(projects, opps, links, moves=True, now=datetime(2026, 12, 2, 9, 0, tzinfo=PHOENIX))
        self.assertEqual({put["oppId"] for put in third["puts"]}, {row[1] for row in DEC1_LINKED})
        for put in third["puts"]:
            self._assert_body(put["body"])
            sent = {row["id"]: row["fieldValue"] for row in put["body"]["customFields"]}
            self.assertEqual(sent, {FIELD_LAST_SYNCED: "2026-12-02"})

    def test_warehouse_field_value_string_is_not_resent(self):
        mapped = custom_field_map(
            [
                {"id": FIELD_ENROLLMENT_ID, "value": "", "field_value": "", "fieldValueString": "1177818"},
                {"id": FIELD_DUE, "value": "", "fieldValue": "2026-12-18"},
            ]
        )
        self.assertEqual(mapped[FIELD_ENROLLMENT_ID], "1177818")
        self.assertEqual(mapped[FIELD_DUE], "2026-12-18")


class ApprovedIncomeTierTests(unittest.TestCase):
    """Approved Income Tier from the portal onto the opportunity Empower Tier.

    The portal column is ingested as project["tier"]. Blank, pending, and
    unknown values never write. The contact field of the same name is not
    a write target. Holds and dry-run follow the rest of the sync.
    """

    def setUp(self):
        for name in (
            "EMPOWER_AUTO_CREATE_OPPS",
            "EMPOWER_FORWARD_STAGE_MOVES",
            "EMPOWER_SHADOW_SYNC_ON_INGEST",
        ):
            os.environ.pop(name, None)

    def _plan(self, project, opp_tier, *, drop_fields=()):
        desired = empower_ghl_sync.desired_fields(project, None, stall="", today=DEC1_NOW.date())
        fields = []
        for field_id, value in desired.items():
            if field_id == FIELD_EMPOWER_TIER or field_id in drop_fields:
                continue
            fields.append({"id": field_id, "fieldValueString": value})
        if opp_tier is not None:
            fields.append({"id": FIELD_EMPOWER_TIER, "fieldValueString": opp_tier})
        opp = _opp(
            "opp-tier",
            EMPOWER_PIPELINE_ID,
            "c-tier",
            pipelineStageId=WORKSCOPE_SUBMITTED,
            customFields=fields,
        )
        link = _exact_link("E-TIER", "opp-tier")
        logs = StringIO()
        with redirect_stderr(logs):
            plan = run_shadow_sync(
                [project],
                [opp],
                existing_links={link["enrollment_id"]: link},
                now=DEC1_NOW,
                dry_run=True,
            )
        sent = {}
        if plan["puts"]:
            self.assertEqual(len(plan["puts"]), 1)
            body = plan["puts"][0]["body"]
            self.assertNotIn("pipelineStageId", body)
            sent = {row["id"]: row["fieldValue"] for row in body.get("customFields") or []}
            self.assertNotIn(CONTACT_FIELD_EMPOWER_TIER, sent)
            self.assertTrue(all(str(value).strip() for value in sent.values()))
        return plan, sent, logs.getvalue(), opp

    def test_portal_spellings_map_only_tier_1_and_tier_3(self):
        approved = {
            "Tier 1": "Tier 1",
            "1": "Tier 1",
            "Tier I": "Tier 1",
            "Tier I - Low Income": "Tier 1",
            "  tier 1  ": "Tier 1",
            "Tier 3": "Tier 3",
            "3": "Tier 3",
            "Tier III": "Tier 3",
            "Tier III - Moderate Income": "Tier 3",
        }
        for raw, option in approved.items():
            decision = empower_ghl_sync.classify_income_tier(raw)
            self.assertEqual(decision["value"], option, raw)
            self.assertEqual(decision["reason"], "approved", raw)
            self.assertIn(option, EMPOWER_TIER_OPTIONS)
        # Dec 10, 2026 AM snapshot distribution. Two blanks are Closed rows
        # and are not an opportunity write. 20 open rows all classify.
        counts = {"Tier 1": 0, "Tier 3": 0, "": 0}
        for raw, count in (
            ("Tier I - Low Income", 18),
            ("Tier III - Moderate Income", 6),
            ("", 2),
        ):
            counts[empower_ghl_sync.classify_income_tier(raw)["value"]] += count
        self.assertEqual(counts, {"Tier 1": 18, "Tier 3": 6, "": 2})

    def test_empty_portal_tier_does_not_clear_the_opportunity(self):
        for portal_tier in ("", None):
            extra = {} if portal_tier is None else {"tier": portal_tier}
            project = _open_project("E-TIER", **extra)
            for existing in ("Tier 1", "Tier 3", "1"):
                plan, sent, logs, _opp_row = self._plan(project, existing)
                self.assertEqual(plan["puts"], [])
                self.assertEqual(sent, {})
                self.assertEqual(plan["tierChanges"], [])
                self.assertNotIn("tier change", logs)
                self.assertNotIn(FIELD_EMPOWER_TIER, sent)
        # An explicit approved column that is blank does not fall back to `tier`.
        explicit = _open_project("E-TIER", tier="Tier I - Low Income", approvedIncomeTier="")
        plan, sent, logs, _opp_row = self._plan(explicit, "Tier 3", drop_fields={FIELD_LAST_SYNCED})
        self.assertNotIn(FIELD_EMPOWER_TIER, sent)
        self.assertEqual(plan["tierChanges"], [])
        self.assertEqual(plan["tierSkips"], [])
        self.assertNotIn("tier change", logs)

    def test_empty_portal_tier_is_not_added_to_another_field_write(self):
        project = _open_project("E-TIER", tier="")
        plan, sent, logs, _opp_row = self._plan(project, "Tier 3", drop_fields={FIELD_LAST_SYNCED})
        self.assertEqual(sent, {FIELD_LAST_SYNCED: "2026-12-01"})
        self.assertEqual(plan["tierChanges"], [])
        self.assertNotIn("tier change", logs)

    def test_approved_tier_fills_an_empty_opportunity(self):
        spellings = {
            "Tier 1": "Tier 1",
            "1": "Tier 1",
            "Tier I": "Tier 1",
            "Tier I - Low Income": "Tier 1",
            "Tier 3": "Tier 3",
            "3": "Tier 3",
            "Tier III": "Tier 3",
            "Tier III - Moderate Income": "Tier 3",
        }
        for raw, option in spellings.items():
            project = _open_project("E-TIER", tier=raw, stepStatus="New")
            plan, sent, logs, _opp_row = self._plan(project, None)
            self.assertEqual(sent, {FIELD_EMPOWER_TIER: option}, raw)
            self.assertEqual(
                plan["tierChanges"],
                [{"enrollmentId": "E-TIER", "oppId": "opp-tier", "old": "", "new": option}],
                raw,
            )
            self.assertIn(
                f"empower_ghl_sync tier change opp=opp-tier old=(empty) new={option}",
                logs,
            )
            self.assertEqual(plan["tierSkips"], [])

    def test_matching_tier_is_not_written_again(self):
        pairs = (
            ("Tier 1", "Tier I - Low Income"),
            ("Tier 1", "1"),
            ("Tier 1", "Tier 1"),
            ("1", "Tier I - Low Income"),
            ("Tier 3", "Tier III - Moderate Income"),
            ("Tier 3", "3"),
            ("Tier III - Moderate Income", "Tier 3"),
        )
        for existing, raw in pairs:
            project = _open_project("E-TIER", tier=raw)
            plan, sent, logs, _opp_row = self._plan(project, existing)
            self.assertEqual(plan["puts"], [], (existing, raw))
            self.assertEqual(sent, {})
            self.assertEqual(plan["tierChanges"], [])
            self.assertNotIn("tier change", logs)

    def test_different_approved_tier_replaces_the_opportunity(self):
        cases = (
            ("Tier 1", "Tier III - Moderate Income", "Tier 3"),
            ("Tier 1", "3", "Tier 3"),
            ("Tier 3", "Tier I - Low Income", "Tier 1"),
            ("Tier 3", "Tier 1", "Tier 1"),
            ("Tier 2", "Tier 1", "Tier 1"),
        )
        for existing, raw, option in cases:
            project = _open_project("E-TIER", tier=raw)
            plan, sent, logs, _opp_row = self._plan(project, existing)
            self.assertEqual(sent, {FIELD_EMPOWER_TIER: option}, (existing, raw))
            self.assertEqual(plan["tierChanges"][0]["old"], existing)
            self.assertEqual(plan["tierChanges"][0]["new"], option)
            self.assertIn(
                f"empower_ghl_sync tier change opp=opp-tier old={existing} new={option}",
                logs,
            )

    def test_second_sync_after_the_write_does_not_log_again(self):
        project = _open_project("E-TIER", tier="Tier I - Low Income")
        plan, sent, logs, opp = self._plan(project, None)
        self.assertEqual(sent, {FIELD_EMPOWER_TIER: "Tier 1"})
        self.assertIn("tier change", logs)
        opp["customFields"].append({"id": FIELD_EMPOWER_TIER, "fieldValueString": "Tier 1"})
        link = _exact_link("E-TIER", "opp-tier")
        again_logs = StringIO()
        with redirect_stderr(again_logs):
            again = run_shadow_sync(
                [project],
                [opp],
                existing_links={link["enrollment_id"]: link},
                now=DEC1_NOW,
                dry_run=True,
            )
        self.assertEqual(again["puts"], [])
        self.assertEqual(again["tierChanges"], [])
        self.assertNotIn("tier change", again_logs.getvalue())

    def test_pending_or_requested_tier_is_not_written(self):
        cases = (
            {"tier": "Pending"},
            {"tier": "Requested"},
            {"tier": "Tier 1 - Pending"},
            {"tier": "Tier 3 (requested)"},
            {"tier": "In Review"},
            {"tier": "", "requestedIncomeTier": "Tier 1"},
            {"approvedIncomeTier": "Pending", "tier": "Tier 1"},
        )
        for extra in cases:
            project = _open_project("E-TIER", **extra)
            plan, sent, logs, _opp_row = self._plan(project, None, drop_fields={FIELD_LAST_SYNCED})
            self.assertNotIn(FIELD_EMPOWER_TIER, sent, extra)
            self.assertEqual(plan["tierChanges"], [], extra)
            self.assertNotIn("tier change", logs)
            self.assertEqual(plan["tierSkips"][0]["reason"], "unapproved", extra)
            self.assertIn("reason=unapproved", logs)

    def test_unknown_tier_is_not_written_and_is_logged(self):
        for raw in ("Tier 2", "Tier II", "2", "II", "EmPower+ - Low Income", "Market Rate", "Tier 10"):
            project = _open_project("E-TIER", tier=raw)
            plan, sent, logs, _opp_row = self._plan(project, "Tier 1", drop_fields={FIELD_LAST_SYNCED})
            self.assertNotIn(FIELD_EMPOWER_TIER, sent, raw)
            self.assertIn(FIELD_LAST_SYNCED, sent, raw)
            self.assertEqual(plan["tierChanges"], [], raw)
            self.assertEqual(plan["tierSkips"][0]["reason"], "unknown", raw)
            self.assertEqual(plan["tierSkips"][0]["value"], raw)
            self.assertIn(f"reason=unknown value={raw}", logs)
            self.assertNotIn("tier change", logs)

    def test_hold_and_other_pipeline_do_not_write_a_tier(self):
        comfort = _open_project("E-TIER", tier="Tier I - Low Income", program="Comfort Home")
        plan, sent, logs, _opp_row = self._plan(comfort, None)
        self.assertEqual(plan["puts"], [])
        self.assertEqual(plan["tierChanges"], [])
        self.assertNotIn("tier change", logs)
        self.assertEqual({row["reason"] for row in plan["stageSkips"]}, {"comfort_home"})

        rea = _open_project("E-TIER", tier="3", program="REA")
        plan, _sent, logs, _opp_row = self._plan(rea, "Tier 1")
        self.assertEqual(plan["puts"], [])
        self.assertNotIn("tier change", logs)

        project = _open_project("E-TIER", tier="Tier III - Moderate Income")
        desired = empower_ghl_sync.desired_fields(project, None, stall="", today=DEC1_NOW.date())
        opp = _opp("opp-tier", EMPOWER_PIPELINE_ID, "c-tier", pipelineStageId=WORKSCOPE_SUBMITTED, customFields=[])
        link = _exact_link("E-TIER", "opp-tier", other=True)
        logs_buf = StringIO()
        with redirect_stderr(logs_buf):
            other = run_shadow_sync(
                [project],
                [opp],
                existing_links={link["enrollment_id"]: link},
                now=DEC1_NOW,
                dry_run=True,
            )
        self.assertEqual(other["puts"], [])
        self.assertEqual(other["tierChanges"], [])
        self.assertNotIn("tier change", logs_buf.getvalue())
        self.assertIn(FIELD_EMPOWER_TIER, desired)
        self.assertEqual(desired[FIELD_EMPOWER_TIER], "Tier 3")

    def test_dry_run_plans_the_tier_and_does_not_call_ghl(self):
        project = _open_project("E-TIER", tier="Tier I - Low Income")
        calls = []

        def client(method, path, body):
            calls.append((method, path, body))
            raise AssertionError(path)

        link = _exact_link("E-TIER", "opp-tier")
        opp = _opp(
            "opp-tier",
            EMPOWER_PIPELINE_ID,
            "c-tier",
            pipelineStageId=WORKSCOPE_SUBMITTED,
            customFields=[],
        )
        logs = StringIO()
        with redirect_stderr(logs):
            plan = run_shadow_sync(
                [project],
                [opp],
                existing_links={link["enrollment_id"]: link},
                now=DEC1_NOW,
                dry_run=True,
                client=client,
            )
        self.assertEqual(calls, [])
        self.assertEqual(plan["tierChanges"][0]["new"], "Tier 1")
        self.assertIn("tier change opp=opp-tier old=(empty) new=Tier 1", logs.getvalue())
        body = empower_ghl_sync.opportunity_put_body(
            [
                {"id": CONTACT_FIELD_EMPOWER_TIER, "fieldValue": "Tier 1"},
                {"id": FIELD_EMPOWER_TIER, "fieldValue": "Tier 1"},
                {"id": FIELD_EMPOWER_TIER, "fieldValue": ""},
            ],
            "",
        )
        self.assertEqual(body, {"customFields": [{"id": FIELD_EMPOWER_TIER, "fieldValue": "Tier 1"}]})
        self.assertNotIn(CONTACT_FIELD_EMPOWER_TIER, empower_ghl_sync.WRITABLE_FIELDS)
        self.assertIn(CONTACT_FIELD_EMPOWER_TIER, empower_ghl_sync.NEVER_WRITE_FIELD_IDS)

    def test_ingest_keeps_the_approved_column_and_drops_a_requested_tier(self):
        from empower_portal_ingest import validate_payload

        cleaned = validate_payload(
            {
                "snapshot": "2026-12-10_am",
                "checkedAt": "Thu Dec 10, 9:25 AM Phoenix",
                "projects": [
                    {
                        "id": "1177818",
                        "status": "Open",
                        "tier": "Tier I - Low Income",
                        "requestedIncomeTier": "Tier 3",
                        "stepStatus": "New",
                    }
                ],
                "changes": [],
                "history": [],
            }
        )
        self.assertIsNotNone(cleaned)
        project = cleaned["projects"][0]
        self.assertEqual(project["tier"], "Tier I - Low Income")
        self.assertNotIn("requestedIncomeTier", project)
        self.assertEqual(empower_ghl_sync.approved_income_tier(project)["value"], "Tier 1")


class StageEventTests(unittest.TestCase):
    def test_open_close_and_stable_doc_id(self):
        stage_a = GHL_STAGE_ID_BY_NAME["Audit Confirmed"]
        stage_b = GHL_STAGE_ID_BY_NAME["Awaiting Results"]
        now = "2026-11-25T09:00:00-07:00"
        opp = _opp("opp-1", EMPOWER_PIPELINE_ID, "c-1", pipelineStageId=stage_a, assignedTo="owner-1")
        first = diff_ghl_stage_events({}, [opp], {"opp-1": "E-1"}, now_iso=now)
        self.assertEqual(len(first), 1)
        doc_id, body = first[0]
        self.assertEqual(doc_id, event_doc_id("opp-1", stage_a, now))
        self.assertEqual(doc_id, hashlib.sha1(f"opp-1|{stage_a}|{now}".encode("utf-8")).hexdigest()[:20])
        self.assertFalse(body["first_seen_is_start"])
        self.assertIsNone(body["ended_at"])
        self.assertEqual(body["enrollment_id"], "E-1")
        self.assertEqual(body["source"], "sync")

        again = diff_ghl_stage_events(open_map_from_docs(first), [opp], {"opp-1": "E-1"}, now_iso=now)
        self.assertEqual(again, [])

        later = "2026-11-26T09:00:00-07:00"
        moved = dict(opp)
        moved["pipelineStageId"] = stage_b
        changed = diff_ghl_stage_events(open_map_from_docs(first), [moved], {"opp-1": "E-1"}, now_iso=later)
        ended = [row for row in changed if row[1].get("ended_at")]
        opened = [row for row in changed if row[1].get("ended_at") is None]
        self.assertEqual(len(ended), 1)
        self.assertEqual(len(opened), 1)
        self.assertEqual(ended[0][0], doc_id)
        self.assertTrue(opened[0][1]["first_seen_is_start"])
        self.assertEqual(opened[0][0], event_doc_id("opp-1", stage_b, later))


class AlertTests(unittest.TestCase):
    def _jobs(self):
        projects = [
            {
                "id": "E-AUDIT",
                "customer": "Quinn Audit",
                "status": "Open",
                "step": "Workscope Submission",
                "stepStatus": "New",
                "onTodo": True,
                "due": "11/20/2026",
                "auditDate": "12/2/2026",
            },
            {
                "id": "E-REVIEW",
                "customer": "Remy Review",
                "status": "Open",
                "step": "Workscope Review",
                "onTodo": False,
            },
            {
                "id": "E-ASSIGN",
                "customer": "Casey Assign",
                "status": "Open",
                "step": "Contractor Assignment",
                "onTodo": False,
            },
            {
                "id": "E-SCOPE",
                "customer": "Wynn Scope",
                "status": "Open",
                "step": "Workscope Submission",
                "stepStatus": "Submitted",
                "onTodo": True,
                "enrolled": "9/1/2026",
            },
            {
                "id": "E-FPS",
                "customer": "Finn Submit",
                "status": "Open",
                "step": "Final Project Submission",
                "stepStatus": "Unscheduled",
                "onTodo": True,
                "enrolled": "8/1/2026",
            },
        ]
        events = [
            {"enrollment_id": "E-REVIEW", "ended_at": None, "first_seen_at": "2026-11-02T09:00:00-07:00", "stage": "Workscope Review"},
            {"enrollment_id": "E-ASSIGN", "ended_at": None, "first_seen_at": "2026-10-01T09:00:00-07:00", "stage": "Contractor Assignment"},
        ]
        return projects, events

    def test_stall_rules_dedup_and_resolution(self):
        projects, events = self._jobs()
        audit = evaluate_jobs([projects[0]], [], [], [], [], date(2026, 11, 18))
        self.assertEqual([row["rule_id"] for row in audit], ["audit_after_due"])
        self.assertEqual(audit[0]["owner_role"], "steven")
        self.assertEqual(audit[0]["severity"], "red")
        self.assertIn("text", audit[0]["channels"])

        review = evaluate_jobs([projects[1]], [], [], [events[0]], [], date(2026, 11, 10))
        self.assertEqual(review[0]["rule_id"], "workscope_review")
        self.assertGreater(review[0]["summary"].find("5"), -1)

        assign = evaluate_jobs([projects[2]], [], [], [events[1]], [], date(2026, 10, 16))
        self.assertEqual(assign[0]["rule_id"], "contractor_assignment")

        scope = evaluate_jobs([projects[3]], [], [], [], [], date(2026, 10, 2))
        self.assertEqual(scope[0]["rule_id"], "workscope_submitted")
        self.assertEqual(scope[0]["severity"], "red")

        final = evaluate_jobs([projects[4]], [], [], [], [], date(2026, 10, 16))
        self.assertEqual(final[0]["rule_id"], "install_scheduled")
        self.assertEqual(final[0]["severity"], "red")
        closed = dict(projects[1])
        closed["status"] = "Closed"
        self.assertEqual(evaluate_jobs([closed], [], [], [events[0]], [], date(2026, 11, 10)), [])

        calls = []

        def creator(alert):
            calls.append(alert["rule_id"])
            return "task-1"

        open_alerts = {}
        changed = apply_alerts(open_alerts, scope, "2026-10-02T09:00:00-07:00", task_creator=creator, texts_on=False)
        self.assertEqual(calls, ["workscope_submitted"])
        doc_id, body = changed[0]
        self.assertEqual(doc_id, alert_doc_id("workscope_submitted", "E-SCOPE"))
        self.assertEqual(body["ghl_task_id"], "task-1")
        self.assertIsNone(body["resolved_at"])
        open_alerts = {doc_id: (doc_id, body)}
        apply_alerts(open_alerts, scope, "2026-10-03T09:00:00-07:00", task_creator=creator, texts_on=False)
        self.assertEqual(calls, ["workscope_submitted"])
        cleared = apply_alerts(open_alerts, [], "2026-10-04T09:00:00-07:00", task_creator=creator, texts_on=False)
        self.assertEqual(cleared[0][1]["resolved_at"], "2026-10-04T09:00:00-07:00")
        self.assertEqual(calls, ["workscope_submitted"])


class DigestTests(unittest.TestCase):
    def test_digest_filters_people_and_resend_payload(self):
        alerts = [
            {
                "rule_id": "audit_after_due",
                "severity": "red",
                "entity_key": "E-AUDIT",
                "customer": "Quinn Audit",
                "owner_role": "steven",
                "summary": "Booked audit date is after the NYHEP workscope due date",
                "resolved_at": None,
            },
            {
                "rule_id": "workscope_review",
                "severity": "warn",
                "entity_key": "E-REVIEW",
                "customer": "Remy Review",
                "owner_role": "brooke",
                "summary": "Workscope review is past 5 business days",
                "resolved_at": None,
            },
        ]
        recipients = {
            "steven": ["steven.synthetic@example.com"],
            "brooke": ["brooke.synthetic@example.com"],
            "tyler": ["tyler.synthetic@example.com"],
            "evan": ["evan.synthetic@example.com"],
            "adam": ["adam.synthetic@example.com"],
        }
        monday = date(2026, 11, 23)
        messages = build_digest_messages(
            alerts,
            as_of=monday,
            recipients=recipients,
            stage_counts={"Workscope Review": 2, "Payment": 1},
        )
        by_role = {row["role"]: row for row in messages}
        self.assertIn("Quinn Audit", by_role["steven"]["html"])
        self.assertNotIn("Remy Review", by_role["steven"]["html"])
        self.assertIn("Remy Review", by_role["brooke"]["html"])
        self.assertNotIn("Quinn Audit", by_role["brooke"]["html"])
        self.assertIn("Quinn Audit", by_role["tyler"]["html"])
        self.assertIn("Remy Review", by_role["evan"]["html"])
        self.assertIn("Workscope Review: 2", by_role["adam"]["html"])
        self.assertNotIn("Quinn Audit", by_role["adam"]["html"])
        tuesday = build_digest_messages(alerts, as_of=date(2026, 11, 24), recipients=recipients, stage_counts={"Payment": 1})
        self.assertNotIn("adam", {row["role"] for row in tuesday})

        sent = []

        def transport(payload):
            sent.append(payload)
            return {"id": "email_test"}

        dry = deliver_digest(alerts, as_of=monday, recipients=recipients, stage_counts={"Payment": 1}, dry_run=True, send=True)
        self.assertEqual(dry["sent"], 0)
        self.assertTrue(dry["payloads"])
        self.assertEqual(dry["payloads"][0]["to"], ["steven.synthetic@example.com"])
        self.assertIn("html", dry["payloads"][0])
        self.assertEqual(sent, [])

        with patch.dict(os.environ, {"EMPOWER_ALERTS_ENABLED": "true"}, clear=False):
            os.environ.pop("RESEND_API_KEY", None)
            missing = deliver_digest(
                alerts,
                as_of=monday,
                recipients=recipients,
                dry_run=False,
                send=True,
                transport=transport,
            )
        self.assertEqual(missing["error"], "missing_env")
        self.assertEqual(missing["missing"], ["RESEND_API_KEY"])
        self.assertEqual(sent, [])

        with patch.dict(os.environ, {"EMPOWER_ALERTS_ENABLED": "true", "RESEND_API_KEY": "test-key"}):
            sent_result = deliver_digest(
                alerts,
                as_of=date(2026, 11, 24),
                recipients=recipients,
                dry_run=False,
                send=True,
                transport=transport,
            )
        self.assertEqual(sent_result["sent"], 4)
        self.assertEqual(sent[0]["to"], ["steven.synthetic@example.com"])
        self.assertIn("subject", sent[0])
        self.assertIn("from", sent[0])
        self.assertNotIn("test-key", json.dumps(sent))


if __name__ == "__main__":
    unittest.main()


class GhlUserAgentTests(unittest.TestCase):
    def test_put_and_contact_search_send_a_user_agent(self):
        import urllib.request
        from unittest import mock

        import empower_ghl_sync as sync
        from metrics import empower_linker
        from metrics.empower_ids import GHL_USER_AGENT

        seen = []

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"{}"

        def fake_urlopen(request, timeout=0):
            seen.append(request.get_header("User-agent"))
            return _Resp()

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            sync.ghl_http("PUT", "/opportunities/x", {"customFields": []}, "key")
            empower_linker._ghl_readonly_get(
                "/contacts/", {"query": "a"}, opener=lambda req: (seen.append(req.get_header("User-agent")) or {}), location_id="loc"
            )
        self.assertEqual(seen, [GHL_USER_AGENT, GHL_USER_AGENT])

    def test_contact_search_failure_does_not_stop_matching(self):
        from metrics import empower_linker

        def boom(request):
            raise RuntimeError("blocked")

        body = empower_linker.match_job({"id": "E-X", "customer": "Pat Q", "status": "Open"}, None, [], {}, None, opener=boom)
        self.assertEqual(body.get("enrollment_id"), "E-X")



class StageAlignmentTests(unittest.TestCase):
    """Dec 2, 2026: GHL stages after Portal Creation carry the NYHEP step names."""

    def test_every_empower_portal_step_maps_to_the_stage_of_the_same_name(self):
        from metrics.empower_ids import GHL_STAGE_ID_BY_NAME, NYHEP_STAGE_TARGET

        for step in (
            "Contractor Assignment",
            "Enrollment Acceptance",
            "Workscope Submission",
            "Workscope Review",
            "Provisional Approval",
            "Final Project Submission",
            "Final Project Review",
            "Final Technical Review",
            "Funding Allocations",
            "Payment",
        ):
            self.assertEqual(NYHEP_STAGE_TARGET[step], step)
            self.assertIn(step, GHL_STAGE_ID_BY_NAME)

    def test_portal_steps_are_in_pipeline_order(self):
        order = [
            "Contractor Assignment",
            "Enrollment Acceptance",
            "Workscope Submission",
            "Workscope Review",
            "Provisional Approval",
            "Final Project Submission",
            "Final Project Review",
            "Final Technical Review",
            "Funding Allocations",
            "Payment",
        ]
        positions = [NYHEP_STAGE_POS[step] for step in order]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(len(set(positions)), len(positions))

    def test_existing_stage_ids_are_unchanged(self):
        from metrics.empower_ids import GHL_STAGE_ID_BY_NAME

        kept = {
            "Portal Creation Needed": "81524518-3f46-4944-91e1-bfea838ec3a0",
            "Contractor Assignment": "bf590a3a-f190-458e-9d40-b0b41d0690ea",
            "Enrollment Acceptance": "1d581ade-b0c3-4533-82f6-7e965e29c61b",
            "Workscope Submission": "b45b7305-e86b-45dc-907b-7efe38145777",
            "Workscope Review": "2ad890e9-0600-4b7d-b027-198337a64832",
            "Final Project Submission": "ebd02c0d-f961-4622-9306-a9bb1eee9cd7",
            "Final Project Review": "8260f5af-fa43-4100-9c98-cfe769045e10",
            "Funding Allocations": "174ba8af-9d3d-4187-8a10-1f973fde65fb",
            "Payment": "fd01c786-a48d-4eac-9245-b4e1ad79d18c",
        }
        for name, stage_id in kept.items():
            self.assertEqual(GHL_STAGE_ID_BY_NAME[name], stage_id)
        self.assertEqual(len(GHL_STAGES), 22)

    def test_opps_in_ghl_only_stages_are_moved_to_the_portal_stage(self):
        from metrics.empower_ids import EMPOWER_PIPELINE_ID, GHL_STAGE_ID_BY_NAME

        for stage in GHL_ONLY_STAGE_NAMES:
            for step in ("Workscope Submission", "Workscope Review", "Payment"):
                opp = {"id": "o", "pipelineId": EMPOWER_PIPELINE_ID, "pipelineStageId": GHL_STAGE_ID_BY_NAME[stage], "status": "open"}
                stage_id, reason = empower_ghl_sync.portal_pipeline_stage_id({"id": "E", "step": step, "status": "Open"}, opp)
                self.assertEqual((stage_id, reason), (GHL_STAGE_ID_BY_NAME[step], ""))

    def test_former_held_opp_now_follows_the_portal(self):
        from metrics.empower_ids import EMPOWER_PIPELINE_ID, GHL_STAGE_ID_BY_NAME

        opp = {"id": HELD_OPP, "pipelineId": EMPOWER_PIPELINE_ID, "pipelineStageId": GHL_STAGE_ID_BY_NAME["Sales Appointment Demo"], "status": "open"}
        stage_id, reason = empower_ghl_sync.portal_pipeline_stage_id({"id": "E-X", "step": "Workscope Review", "status": "Open"}, opp)
        self.assertEqual((stage_id, reason), (GHL_STAGE_ID_BY_NAME["Workscope Review"], ""))

    def test_comfort_home_and_rea_assessment_steps_map_to_live_stages(self):
        from metrics.empower_ids import NYHEP_STAGE_TARGET

        live = {
            "Portal Creation Needed",
            "Contractor Assignment",
            "Enrollment Acceptance",
            "Workscope Submission",
            "Workscope Review",
            "Provisional Approval",
            "Final Project Submission",
            "Final Project Review",
            "Final Technical Review",
            "Funding Allocations",
            "Payment",
        }
        self.assertEqual(NYHEP_STAGE_TARGET["Assessment Submission"], "Workscope Submission")
        self.assertEqual(NYHEP_STAGE_TARGET["Assessment Started"], "Workscope Submission")
        self.assertEqual(NYHEP_STAGE_TARGET["Assessment Review"], "Workscope Review")
        self.assertTrue(set(NYHEP_STAGE_TARGET.values()) <= live)

    def test_provisional_approval_and_final_technical_review_get_their_own_stage(self):
        from metrics.empower_ids import EMPOWER_PIPELINE_ID, GHL_STAGE_ID_BY_NAME

        for step, current in (("Provisional Approval", "Workscope Review"), ("Final Technical Review", "Final Project Review")):
            opp = {"id": "o", "pipelineId": EMPOWER_PIPELINE_ID, "pipelineStageId": GHL_STAGE_ID_BY_NAME[current], "status": "open"}
            stage_id, reason = empower_ghl_sync.portal_pipeline_stage_id({"id": "E", "step": step, "status": "Open"}, opp)
            self.assertEqual((stage_id, reason), (GHL_STAGE_ID_BY_NAME[step], ""))
