# -*- coding: utf-8 -*-

"""Rejected section of the EmPower+ Portal. Synthetic rows only, no Firestore."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

API = Path(__file__).resolve().parents[1] / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))

from metrics.nyhep_hidden_steps import carry_hidden_steps
from metrics.nyhep_rejected import (
    build_rejected_view,
    load_registry,
    rejection_kind,
    save_registry,
    update_registry,
)


def row(eid, step="Workscope Submission", status="Open", **extra):
    base = {"id": eid, "customer": f"Customer {eid}", "city": "Buffalo", "status": status, "step": step, "stepStatus": "New"}
    base.update(extra)
    return base


class FakeDoc:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def get(self):
        data = self.store.get(self.key)
        return type("Snap", (), {"exists": data is not None, "to_dict": lambda s: data})()

    def set(self, payload):
        self.store[self.key] = payload


class FakeDb:
    def __init__(self):
        self.store = {}

    def collection(self, name):
        db = self
        return type("C", (), {"document": lambda s, doc_id: FakeDoc(db.store, (name, doc_id))})()


class KindTests(unittest.TestCase):
    def test_status_words(self):
        for status in ("Cancelled", "Canceled", "Rejected", "Declined", "Denied", "Withdrawn", "Ineligible"):
            self.assertEqual(rejection_kind(row("1", status=status)), "status", status)

    def test_open_and_closed_are_not_rejected(self):
        self.assertEqual(rejection_kind(row("1")), "")
        self.assertEqual(rejection_kind(row("1", status="Closed")), "")

    def test_step_outcome_words(self):
        self.assertEqual(rejection_kind(row("1", stepStatus="Rejected")), "step")
        self.assertEqual(rejection_kind(row("1", step="Income Review", stepStatus="Not Income Qualified")), "step")
        self.assertEqual(rejection_kind(row("1", stepStatus="Ineligible")), "step")


class RegistryTests(unittest.TestCase):
    def replay(self, checks):
        rows, registry = [], {}
        label = ""
        for snapshot, export in checks:
            rows, _carried = carry_hidden_steps(rows, export, previous_snapshot=label)
            registry = update_registry(registry, rows, snapshot)
            label = snapshot
        return rows, registry

    def test_cancelled_row_is_listed_and_kept_after_it_leaves_the_export(self):
        _rows, registry = self.replay(
            [
                ("2026-11-17_pm", [row("A", "Enrollment Acceptance", "Cancelled"), row("B")]),
                ("2026-12-02_pm", [row("B")]),
                ("2026-12-03_pm", [row("B")]),
            ]
        )
        entry = registry["A"]
        self.assertTrue(entry["active"])
        self.assertEqual(entry["kind"], "status")
        self.assertEqual(entry["lastStep"], "Enrollment Acceptance")
        self.assertEqual(entry["firstDetected"], "2026-11-17_pm")
        self.assertTrue(entry["offExport"])
        self.assertNotIn("B", registry)

    def test_open_row_that_vanishes_is_listed_as_dropped_with_last_seen_and_step(self):
        _rows, registry = self.replay(
            [("2026-12-01_pm", [row("A"), row("B")]), ("2026-12-02_pm", [row("B")])]
        )
        entry = registry["A"]
        self.assertEqual(entry["kind"], "dropped")
        self.assertEqual(entry["lastSeen"], "2026-12-01_pm")
        self.assertEqual(entry["lastStep"], "Workscope Submission")
        self.assertIn("12/1/2026", entry["reason"])

    def test_dropped_row_keeps_its_first_last_seen_through_later_checks(self):
        _rows, registry = self.replay(
            [("2026-12-01_pm", [row("A"), row("B")]), ("2026-12-02_pm", [row("B")]), ("2026-12-03_pm", [row("B")])]
        )
        self.assertEqual(registry["A"]["lastSeen"], "2026-12-01_pm")
        self.assertEqual(registry["A"]["firstDetected"], "2026-12-02_pm")
        self.assertEqual(registry["A"]["lastStep"], "Workscope Submission")

    def test_closed_row_that_drops_off_is_not_rejected(self):
        _rows, registry = self.replay(
            [("2026-12-01_pm", [row("A", status="Closed"), row("B")]), ("2026-12-02_pm", [row("B")])]
        )
        self.assertNotIn("A", registry)

    def test_dropped_row_that_returns_leaves_the_active_list_but_stays_on_file(self):
        _rows, registry = self.replay(
            [
                ("2026-12-01_pm", [row("A"), row("B")]),
                ("2026-12-02_pm", [row("B")]),
                ("2026-12-09_pm", [row("A"), row("B")]),
            ]
        )
        self.assertFalse(registry["A"]["active"])
        self.assertEqual(registry["A"]["returnedAt"], "2026-12-09_pm")
        view = build_rejected_view({"snapshot": "2026-12-09_pm", "projects": [row("A"), row("B")]}, registry)
        self.assertEqual(view["rows"], [])

    def test_update_is_pure(self):
        original = {"A": {"id": "A", "active": True, "kind": "dropped"}}
        update_registry(original, [row("A")], "2026-12-09_pm")
        self.assertTrue(original["A"]["active"])

    def test_registry_round_trips_through_a_document(self):
        db = FakeDb()
        entries = update_registry({}, [row("A", status="Cancelled")], "2026-12-01_pm")
        save_registry(db, entries, "2026-12-01_pm", "2026-12-01T00:00:00Z")
        self.assertEqual(load_registry(db), entries)
        self.assertEqual(load_registry(FakeDb()), {})


class ViewTests(unittest.TestCase):
    def test_view_rows_dates_and_ghl_link(self):
        payload = {
            "snapshot": "2026-12-10_am",
            "projects": [
                row("A", "Enrollment Acceptance", "Cancelled"),
                row("B"),
                row("C", "Workscope Submission", hidden=True, lastSeenStep="Workscope Submission",
                    lastSeenSnapshot="2026-12-02_pm"),
            ],
        }
        events = [{"enrollment_id": "A", "enrollment_status": "Cancelled", "first_seen_at": "2026-11-17T16:09:00-07:00"}]
        links = {"A": {"status": "linked", "opp_id": "opp-A"}}
        opps = [
            {"id": "opp-A", "status": "lost", "pipelineStageId": "stage-1", "lastStatusChangeAt": "2026-12-03T10:00:00Z"},
            {"id": "opp-X", "status": "lost", "pipelineStageId": "stage-2", "name": "Walk Away",
             "lastStatusChangeAt": "2026-12-03T10:00:00Z", "customFields": []},
            {"id": "opp-open", "status": "open", "pipelineStageId": "stage-2", "customFields": []},
        ]
        view = build_rejected_view(
            payload, {}, events, links, opps, location_id="LOC", stage_names={"stage-1": "Enrollment Acceptance", "stage-2": "Portal Creation Needed"}
        )
        by_id = {r["id"]: r for r in view["rows"]}
        self.assertEqual(view["count"], 3)
        self.assertEqual(view["counts"], {"status": 1, "step": 0, "dropped": 1, "ghl_lost": 1})
        a = by_id["A"]
        self.assertEqual(a["date"], "11/17/2026")
        self.assertEqual(a["dateLabel"], "First seen")
        self.assertEqual(a["ghlStatus"], "Lost")
        self.assertEqual(a["ghlUrl"], "https://app.gohighlevel.com/v2/location/LOC/opportunities/list/opp-A?tab=OpportunityDetails")
        c = by_id["C"]
        self.assertEqual((c["kind"], c["date"], c["step"]), ("dropped", "12/2/2026", "Workscope Submission"))
        self.assertEqual(c["ghlUrl"], "")
        gl = by_id["—"]
        self.assertEqual((gl["kind"], gl["customer"], gl["step"]), ("ghl_lost", "Walk Away", "Portal Creation Needed"))
        self.assertNotIn("B", by_id)

    def test_view_with_no_data_is_empty(self):
        view = build_rejected_view(None)
        self.assertEqual((view["rows"], view["count"]), ([], 0))

    def test_view_never_carries_contact_keys(self):
        payload = {"snapshot": "2026-12-10_am", "projects": [row("A", status="Cancelled", phone="x", email="y", address="z")]}
        text = str(build_rejected_view(payload)["rows"]).lower()
        for word in ("phone", "email", "address"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
