# -*- coding: utf-8 -*-

"""Hidden NYHEP steps: a row that drops off the export moves to the next guide step."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

API = Path(__file__).resolve().parents[1] / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))

from metrics.empower_ids import GHL_STAGE_ID_BY_NAME, NYHEP_STAGE_TARGET
from metrics.nyhep_hidden_steps import NYHEP_NEXT_STEP, carry_hidden_steps, fold_hidden_steps


def row(eid, step, status="Open", **extra):
    base = {"id": eid, "status": status, "step": step, "stepStatus": "New", "onTodo": True, "due": "12/5/2026"}
    base.update(extra)
    return base


LIVE = {
    "Portal Creation Needed", "Contractor Assignment", "Enrollment Acceptance", "Workscope Submission",
    "Workscope Review", "Provisional Approval", "Final Project Submission", "Final Project Review",
    "Final Technical Review", "Funding Allocations", "Payment",
}


class HiddenStepTests(unittest.TestCase):
    def test_every_hidden_step_maps_to_a_live_ghl_stage(self):
        for step, nxt in NYHEP_NEXT_STEP.items():
            self.assertIn(nxt, NYHEP_STAGE_TARGET, f"{step} -> {nxt}")
            self.assertIn(NYHEP_STAGE_TARGET[nxt], LIVE)
            self.assertIn(NYHEP_STAGE_TARGET[nxt], GHL_STAGE_ID_BY_NAME)

    def test_dropped_open_row_moves_to_next_guide_step(self):
        rows, carried = carry_hidden_steps(
            [row("A", "Workscope Submission"), row("B", "Install Started"), row("C", "Final Project Review")],
            [row("A", "Workscope Submission")],
            previous_snapshot="2026-12-01_pm",
        )
        self.assertEqual([r["id"] for r in rows], ["A", "B", "C"])
        b, c = carried
        self.assertEqual(b["step"], "Installation Review")
        self.assertEqual(NYHEP_STAGE_TARGET[b["step"]], "Final Project Review")
        self.assertEqual(c["step"], "Funding Allocations")
        for r in carried:
            self.assertTrue(r["hidden"])
            self.assertFalse(r["onTodo"])
            self.assertEqual(r["stepStatus"], "")
            self.assertEqual(r["due"], "")
            self.assertEqual(r["lastSeenSnapshot"], "2026-12-01_pm")
        self.assertEqual(b["lastSeenStep"], "Install Started")
        self.assertNotIn("hidden", rows[0])

    def test_many_drops_at_once_all_move(self):
        previous = [row(str(i), "Workscope Submission") for i in range(10)]
        _rows, carried = carry_hidden_steps(previous, [], previous_snapshot="s1")
        self.assertEqual(len(carried), 10)
        self.assertTrue(all(r["step"] == "Workscope Review" for r in carried))

    def test_cancelled_stays_cancelled_at_its_step(self):
        _rows, carried = carry_hidden_steps([row("X", "Enrollment Acceptance", "Cancelled")], [], previous_snapshot="s1")
        self.assertEqual(carried[0]["step"], "Enrollment Acceptance")
        self.assertEqual(carried[0]["status"], "Cancelled")
        self.assertTrue(carried[0]["hidden"])

    def test_carried_row_does_not_advance_twice(self):
        rows = fold_hidden_steps([
            {"snapshot": "s1", "projects": [row("A", "Workscope Submission")]},
            {"snapshot": "s2", "projects": []},
            {"snapshot": "s3", "projects": []},
            {"snapshot": "s4", "projects": []},
        ])[0]
        self.assertEqual(rows[0]["step"], "Workscope Review")
        self.assertEqual(rows[0]["lastSeenSnapshot"], "s1")

    def test_returning_row_uses_its_returned_step(self):
        rows, carried = fold_hidden_steps([
            {"snapshot": "s1", "projects": [row("A", "Workscope Submission")]},
            {"snapshot": "s2", "projects": []},
            {"snapshot": "s3", "projects": [row("A", "Workscope Submission", stepStatus="Rejected")]},
        ])
        self.assertEqual(carried, [])
        self.assertEqual(rows[0]["step"], "Workscope Submission")
        self.assertNotIn("hidden", rows[0])

    def test_step_with_no_documented_next_keeps_step_and_flags_it(self):
        _rows, carried = carry_hidden_steps([row("R", "Assessment Submission", "Closed")], [], previous_snapshot="s1")
        self.assertEqual(carried[0]["step"], "Assessment Submission")
        self.assertTrue(carried[0]["hiddenNextUnknown"])


if __name__ == "__main__":
    unittest.main()
