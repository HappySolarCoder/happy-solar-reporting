# -*- coding: utf-8 -*-

"""Not Solar / Used NYSERDA is a Raydar conversation, the same as Not Interested (BLD-21)."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
METRICS = API / "metrics"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))
RAYDAR_PATH = METRICS / "raydar_doors_knocked.py"
WHEN = datetime(2026, 7, 16, 19, 10, tzinfo=timezone.utc)


def _load(name: str, path: Path):
    if "google.cloud" not in sys.modules:
        cloud = types.ModuleType("google.cloud")
        cloud.firestore = MagicMock()
        google_mod = sys.modules.get("google") or types.ModuleType("google")
        google_mod.cloud = cloud
        oauth2 = types.ModuleType("google.oauth2")
        oauth2.service_account = MagicMock()
        sys.modules["google"] = google_mod
        sys.modules["google.cloud"] = cloud
        sys.modules["google.cloud.firestore"] = cloud.firestore
        sys.modules["google.oauth2"] = oauth2
        sys.modules["google.oauth2.service_account"] = oauth2.service_account
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Snap:
    def __init__(self, doc_id: str, data: dict):
        self.id = doc_id
        self._data = data

    def to_dict(self):
        return dict(self._data)


class _Col:
    def __init__(self, docs: list[_Snap]):
        self.docs = docs

    def where(self, *args, **_kwargs):
        return self

    def order_by(self, *args, **_kwargs):
        return self

    def limit(self, count: int):
        return _Col(self.docs[:count])

    def stream(self):
        return iter(self.docs)


class _Db:
    def __init__(self, collections: dict[str, list[_Snap]]):
        self.collections = {name: _Col(docs) for name, docs in collections.items()}

    def collection(self, name: str):
        return self.collections.setdefault(name, _Col([]))


def _lead(lead_id: str, rep: str, dispo_id: str, label: str) -> _Snap:
    return _Snap(
        lead_id,
        {
            "dispositionedAt": WHEN,
            "dispositionId": dispo_id,
            "status": dispo_id,
            "claimedBy": rep,
            "dispositionHistory": [{"userId": rep, "disposition": label, "timestamp": WHEN}],
        },
    )


class RaydarConvoNameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(METRICS) not in sys.path:
            sys.path.insert(0, str(METRICS))
        cls.doors = _load("raydar_doors_knocked_convo_names", RAYDAR_PATH)

    def test_name_set_has_not_solar_variants_and_keeps_the_old_names(self):
        names = self.doors.CONVO_DISPOSITION_NAMES
        for name in ("not solar / used nyserda", "not solar/used nyserda", "not solar used nyserda"):
            self.assertIn(name, names)
        for name in (
            "appointment set", "call scheduling manager", "callback scheduled", "dq credit",
            "go back", "interested", "not interested", "renter", "sale!",
        ):
            self.assertIn(name, names)
        self.assertNotIn("not home", names)
        self.assertNotIn("shade dq", names)

    def test_payload_counts_not_solar_as_a_knock_and_a_convo_like_not_interested(self):
        dispositions = [
            _Snap("not-home", {"name": "Not Home", "countsAsDoorKnock": True}),
            _Snap("not-interested", {"name": "Not Interested", "countsAsDoorKnock": True}),
            _Snap("not-solar-used-nyserda", {"name": "Not Solar / Used NYSERDA", "countsAsDoorKnock": True}),
        ]
        leads = [
            _lead("ni", "bo", "not-interested", "Not Interested"),
            _lead("ns", "ada", "not-solar-used-nyserda", "Not Solar / Used NYSERDA"),
            _lead("nh", "cy", "not-home", "Not Home"),
        ]
        db = _Db(
            {
                "raydar_leads_v1": leads,
                "raydar_users_v1": [
                    _Snap("bo", {"name": "Bo Hill"}),
                    _Snap("ada", {"name": "Ada Cole"}),
                    _Snap("cy", {"name": "Cy Reed"}),
                ],
                "raydar_dispositions_v1": dispositions,
            }
        )
        payload = self.doors.build_payload(db, 2026, 7, start="2026-07-16", end="2026-07-16")
        self.assertEqual(payload["breakdowns"]["knocks_by_actor"], {"bo": 1, "ada": 1, "cy": 1})
        self.assertEqual(payload["breakdowns"]["convos_total"], 2)
        self.assertEqual(payload["breakdowns"]["convos_by_actor"], {"bo": 1, "ada": 1})

    def test_knock_count_module_is_untouched_by_this_change(self):
        import knock_count

        self.assertTrue(knock_count.is_counted_knock("not-solar-used-nyserda"))
        self.assertEqual(
            sorted(knock_count.EXCLUDED_KNOCK_KEYS),
            ["already-has-solar", "has-solar", "shade-dq"],
        )


if __name__ == "__main__":
    unittest.main()
