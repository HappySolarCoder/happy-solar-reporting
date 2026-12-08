# -*- coding: utf-8 -*-

"""Missing Dispositions drops an appointment once any of its opportunities is dispositioned."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))

from missing_disposition_rule import (
    appointment_is_missing,
    appointment_start_minute,
    is_new_appointment_stage,
    is_post_appointment_stage,
    opportunity_is_dispositioned,
)

MISSING_SRC = (API / "missing_dispos.py").read_text(encoding="utf-8")

# Warehouse lock — Ivan Garcia, appointment 2026-10-03 1:30 PM ET.
# Buffalo opp stayed in New Appointment. The same appointment event was
# dispositioned on the Rehash duplicate (No Sit, then Rehash Attempt 1).
IVAN_CONTACT_ID = "GHH65DvN7rSta9jvsSHV"
IVAN_BUFFALO_OPP_ID = "UaPqvpLqJmSvgolZiZ3C"
IVAN_REHASH_OPP_ID = "hiYh6ePg3gn2WDPfe3Rj"
IVAN_EVENT_ID = "JUFGqdYGBvhmfdcDiyTQ"
IVAN_START = datetime(2026, 10, 3, 17, 30, tzinfo=timezone.utc)


def _opp(**overrides):
    row = {
        "opportunity_id": "opp-new",
        "contact_id": "contact-1",
        "appointment_event_id": "event-1",
        "appointment_start": IVAN_START,
        "stage_name": "New Appointment",
        "pipeline_name": "Buffalo",
        "disposition_value": None,
    }
    row.update(overrides)
    return row


class StageAndOutcomeTests(unittest.TestCase):
    def test_new_appointment_is_not_a_post_appointment_stage(self):
        self.assertTrue(is_new_appointment_stage("New Appointment"))
        self.assertTrue(is_new_appointment_stage("New Appointment "))
        self.assertFalse(is_post_appointment_stage("New Appointment"))
        self.assertFalse(is_post_appointment_stage("new appointment"))
        self.assertFalse(opportunity_is_dispositioned("New Appointment", None))
        self.assertFalse(opportunity_is_dispositioned("New Appointment", ""))
        self.assertFalse(opportunity_is_dispositioned("New Appointment", "none"))

    def test_demo_negotiating_variants_are_post_appointment(self):
        for name in ("Demo-Negotiating", "Demo - Negotiating", "DEMO NEGOTIATING", "Negotiating"):
            self.assertTrue(is_post_appointment_stage(name), name)
            self.assertTrue(opportunity_is_dispositioned(name, None), name)

    def test_other_post_appointment_stages(self):
        for name in (
            "Sold",
            "Sale Cancelled",
            "Sale Canceled",
            "No Show/Pre-cancelled",
            "No Show/Pre-canceled",
            "No Show",
            "Rescheduled",
            "Reschedule Needed",
            "Needs Reschedule",
            "Re-set Appointment",
            "One Legger",
            "DQ'ed",
            "DQ'd",
            "Waiting on Rep Closing Notes",
            "Rehash Attempt 1",
            "Not Interested",
        ):
            self.assertTrue(is_post_appointment_stage(name), name)

    def test_lead_stages_are_not_appointment_dispositions(self):
        for name in ("Call 1", "Appointment Set", "Reconnect to Book", "New Lead", "Auto Text Sent"):
            self.assertFalse(is_post_appointment_stage(name), name)

    def test_appointment_outcome_dispositions_even_in_new_appointment(self):
        self.assertTrue(opportunity_is_dispositioned("New Appointment", "No Sit"))
        self.assertTrue(opportunity_is_dispositioned("New Appointment", "Sit"))


class DuplicateAppointmentTests(unittest.TestCase):
    def test_ivan_rehash_duplicate_drops_off_the_list(self):
        buffalo = _opp(
            opportunity_id=IVAN_BUFFALO_OPP_ID,
            contact_id=IVAN_CONTACT_ID,
            appointment_event_id=IVAN_EVENT_ID,
            appointment_start=IVAN_START,
            stage_name="New Appointment",
            pipeline_name="Buffalo",
            disposition_value=None,
        )
        rehash = _opp(
            opportunity_id=IVAN_REHASH_OPP_ID,
            contact_id=IVAN_CONTACT_ID,
            appointment_event_id=IVAN_EVENT_ID,
            appointment_start=appointment_start_minute("2026-10-03 17:30:00+00:00"),
            stage_name="Rehash Attempt 1",
            pipeline_name="Rehash",
            disposition_value="No Sit",
        )
        self.assertFalse(appointment_is_missing(buffalo, [buffalo, rehash]))

    def test_demo_negotiating_sibling_without_outcome_drops_off(self):
        current = _opp()
        moved = _opp(
            opportunity_id="opp-moved",
            stage_name="Demo - Negotiating",
            disposition_value=None,
        )
        self.assertFalse(appointment_is_missing(current, [moved]))

    def test_same_start_time_rehash_duplicate_without_shared_event_drops_off(self):
        current = _opp(appointment_event_id="event-buffalo")
        rehash = _opp(
            opportunity_id="opp-rehash",
            appointment_event_id="event-rehash",
            stage_name="No Show/Pre-cancelled",
            pipeline_name="Rehash",
            disposition_value=None,
        )
        self.assertFalse(appointment_is_missing(current, [rehash]))

    def test_undispositioned_appointment_stays(self):
        current = _opp(opportunity_id="rokemHGoOF7eTW1OhT1t", contact_id="philip")
        self.assertTrue(appointment_is_missing(current, [current]))

    def test_outcome_on_the_new_appointment_opp_drops_off(self):
        current = _opp(disposition_value="No Sit")
        self.assertFalse(appointment_is_missing(current, []))

    def test_another_appointment_for_the_same_contact_does_not_hide_this_one(self):
        current = _opp()
        other = _opp(
            opportunity_id="opp-other-day",
            appointment_event_id="event-other",
            appointment_start=datetime(2026, 9, 2, 15, 0, tzinfo=timezone.utc),
            stage_name="Demo-Negotiating",
            disposition_value="Sit",
        )
        self.assertTrue(appointment_is_missing(current, [other]))

    def test_lead_locker_opp_with_the_same_clock_time_does_not_hide(self):
        current = _opp(appointment_event_id="event-buffalo")
        locker = _opp(
            opportunity_id="opp-locker",
            appointment_event_id="event-locker",
            stage_name="Not Interested",
            pipeline_name="Inbound/Lead Locker",
            disposition_value=None,
        )
        self.assertTrue(appointment_is_missing(current, [locker]))

    def test_page_uses_the_rule_and_says_demo(self):
        self.assertIn("appointment_is_missing", MISSING_SRC)
        self.assertIn("demo negotiating", MISSING_SRC)
        self.assertNotIn("No Sit", MISSING_SRC)
        self.assertNotIn(">Sit<", MISSING_SRC)


# --- GHL deleted opportunities (CCOS-102) -------------------------------------

import io
import urllib.error

from missing_disposition_rule import drop_ghl_deleted_rows, ghl_opportunity_is_deleted


class _Resp:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _opener_returning(status):
    def opener(req, timeout=None):
        assert req.get_method() == "GET"
        if status == 404:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(b"{}"))
        return _Resp(status)
    return opener


class GhlDeletedCheckTests(unittest.TestCase):
    def test_404_means_deleted(self):
        self.assertTrue(ghl_opportunity_is_deleted("S951GU7qTSvqhFtOMjI1", "k", opener=_opener_returning(404)))

    def test_200_means_live(self):
        self.assertFalse(ghl_opportunity_is_deleted("P999ItkpxOpFwmS09TT6", "k", opener=_opener_returning(200)))

    def test_auth_and_server_errors_keep_row(self):
        for status in (401, 403, 429, 500, 503):
            self.assertFalse(ghl_opportunity_is_deleted("x", "k", opener=_opener_returning(status)), status)

    def test_network_error_keeps_row(self):
        def opener(req, timeout=None):
            raise urllib.error.URLError("timeout")
        self.assertFalse(ghl_opportunity_is_deleted("x", "k", opener=opener))

    def test_missing_key_skips_check(self):
        def opener(req, timeout=None):
            raise AssertionError("must not call GHL without a key")
        self.assertFalse(ghl_opportunity_is_deleted("x", "", opener=opener))

    def test_drop_deleted_rows_and_check_once_per_opp(self):
        calls = []

        def checker(oid):
            calls.append(oid)
            return oid == "S951GU7qTSvqhFtOMjI1"

        rows = [
            {"opportunity_id": "P999ItkpxOpFwmS09TT6"},
            {"opportunity_id": "S951GU7qTSvqhFtOMjI1"},
            {"opportunity_id": "S951GU7qTSvqhFtOMjI1"},
            {"opportunity_id": ""},
        ]
        kept, dropped = drop_ghl_deleted_rows(rows, checker=checker)
        self.assertEqual([r["opportunity_id"] for r in kept], ["P999ItkpxOpFwmS09TT6", ""])
        self.assertEqual(dropped, ["S951GU7qTSvqhFtOMjI1", "S951GU7qTSvqhFtOMjI1"])
        self.assertEqual(sorted(calls), ["P999ItkpxOpFwmS09TT6", "S951GU7qTSvqhFtOMjI1"])

    def test_report_applies_deleted_filter_before_render(self):
        self.assertIn("drop_ghl_deleted_rows", MISSING_SRC)
        self.assertLess(MISSING_SRC.index("rows, _deleted_in_ghl = drop_ghl_deleted_rows(rows)"),
                        MISSING_SRC.index("rows_count = 0"))
