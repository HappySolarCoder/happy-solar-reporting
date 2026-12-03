# -*- coding: utf-8 -*-

"""Draft Buffalo override JSON. Read-only, no customer PII, one sales call."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
METRICS = API / "metrics"
for path in (str(API), str(METRICS)):
    if path not in sys.path:
        sys.path.insert(0, path)

import buffalo_override_draft as draft  # noqa: E402
import sales  # noqa: E402

TOKEN = "draft-test-token"
PII_NAME = "PiiCustomerSentinel"
PII_EMAIL = "pii-sentinel@example.test"
PII_PHONE = "5550199000"
PII_ADDRESS = "123SecretStreetSentinel"
SOLD_FIELD = "P9oBjgbZjJdeE0OkBj9T"
SETTER_FIELD = "Eq4NLTSkJ56KTxbxypuE"
SETTER_FALLBACK_FIELD = "Xhy6k4xfHRJ6s5IbfA5x"
LEAD_FIELD = "hd5QqHEOVSsPom5bJ32P"
BUFFALO_SOLD = "7981f111-73f2-4593-9662-6b95d99bf51a"
BUFFALO_CANCELLED = "adf3106e-d371-47ff-ab9e-6f7f33ecf415"
ROW_KEYS = (
    "oppId",
    "contactId",
    "stage",
    "soldDate",
    "closer",
    "closerUserId",
    "setterLastName",
    "channel",
    "systemSizeRaw",
    "watts",
    "sizeFlag",
)
RESPONSE_KEYS = (
    "draft",
    "label",
    "contract",
    "rows",
    "goals",
    "officeSalesByMonth",
    "debug",
)
FORBIDDEN_KEYS = {
    "name",
    "firstName",
    "lastName",
    "email",
    "phone",
    "address",
    "address1",
    "street",
    "customerName",
    "contact_name",
    "customFields",
    "sample_rows",
    "lastName_contact",
}


def _load_index():
    spec = importlib.util.spec_from_file_location("hs_index_buffalo_draft", API / "index.py")
    if spec is None or spec.loader is None:
        raise ImportError("Cannot load api/index.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Body:
    def __init__(self):
        self.buf = BytesIO()

    def write(self, data):
        self.buf.write(data)


class _Request:
    def __init__(self, path, headers=None):
        self.path = path
        self.headers = headers or {}
        self.wfile = _Body()
        self.status = None
        self.sent = []

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.sent.append((key, value))

    def end_headers(self):
        return None


def invoke(path, headers=None, method="GET"):
    req = _Request(path, headers)
    getattr(draft.handler, f"do_{method}")(req)
    raw = req.wfile.buf.getvalue().decode("utf-8")
    return req.status, dict(req.sent), raw


def _auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


class _Snap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return None if self._data is None else dict(self._data)


class _Ref:
    def __init__(self, store, doc_id):
        self._store = store
        self.id = doc_id

    def get(self):
        return _Snap(self.id, self._store.get(self.id))


class _Query:
    def __init__(self, store, filters=()):
        self._store = store
        self._filters = tuple(filters)

    def where(self, field, op, value):
        return _Query(self._store, self._filters + ((field, op, value),))

    def limit(self, _count):
        return self

    def stream(self):
        for doc_id, data in self._store.items():
            if all(self._match(data.get(field), op, value) for field, op, value in self._filters):
                yield _Snap(doc_id, data)

    @staticmethod
    def _match(have, op, value):
        if op == "in":
            return have in value
        return have == value


class _Collection(_Query):
    def document(self, doc_id):
        return _Ref(self._store, doc_id)


class FakeDb:
    def __init__(self, collections):
        self._collections = collections

    def collection(self, name):
        return _Collection(self._collections.setdefault(name, {}))

    def get_all(self, refs):
        return [ref.get() for ref in refs]


def _contact(contact_id, sold, lead, setter, fallback, system_size):
    fields = [{"id": SOLD_FIELD, "value": f"{sold}T00:00:00.000Z"}]
    if lead is not None:
        fields.append({"id": LEAD_FIELD, "value": lead, "fieldValueString": "Doors"})
    if setter is not None:
        fields.append({"id": SETTER_FIELD, "value": setter})
    if fallback is not None:
        fields.append({"id": SETTER_FALLBACK_FIELD, "value": fallback})
    fields.append({"id": "not-a-reported-field", "value": PII_EMAIL})
    return {
        "id": contact_id,
        "name": PII_NAME,
        "firstName": "Pii",
        "lastName": "Customer",
        "email": PII_EMAIL,
        "phone": PII_PHONE,
        "address": PII_ADDRESS,
        "address1": PII_ADDRESS,
        "assignedTo": PII_EMAIL,
        "system_size": system_size,
        "customFields": fields,
    }


def _opp(opp_id, contact_id, owner, stage, pipeline):
    return {
        "id": opp_id,
        "name": PII_NAME,
        "contactId": contact_id,
        "assignedTo": owner,
        "pipelineStageId": stage,
        "pipelineId": pipeline,
        "email": PII_EMAIL,
        "phone": PII_PHONE,
        "address": PII_ADDRESS,
    }


def november_db():
    contacts = {
        "c1": _contact("c1", "2026-11-02", "Doors", "Hand", "Ignored", 6.96),
        "c2": _contact("c2", "2026-11-03", "3PL", "Buffalo", "Nguyen", 8600),
        "c3": _contact("c3", "2026-11-04", "Self Gen", "Simpson", None, "10,440"),
        "c4": _contact("c4", "2026-11-05", None, "Fino", None, 250000),
        "c5": _contact("c5", "2026-11-06", "", "", None, ""),
        "c7": _contact("c7", "2026-10-31", "Doors", "Hand", None, 7.2),
        "c8": _contact("c8", "2026-11-08", "Doors", "Hand", None, 8),
        "c9": _contact("c9", "2026-11-09", "Doors", "Hand", None, 9),
    }
    opps = {
        "o1": _opp("o1", "c1", "u-zach", BUFFALO_SOLD, "pipe-buffalo"),
        "o2": _opp("o2", "c2", "u-rueben", BUFFALO_SOLD, "pipe-buffalo"),
        "o3": _opp("o3", "c3", "u-brooke", BUFFALO_SOLD, "pipe-buffalo"),
        "o4": _opp("o4", "c4", "u-mark", BUFFALO_CANCELLED, "pipe-buffalo"),
        "o5": _opp("o5", "c5", "u-zach", BUFFALO_SOLD, "pipe-buffalo"),
        "o6": _opp("o6", "c1", "u-zach", BUFFALO_SOLD, "pipe-buffalo"),
        "o7": _opp("o7", "c7", "u-zach", BUFFALO_SOLD, "pipe-buffalo"),
        "o8": _opp("o8", "c8", "u-quincy", BUFFALO_SOLD, "pipe-rochester"),
        "o9": _opp("o9", "c9", "u-zach", "not-a-sold-stage", "pipe-buffalo"),
    }
    roster = {
        "u-zach": {"ghl_user_id": "u-zach", "display_name": "Zach Maecker"},
        "u-rueben": {"ghl_user_id": "u-rueben", "display_name": "Rueben Hand"},
        "u-brooke": {"ghl_user_id": "u-brooke", "display_name": "Brooke Simpson"},
        "u-mark": {"ghl_user_id": "u-mark", "display_name": "Mark Fino"},
        "u-quincy": {"ghl_user_id": "u-quincy", "display_name": "Quincy Sermons"},
    }
    pipelines = {
        "pipe-buffalo": {"id": "pipe-buffalo", "name": "Buffalo"},
        "pipe-rochester": {"id": "pipe-rochester", "name": "Rochester"},
    }
    return FakeDb(
        {
            "ghl_opportunities_v2": opps,
            "ghl_contacts_v2": contacts,
            "ghl_pipelines_v2": pipelines,
            "roster_people_v1": roster,
            "ghl_users_v2": {},
        }
    )


def _keys(value, found):
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(key)
            _keys(item, found)
    elif isinstance(value, list):
        for item in value:
            _keys(item, found)


def _buffalo_documents():
    return [
        (
            "scope:territory:Buffalo",
            json.dumps(
                {
                    "accountGoals": [
                        {
                            "scope": "territory",
                            "territory": "Buffalo",
                            "metricKey": "sales",
                            "periodId": "2026-10",
                            "target": 37,
                            "unit": "count",
                        },
                        {
                            "scope": "territory",
                            "territory": "Buffalo",
                            "metricKey": "sales",
                            "periodId": "2026-11",
                            "target": 21,
                            "unit": "count",
                            "note": PII_NAME,
                        },
                    ]
                }
            ),
        ),
        (
            "scope:territory:Virtual/Sweeper",
            json.dumps(
                {
                    "accountGoals": [
                        {
                            "scope": "territory",
                            "territory": "Virtual/Sweeper",
                            "metricKey": "sales",
                            "periodId": "2026-04",
                            "target": 7,
                            "unit": "count",
                        }
                    ]
                }
            ),
        ),
    ]


class WattsTests(unittest.TestCase):
    def test_documented_sizes(self):
        cases = (
            (6.96, 6960, None),
            ("6.96", 6960, None),
            (8600, 8600, None),
            ("10,440", 10440, None),
            (250000, None, "unit error"),
            ("", None, "missing"),
        )
        for raw, watts, flag in cases:
            with self.subTest(raw=raw):
                self.assertEqual(draft.normalize_watts(raw), (watts, flag))

    def test_boundaries_and_unparseable(self):
        self.assertEqual(draft.normalize_watts(100), (100, None))
        self.assertEqual(draft.normalize_watts(100000), (100000, None))
        self.assertEqual(draft.normalize_watts(100001), (None, "unit error"))
        self.assertEqual(draft.normalize_watts(None), (None, "missing"))
        self.assertEqual(draft.normalize_watts("n/a"), (None, "missing"))
        self.assertEqual(draft.normalize_watts({"kw": 6}), (None, "missing"))


class SetterAndChannelTests(unittest.TestCase):
    def setUp(self):
        self.contract = sales.SalesMetricContract()

    def _contact(self, primary, fallback, lead=None, lead_string=None):
        fields = [
            {
                "id": SETTER_FIELD,
                "value": primary,
                "fieldValueString": fallback if primary in (None, "") else None,
            }
        ]
        if fallback is not None:
            fields.append({"id": SETTER_FALLBACK_FIELD, "value": fallback})
        if lead is not None or lead_string is not None:
            fields.append({"id": LEAD_FIELD, "value": lead, "fieldValueString": lead_string})
        return {"customFields": fields}

    def test_invalid_primary_uses_fallback(self):
        for bad in ("Buffalo", "rochester", "doors", "phones", "3pl", "none", "virtual", "syracuse"):
            contact = self._contact(bad, "Nguyen")
            self.assertEqual(draft.setter_last_name(contact, self.contract), "Nguyen", bad)

    def test_blank_primary_uses_field_value_string_or_fallback(self):
        self.assertEqual(draft.setter_last_name(self._contact("", "Maecker"), self.contract), "Maecker")
        self.assertEqual(draft.setter_last_name(self._contact("Hand", "Ignored"), self.contract), "Hand")
        self.assertEqual(draft.setter_last_name(self._contact("doors", None), self.contract), "doors")

    def test_channel_uses_lead_gen_value_only(self):
        contact = self._contact("Hand", None, lead="", lead_string="Doors")
        self.assertEqual(draft.channel_label(contact, self.contract), "none")
        doors = self._contact("Hand", None, lead="Doors")
        self.assertEqual(draft.channel_label(doors, self.contract), "Doors")
        quick = self._contact("Hand", None, lead="FB Quick Form")
        self.assertEqual(draft.channel_label(quick, self.contract), "Inbound")


class AuthTests(unittest.TestCase):
    def setUp(self):
        draft._CACHE.clear()

    def test_missing_and_wrong_token_are_401(self):
        with patch.dict(os.environ, {draft.TOKEN_ENV: TOKEN}), patch.object(
            draft, "get_db", side_effect=AssertionError("db")
        ), patch.object(draft, "compute_sales", side_effect=AssertionError("sales")):
            missing, _, missing_body = invoke("/api/metrics/buffalo_override_draft")
            wrong, headers, wrong_body = invoke(
                "/api/metrics/buffalo_override_draft?token=" + TOKEN,
                {"Authorization": "Bearer not-the-token"},
            )
            query_only, _, query_body = invoke("/api/metrics/buffalo_override_draft?token=" + TOKEN)
        self.assertEqual(missing, 401)
        self.assertEqual(wrong, 401)
        self.assertEqual(query_only, 401)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        for body in (missing_body, wrong_body, query_body):
            self.assertNotIn(TOKEN, body)
            self.assertNotIn("rows", body)

    def test_unset_env_is_503_even_with_a_bearer(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(draft.TOKEN_ENV, None)
            with patch.object(draft, "get_db", side_effect=AssertionError("db")):
                status, headers, body = invoke("/api/metrics/buffalo_override_draft", _auth())
        self.assertEqual(status, 503)
        self.assertIn("unset", body)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertNotIn(TOKEN, body)

    def test_empty_env_is_503(self):
        with patch.dict(os.environ, {draft.TOKEN_ENV: "   "}), patch.object(
            draft, "get_db", side_effect=AssertionError("db")
        ):
            status, _, _ = invoke("/api/metrics/buffalo_override_draft", _auth("   "))
        self.assertEqual(status, 503)

    def test_writes_are_rejected(self):
        with patch.dict(os.environ, {draft.TOKEN_ENV: TOKEN}), patch.object(
            draft, "compute_sales", side_effect=AssertionError("sales")
        ):
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                status, headers, body = invoke("/api/metrics/buffalo_override_draft", _auth(), method)
                self.assertEqual(status, 405, method)
                self.assertIn("read only", body)
                self.assertEqual(headers.get("Cache-Control"), "no-store")


class ReportTests(unittest.TestCase):
    def setUp(self):
        draft._CACHE.clear()

    def test_rows_match_compute_sales_and_hide_pii(self):
        db = november_db()
        direct_ids = []

        def on_sale(*, contact_id, **_kwargs):
            direct_ids.append(contact_id)

        direct = sales.compute_sales(
            db,
            sales.SalesMetricContract(),
            year=2026,
            month=11,
            tz="America/New_York",
            start="2026-11-01",
            end="2026-11-30",
            pipeline="Buffalo",
            on_sale=on_sale,
        )
        with patch.dict(os.environ, {draft.TOKEN_ENV: TOKEN}), patch.object(
            draft, "get_db", return_value=db
        ), patch.object(draft, "database_url", return_value=""), patch.object(
            draft, "fetch_scope_documents", side_effect=AssertionError("goals")
        ):
            status, headers, raw = invoke(
                "/api/metrics/buffalo_override_draft?start=2026-11-01&end=2026-11-30",
                _auth(),
            )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "private, max-age=600")
        body = json.loads(raw)
        self.assertEqual(tuple(body.keys()), RESPONSE_KEYS)
        self.assertTrue(body["draft"])
        self.assertEqual(body["label"], "Draft — rules unconfirmed")
        self.assertEqual(len(body["rows"]), direct["result"])
        self.assertEqual([row["contactId"] for row in body["rows"]], direct_ids)
        self.assertEqual(body["officeSalesByMonth"], {"2026-11": direct["result"]})
        self.assertEqual(body["debug"]["opportunities_scanned"], direct["debug"]["opportunities_scanned"])
        self.assertEqual(body["debug"]["opportunities_scanned"], 8)
        self.assertEqual(direct["result"], 5)
        self.assertEqual(body["goals"], {"2026-11": {"target": None, "stored": False}})
        self.assertEqual(body["debug"]["goals_error"], "database_url_unset")
        self.assertIn(SOLD_FIELD, json.dumps(body["contract"]))
        self.assertIn(BUFFALO_SOLD, body["contract"]["included_stage_ids"])
        self.assertIn(BUFFALO_CANCELLED, body["contract"]["included_stage_ids"])
        by_id = {row["contactId"]: row for row in body["rows"]}
        self.assertEqual(tuple(by_id["c1"].keys()), ROW_KEYS)
        self.assertEqual(by_id["c1"]["oppId"], "o1")
        self.assertEqual(by_id["c1"]["stage"], "Sold")
        self.assertEqual(by_id["c1"]["soldDate"], "2026-11-02")
        self.assertEqual(by_id["c1"]["closer"], "Zach Maecker")
        self.assertEqual(by_id["c1"]["closerUserId"], "u-zach")
        self.assertEqual(by_id["c1"]["setterLastName"], "Hand")
        self.assertEqual(by_id["c1"]["channel"], "Doors")
        self.assertEqual(by_id["c1"]["systemSizeRaw"], 6.96)
        self.assertEqual(by_id["c1"]["watts"], 6960)
        self.assertIsNone(by_id["c1"]["sizeFlag"])
        self.assertEqual(by_id["c2"]["watts"], 8600)
        self.assertEqual(by_id["c2"]["setterLastName"], "Nguyen")
        self.assertEqual(by_id["c2"]["channel"], "3PL")
        self.assertEqual(by_id["c2"]["closer"], "Rueben Hand")
        self.assertEqual(by_id["c3"]["systemSizeRaw"], "10,440")
        self.assertEqual(by_id["c3"]["watts"], 10440)
        self.assertEqual(by_id["c3"]["channel"], "Self Gen")
        self.assertEqual(by_id["c3"]["closer"], "Brooke Simpson")
        self.assertEqual(by_id["c4"]["stage"], "Sale Cancelled")
        self.assertIsNone(by_id["c4"]["watts"])
        self.assertEqual(by_id["c4"]["sizeFlag"], "unit error")
        self.assertEqual(by_id["c4"]["channel"], "none")
        self.assertEqual(by_id["c4"]["closer"], "Mark Fino")
        self.assertEqual(by_id["c5"]["systemSizeRaw"], "")
        self.assertIsNone(by_id["c5"]["watts"])
        self.assertEqual(by_id["c5"]["sizeFlag"], "missing")
        self.assertNotIn("c7", by_id)
        self.assertNotIn("c8", by_id)
        self.assertNotIn("c9", by_id)
        for sentinel in (PII_NAME, PII_EMAIL, PII_PHONE, PII_ADDRESS):
            self.assertNotIn(sentinel, raw)
        found = set()
        _keys(body, found)
        self.assertTrue(found.isdisjoint(FORBIDDEN_KEYS))

    def test_one_sales_call_and_buffalo_goals_are_not_defaulted(self):
        calls = []
        fetches = []

        def fake_compute(_db, _contract, **kwargs):
            calls.append(kwargs)
            kwargs["on_sale"](
                opp={
                    "id": "o-nov",
                    "pipelineStageId": BUFFALO_SOLD,
                    "assignedTo": "u-zach",
                    "name": PII_NAME,
                    "email": PII_EMAIL,
                },
                contact={
                    "name": PII_NAME,
                    "email": PII_EMAIL,
                    "phone": PII_PHONE,
                    "address": PII_ADDRESS,
                    "system_size": 6.96,
                    "customFields": [
                        {"id": LEAD_FIELD, "value": "Doors"},
                        {"id": SETTER_FIELD, "value": "Hand"},
                    ],
                },
                contact_id="c-nov",
                sold_date="2026-11-12",
                salesperson="Zach Maecker",
            )
            kwargs["on_sale"](
                opp={
                    "id": "o-may",
                    "pipelineStageId": BUFFALO_CANCELLED,
                    "assignedTo": "u-brooke",
                },
                contact={"system_size": "", "name": PII_NAME, "email": PII_EMAIL, "phone": PII_PHONE},
                contact_id="c-may",
                sold_date="2026-05-02",
                salesperson="Brooke Simpson",
            )
            return {
                "result": 2,
                "contract": {
                    "base_collection": "ghl_opportunities_v2",
                    "sold_date_field": f"ghl_contacts_v2.customFields[{SOLD_FIELD}] (ISO)",
                    "included_stage_ids": [BUFFALO_SOLD, BUFFALO_CANCELLED],
                },
                "debug": {
                    "opportunities_scanned": 44,
                    "sample_rows": [{"lastName_contact": PII_NAME, "email": PII_EMAIL}],
                },
                "sample_rows": [{"email": PII_EMAIL, "address": PII_ADDRESS}],
            }

        def fake_fetch(url):
            fetches.append(url)
            return _buffalo_documents()

        with patch.dict(os.environ, {draft.TOKEN_ENV: TOKEN}), patch.object(
            draft, "get_db", return_value=object()
        ), patch.object(draft, "compute_sales", side_effect=fake_compute), patch.object(
            draft, "database_url", return_value="postgres://bloom-draft"
        ), patch.object(draft, "fetch_scope_documents", side_effect=fake_fetch):
            status, headers, raw = invoke(
                "/api/metrics/buffalo_override_draft?start=2026-04-01&end=2026-11-30&token=ignored",
                _auth(),
            )
            status_again, _, raw_again = invoke(
                "/api/metrics/buffalo_override_draft?start=2026-04-01&end=2026-11-30",
                _auth(),
            )
        self.assertEqual(status, 200)
        self.assertEqual(status_again, 200)
        self.assertEqual(raw_again, raw)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(fetches), 1)
        self.assertEqual(fetches[0], "postgres://bloom-draft")
        self.assertEqual(calls[0]["pipeline"], "Buffalo")
        self.assertEqual(calls[0]["start"], "2026-04-01")
        self.assertEqual(calls[0]["end"], "2026-11-30")
        self.assertEqual(calls[0]["tz"], "America/New_York")
        self.assertEqual(calls[0]["year"], 2026)
        self.assertEqual(calls[0]["month"], 4)
        self.assertNotIn("lead_source", calls[0])
        self.assertEqual(headers.get("Cache-Control"), "private, max-age=600")
        stored = draft._CACHE._store[draft.cache_key("2026-04-01", "2026-11-30")]
        self.assertEqual(stored[1], 600)
        body = json.loads(raw)
        self.assertEqual(tuple(body.keys()), RESPONSE_KEYS)
        self.assertEqual(len(body["rows"]), 2)
        self.assertEqual(tuple(body["rows"][0].keys()), ROW_KEYS)
        self.assertEqual(body["officeSalesByMonth"]["2026-05"], 1)
        self.assertEqual(body["officeSalesByMonth"]["2026-11"], 1)
        self.assertEqual(body["officeSalesByMonth"]["2026-04"], 0)
        self.assertEqual(set(body["goals"]), set(body["officeSalesByMonth"]))
        self.assertEqual(body["goals"]["2026-04"], {"target": None, "stored": False})
        self.assertEqual(body["goals"]["2026-10"], {"target": 37, "stored": True})
        self.assertEqual(body["goals"]["2026-11"], {"target": 21, "stored": True})
        self.assertNotEqual(body["goals"]["2026-04"]["target"], 7)
        self.assertEqual(body["debug"], {"opportunities_scanned": 44})
        for sentinel in (PII_NAME, PII_EMAIL, PII_PHONE, PII_ADDRESS):
            self.assertNotIn(sentinel, raw)
        found = set()
        _keys(body, found)
        self.assertTrue(found.isdisjoint(FORBIDDEN_KEYS))

    def test_defaults_and_rejects_an_early_start(self):
        calls = []

        def fake_compute(_db, _contract, **kwargs):
            calls.append(kwargs)
            return {
                "result": 0,
                "contract": {"included_stage_ids": []},
                "debug": {"opportunities_scanned": 1},
            }

        with patch.dict(os.environ, {draft.TOKEN_ENV: TOKEN}), patch.object(
            draft, "today_ymd", return_value="2026-12-03"
        ), patch.object(draft, "get_db", return_value=object()), patch.object(
            draft, "compute_sales", side_effect=fake_compute
        ), patch.object(draft, "database_url", return_value=""):
            status, _, raw = invoke("/api/metrics/buffalo_override_draft", _auth())
            early, _, early_body = invoke(
                "/api/metrics/buffalo_override_draft?start=2026-03-31&end=2026-04-30",
                _auth(),
            )
            backwards, _, _ = invoke(
                "/api/metrics/buffalo_override_draft?start=2026-05-02&end=2026-05-01",
                _auth(),
            )
            bogus, _, _ = invoke(
                "/api/metrics/buffalo_override_draft?start=2026-04-31&end=2026-05-01",
                _auth(),
            )
        self.assertEqual(status, 200)
        self.assertEqual(calls[0]["start"], "2026-04-01")
        self.assertEqual(calls[0]["end"], "2026-12-03")
        self.assertEqual(len(calls), 1)
        body = json.loads(raw)
        self.assertEqual(body["officeSalesByMonth"]["2026-04"], 0)
        self.assertEqual(body["officeSalesByMonth"]["2026-12"], 0)
        self.assertIsNone(body["goals"]["2026-12"]["target"])
        self.assertFalse(body["goals"]["2026-12"]["stored"])
        self.assertEqual(early, 400)
        self.assertIn("2026-04-01", early_body)
        self.assertEqual(backwards, 400)
        self.assertEqual(bogus, 400)

    def test_goal_read_failure_stays_null(self):
        def fake_compute(_db, _contract, **kwargs):
            return {"result": 0, "contract": {}, "debug": {"opportunities_scanned": 2}}

        with patch.dict(os.environ, {draft.TOKEN_ENV: TOKEN}), patch.object(
            draft, "get_db", return_value=object()
        ), patch.object(draft, "compute_sales", side_effect=fake_compute), patch.object(
            draft, "database_url", return_value="postgres://bloom-draft"
        ), patch.object(draft, "fetch_scope_documents", side_effect=RuntimeError("postgres://secret")):
            status, _, raw = invoke(
                "/api/metrics/buffalo_override_draft?start=2026-11-01&end=2026-11-30",
                _auth(),
            )
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["goals"]["2026-11"], {"target": None, "stored": False})
        self.assertEqual(body["debug"]["goals_error"], "RuntimeError")
        self.assertNotIn("postgres://secret", raw)

    def test_sales_failure_does_not_echo_the_exception(self):
        with patch.dict(os.environ, {draft.TOKEN_ENV: TOKEN}), patch.object(
            draft, "get_db", return_value=object()
        ), patch.object(
            draft, "compute_sales", side_effect=RuntimeError(PII_EMAIL)
        ):
            status, headers, raw = invoke(
                "/api/metrics/buffalo_override_draft?start=2026-11-01&end=2026-11-30",
                _auth(),
            )
        self.assertEqual(status, 500)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertNotIn(PII_EMAIL, raw)
        self.assertNotIn("rows", raw)


class WiringTests(unittest.TestCase):
    def test_source_does_not_extend_the_old_dashboard_or_stream_a_collection(self):
        src = (METRICS / "buffalo_override_draft.py").read_text(encoding="utf-8")
        self.assertNotIn("import buffalo_overrides", src)
        self.assertNotIn("from buffalo_overrides", src)
        self.assertNotIn(".stream()", src)
        self.assertNotIn("fetch_person_documents", src)
        self.assertNotIn(".set(", src)
        self.assertNotIn(".update(", src)
        self.assertNotIn(".delete(", src)
        self.assertEqual(src.count("compute_sales("), 1)
        self.assertIn('pipeline="Buffalo"', src)
        self.assertIn("on_sale", src)

    def test_route_follows_the_sales_cancellations_dispatch(self):
        vercel = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
        text = json.dumps(vercel)
        self.assertNotIn("buffalo_override_draft", text)
        self.assertNotIn("sales_cancellations", text)
        index = _load_index()
        route = index.dispatch_route("/api/metrics/buffalo_override_draft?start=2026-11-01&end=2026-11-30")
        self.assertEqual(route, "metrics/buffalo_override_draft")
        found = index.dispatch_file(route)
        self.assertEqual(found, METRICS / "buffalo_override_draft.py")
        self.assertIsNotNone(index._handler_class(index._load_api_module(found)))


if __name__ == "__main__":
    unittest.main()
