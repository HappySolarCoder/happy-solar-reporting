# -*- coding: utf-8 -*-

"""Steven Emerson is an auditor, not a closer row.

GHL user id y39YIlgRGCJFhZkBzF0h. Owner rollups drop that id, the full name
Steven Emerson, and a role-only auditor. Company result totals still count
his opportunities. Setter last name Emerson stays. A different person whose
role is auditor stays.
"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
METRICS = API / "metrics"
for path in (str(API), str(METRICS)):
    if path not in sys.path:
        sys.path.insert(0, path)


def _install_google_stubs() -> None:
    google = sys.modules.setdefault("google", MagicMock())
    cloud = sys.modules.setdefault("google.cloud", MagicMock())
    oauth2 = sys.modules.setdefault("google.oauth2", MagicMock())
    sys.modules.setdefault("google.cloud.firestore", MagicMock())
    sys.modules.setdefault("google.oauth2.service_account", MagicMock())
    google.cloud = cloud
    google.oauth2 = oauth2


_install_google_stubs()

import demo_rate  # noqa: E402
import opportunities_ran  # noqa: E402
import sales  # noqa: E402
import sales_cancellations  # noqa: E402
from closer_exclusions import EXCLUDED_CLOSERS, assigned_user_id, is_excluded_closer  # noqa: E402

STEVEN = "y39YIlgRGCJFhZkBzF0h"
JEFF = "b4SOGTyK8QCfQFJfsMtb"
JAMIE = "jamieColeUserId1"
SOLD_DATE = "P9oBjgbZjJdeE0OkBj9T"
LEAD = "hd5QqHEOVSsPom5bJ32P"
SETTER = "Eq4NLTSkJ56KTxbxypuE"
BUFFALO_SOLD = "7981f111-73f2-4593-9662-6b95d99bf51a"
BUFFALO_CANCELLED = "adf3106e-d371-47ff-ab9e-6f7f33ecf415"
WHEN = datetime(2020, 6, 15, 15, 0, tzinfo=timezone.utc)


class _Snap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return None if self._data is None else dict(self._data)


class _Ref:
    def __init__(self, store, doc_id):
        self._store, self.id = store, doc_id

    def get(self):
        return _Snap(self.id, self._store.get(self.id))


class _Query:
    def __init__(self, store, filters=()):
        self._store, self._filters = store, tuple(filters)

    def where(self, field, op, value):
        return _Query(self._store, self._filters + ((field, op, value),))

    def limit(self, _n):
        return self

    def stream(self):
        for doc_id, data in self._store.items():
            if all(_matches(data.get(field), op, value) for field, op, value in self._filters):
                yield _Snap(doc_id, data)


class _Collection(_Query):
    def document(self, doc_id):
        return _Ref(self._store, doc_id)


class FakeDb:
    def __init__(self, collections):
        self._c = collections

    def collection(self, name):
        return _Collection(self._c.setdefault(name, {}))

    def get_all(self, refs):
        return [ref.get() for ref in refs]


def _matches(have, op, value) -> bool:
    if op == "in":
        return have in value
    if op == "==":
        return have == value
    if op == ">=":
        return have is not None and have >= value
    if op == "<":
        return have is not None and have < value
    return False


def _contact(cid, *, setter, lead="Doors", sold="2020-06-15"):
    return {
        "id": cid,
        "customFields": [
            {"id": SOLD_DATE, "value": f"{sold}T00:00:00.000Z"},
            {"id": LEAD, "value": lead},
            {"id": SETTER, "value": setter},
        ],
    }


def _labels(rows, key="label"):
    return {row[key]: row for row in rows}


class CloserExclusionRuleTests(unittest.TestCase):
    def test_record_is_steven_emerson_the_auditor(self):
        self.assertEqual(len(EXCLUDED_CLOSERS), 1)
        record = EXCLUDED_CLOSERS[0]
        self.assertEqual(record["ghl_user_id"], STEVEN)
        self.assertEqual(record["name"], "Steven Emerson")
        self.assertEqual(record["role"], "auditor")

    def test_user_id_matches_even_when_the_display_name_is_unknown(self):
        self.assertTrue(is_excluded_closer(user_id=STEVEN))
        self.assertTrue(is_excluded_closer(user_id=f"  {STEVEN}  "))
        self.assertTrue(is_excluded_closer(user_id=STEVEN.casefold()))
        self.assertTrue(is_excluded_closer(user_id=STEVEN, name="Unknown User (kBzF0h)"))
        self.assertFalse(is_excluded_closer(user_id=JEFF, name="Unknown User (kBzF0h)"))
        self.assertFalse(is_excluded_closer(name="Unknown User (kBzF0h)"))

    def test_full_name_matches_with_collapsed_whitespace_and_case(self):
        self.assertTrue(is_excluded_closer(name="Steven Emerson"))
        self.assertTrue(is_excluded_closer(name="  steven   EMERSON  "))
        self.assertTrue(is_excluded_closer(name="Steven\tEmerson"))
        self.assertFalse(is_excluded_closer(name="Steven Emerson Jr"))
        self.assertFalse(is_excluded_closer(name="Emerson"))
        self.assertFalse(is_excluded_closer(name="Steve Emerson"))

    def test_role_auditor_matches_only_when_it_is_the_only_identity(self):
        self.assertTrue(is_excluded_closer(role="auditor"))
        self.assertTrue(is_excluded_closer(role="  Auditor "))
        self.assertFalse(is_excluded_closer(name="Jamie Cole", role="auditor"))
        self.assertFalse(is_excluded_closer(user_id=JAMIE, role="auditor"))
        self.assertFalse(is_excluded_closer(role="closer"))
        self.assertFalse(is_excluded_closer(role="rep"))
        self.assertFalse(is_excluded_closer(role="setter"))
        self.assertFalse(is_excluded_closer())

    def test_assigned_user_id_reads_a_string_or_a_user_dict(self):
        self.assertEqual(assigned_user_id(f"  {STEVEN}  "), STEVEN)
        self.assertEqual(assigned_user_id({"id": "abc", "userId": "def"}), "abc")
        self.assertEqual(assigned_user_id({"userId": "def"}), "def")
        self.assertEqual(assigned_user_id({"id": "", "userId": "def"}), "def")
        self.assertEqual(assigned_user_id({"id": None, "userId": STEVEN}), STEVEN)
        self.assertEqual(assigned_user_id({"name": "Steven Emerson"}), "")
        self.assertEqual(assigned_user_id(None), "")
        self.assertEqual(assigned_user_id(123), "")


class SalesOwnerRollupTests(unittest.TestCase):
    def _sales_db(self, *, roster_steven: bool):
        roster = {
            JEFF: {"ghl_user_id": JEFF, "display_name": "Jeff Salas"},
        }
        if roster_steven:
            roster[STEVEN] = {"ghl_user_id": STEVEN, "display_name": "Steven Emerson"}
        return FakeDb({
            "ghl_opportunities_v2": {
                "o-steven-1": {
                    "id": "o-steven-1",
                    "contactId": "c-steven-1",
                    "assignedTo": STEVEN,
                    "pipelineStageId": BUFFALO_SOLD,
                    "pipelineId": "p-buffalo",
                },
                "o-steven-2": {
                    "id": "o-steven-2",
                    "contactId": "c-steven-2",
                    "assignedTo": STEVEN,
                    "pipelineStageId": BUFFALO_SOLD,
                    "pipelineId": "p-buffalo",
                },
                "o-jeff": {
                    "id": "o-jeff",
                    "contactId": "c-jeff",
                    "assignedTo": JEFF,
                    "pipelineStageId": BUFFALO_SOLD,
                    "pipelineId": "p-buffalo",
                },
            },
            "ghl_contacts_v2": {
                "c-steven-1": _contact("c-steven-1", setter="Emerson"),
                "c-steven-2": _contact("c-steven-2", setter="Emerson"),
                "c-jeff": _contact("c-jeff", setter="Hill"),
            },
            "ghl_pipelines_v2": {"p-buffalo": {"id": "p-buffalo", "name": "Buffalo"}},
            "roster_people_v1": roster,
            "ghl_users_v2": {},
        })

    def _run_sales(self, db):
        seen = []

        def on_sale(*, salesperson, **_kwargs):
            seen.append(salesperson)

        out = sales.compute_sales(
            db,
            sales.SalesMetricContract(),
            year=2020,
            month=6,
            tz="America/New_York",
            on_sale=on_sale,
        )
        return out, seen

    def test_named_owner_drops_from_sales_by_owner_and_stays_in_result(self):
        out, seen = self._run_sales(self._sales_db(roster_steven=True))
        owners = out["breakdowns"]["sales_by_owner"]
        setters = out["breakdowns"]["sales_by_setter_last_name"]
        self.assertEqual(out["result"], 3)
        self.assertEqual(owners, {"Jeff Salas": 1})
        self.assertNotIn("Steven Emerson", owners)
        self.assertEqual(setters.get("Emerson"), 2)
        self.assertEqual(setters.get("Hill"), 1)
        self.assertEqual(out["breakdowns"]["sales_by_pipeline"].get("Buffalo"), 3)
        self.assertEqual(out["breakdowns"]["sales_by_lead_gen_source"].get("Doors"), 3)
        self.assertEqual(seen.count("Steven Emerson"), 2)
        self.assertEqual(seen.count("Jeff Salas"), 1)

    def test_unknown_user_label_still_drops_when_the_id_matches(self):
        out, seen = self._run_sales(self._sales_db(roster_steven=False))
        owners = out["breakdowns"]["sales_by_owner"]
        self.assertEqual(out["result"], 3)
        self.assertEqual(owners, {"Jeff Salas": 1})
        self.assertNotIn("Unknown User (kBzF0h)", owners)
        self.assertNotIn("Steven Emerson", owners)
        self.assertEqual(out["breakdowns"]["sales_by_setter_last_name"].get("Emerson"), 2)
        self.assertEqual(seen.count("Unknown User (kBzF0h)"), 2)


class RanOwnerRollupTests(unittest.TestCase):
    def test_ran_by_owner_drops_steven_and_keeps_the_sample_owner(self):
        db = FakeDb({
            "ghl_opportunities_v2": {
                "o-steven-sit": {
                    "id": "o-steven-sit",
                    "contactId": "c-steven-1",
                    "assignedTo": STEVEN,
                    "pipelineId": "p-buffalo",
                    "dispositionValue": "Sit",
                    "appointmentOccurredAt": WHEN,
                },
                "o-steven-nosit": {
                    "id": "o-steven-nosit",
                    "contactId": "c-steven-2",
                    "assignedTo": STEVEN,
                    "pipelineId": "p-buffalo",
                    "dispositionValue": "No Sit",
                    "appointmentOccurredAt": WHEN,
                },
                "o-jeff": {
                    "id": "o-jeff",
                    "contactId": "c-jeff",
                    "assignedTo": JEFF,
                    "pipelineId": "p-buffalo",
                    "dispositionValue": "No Sit",
                    "appointmentOccurredAt": WHEN,
                },
            },
            "ghl_contacts_v2": {
                "c-steven-1": _contact("c-steven-1", setter="Emerson"),
                "c-steven-2": _contact("c-steven-2", setter="Emerson"),
                "c-jeff": _contact("c-jeff", setter="Hill"),
            },
            "ghl_pipelines_v2": {"p-buffalo": {"id": "p-buffalo", "name": "Buffalo"}},
            "roster_people_v1": {
                STEVEN: {"ghl_user_id": STEVEN, "display_name": "Steven Emerson"},
                JEFF: {"ghl_user_id": JEFF, "display_name": "Jeff Salas"},
            },
            "ghl_users_v2": {},
        })
        out = opportunities_ran.compute(
            db,
            opportunities_ran.MetricContract(),
            year=2020,
            month=6,
        )
        owners = out["breakdowns"]["ran_by_owner"]
        setters = out["breakdowns"]["ran_by_setter_last_name"]
        samples = {row["opportunityId"]: row for row in out["sample_rows"]}
        self.assertEqual(out["result"], 3)
        self.assertEqual(owners, {"Jeff Salas": 1})
        self.assertNotIn("Steven Emerson", owners)
        self.assertEqual(setters.get("Emerson"), 2)
        self.assertEqual(setters.get("Hill"), 1)
        self.assertEqual(out["breakdowns"]["ran_by_pipeline"].get("Buffalo"), 3)
        self.assertEqual(out["breakdowns"]["ran_by_lead_gen_source"].get("Doors"), 3)
        self.assertEqual(samples["o-steven-sit"]["owner"], "Steven Emerson")
        self.assertEqual(samples["o-steven-nosit"]["owner"], "Steven Emerson")
        self.assertEqual(samples["o-jeff"]["owner"], "Jeff Salas")


class DemoOwnerRollupTests(unittest.TestCase):
    def test_sit_and_ran_totals_keep_steven_and_owner_rows_do_not(self):
        db = FakeDb({
            "ghl_opportunities_v2": {
                "o-steven-sit": {
                    "id": "o-steven-sit",
                    "contactId": "c-steven-1",
                    "assignedTo": STEVEN,
                    "pipelineId": "p-buffalo",
                    "dispositionValue": "Sit",
                    "appointmentOccurredAt": WHEN,
                    "dispositionDate": WHEN,
                },
                "o-steven-nosit": {
                    "id": "o-steven-nosit",
                    "contactId": "c-steven-2",
                    "assignedTo": STEVEN,
                    "pipelineId": "p-buffalo",
                    "dispositionValue": "No Sit",
                    "appointmentOccurredAt": WHEN,
                    "dispositionDate": WHEN,
                },
                "o-jeff": {
                    "id": "o-jeff",
                    "contactId": "c-jeff",
                    "assignedTo": JEFF,
                    "pipelineId": "p-buffalo",
                    "dispositionValue": "No Sit",
                    "appointmentOccurredAt": WHEN,
                    "dispositionDate": WHEN,
                },
            },
            "ghl_contacts_v2": {
                "c-steven-1": _contact("c-steven-1", setter="Emerson"),
                "c-steven-2": _contact("c-steven-2", setter="Emerson"),
                "c-jeff": _contact("c-jeff", setter="Hill"),
            },
            "ghl_pipelines_v2": {"p-buffalo": {"id": "p-buffalo", "name": "Buffalo"}},
            "roster_people_v1": {
                STEVEN: {"ghl_user_id": STEVEN, "display_name": "Steven Emerson", "email": "steven@happyslr.com"},
                JEFF: {"ghl_user_id": JEFF, "display_name": "Jeff Salas", "email": "jeff@happyslr.com"},
            },
            "ghl_users_v2": {},
        })
        demo_rate._closer_cache.clear()
        demo_rate._setter_cache.clear()
        filters = {"pipeline": None, "setter": None, "lead_source": None, "sweeper": None}
        out = demo_rate.build_payload(db, 2020, 6, filters, "2020-06-01", "2020-06-30")
        owners = out["breakdowns"]["ran_by_owner"]
        sits = out["breakdowns"]["sit_by_owner"]
        profiles = {row["name"] for row in out["owner_profiles"]}
        closers = {row["opportunityId"]: row["closer"] for row in out["rows"]}
        self.assertEqual(out["ran_count"], 3)
        self.assertEqual(out["sit_count"], 1)
        self.assertEqual(owners, {"Jeff Salas": 1})
        self.assertEqual(sits, {})
        self.assertNotIn("Steven Emerson", owners)
        self.assertEqual(out["breakdowns"]["ran_by_setter_last_name"].get("Emerson"), 2)
        self.assertEqual(out["breakdowns"]["sit_by_setter_last_name"].get("Emerson"), 1)
        self.assertEqual(out["breakdowns"]["ran_by_setter_last_name"].get("Hill"), 1)
        self.assertEqual(closers["o-steven-sit"], "Steven Emerson")
        self.assertEqual(closers["o-steven-nosit"], "Steven Emerson")
        self.assertEqual(closers["o-jeff"], "Jeff Salas")
        self.assertIn("Jeff Salas", profiles)
        self.assertNotIn("Steven Emerson", profiles)


class CancellationOwnerRollupTests(unittest.TestCase):
    def test_owner_table_drops_steven_and_headlines_keep_him(self):
        db = FakeDb({
            "ghl_opportunities_v2": {
                "o-steven-sold": {
                    "id": "o-steven-sold",
                    "contactId": "c-steven-1",
                    "assignedTo": STEVEN,
                    "pipelineStageId": BUFFALO_SOLD,
                    "pipelineId": "p-buffalo",
                },
                "o-steven-cancelled": {
                    "id": "o-steven-cancelled",
                    "contactId": "c-steven-2",
                    "assignedTo": STEVEN,
                    "pipelineStageId": BUFFALO_CANCELLED,
                    "pipelineId": "p-buffalo",
                },
                "o-jeff": {
                    "id": "o-jeff",
                    "contactId": "c-jeff",
                    "assignedTo": JEFF,
                    "pipelineStageId": BUFFALO_SOLD,
                    "pipelineId": "p-buffalo",
                },
            },
            "ghl_contacts_v2": {
                "c-steven-1": _contact("c-steven-1", setter="Emerson"),
                "c-steven-2": _contact("c-steven-2", setter="Emerson"),
                "c-jeff": _contact("c-jeff", setter="Hill"),
            },
            "ghl_pipelines_v2": {"p-buffalo": {"id": "p-buffalo", "name": "Buffalo"}},
            "ghl_users_v2": {
                STEVEN: {"id": STEVEN, "name": "Steven Emerson"},
                JEFF: {"id": JEFF, "name": "Jeff Salas"},
            },
        })
        out = sales_cancellations.compute(
            db,
            sales_cancellations.MetricContract(),
            year=2020,
            month=6,
        )
        owners = _labels(out["tables"]["by_owner"])
        setters = _labels(out["tables"]["by_setter"])
        pipelines = _labels(out["tables"]["by_pipeline"])
        self.assertEqual(out["kpis"]["sold_date_total"], 3)
        self.assertEqual(out["kpis"]["cancelled_sales"], 1)
        self.assertEqual(set(owners), {"Jeff Salas"})
        self.assertEqual(owners["Jeff Salas"]["sold_date_total"], 1)
        self.assertEqual(owners["Jeff Salas"]["cancelled"], 0)
        self.assertEqual(setters["Emerson"]["sold_date_total"], 2)
        self.assertEqual(setters["Hill"]["sold_date_total"], 1)
        self.assertEqual(pipelines["Buffalo"]["sold_date_total"], 3)
        self.assertEqual(pipelines["Buffalo"]["cancelled"], 1)
        self.assertEqual(len(out["tables"]["cancelled_detail"]), 1)
        self.assertEqual(out["tables"]["cancelled_detail"][0]["owner"], "Steven Emerson")
        self.assertEqual(out["tables"]["cancelled_detail"][0]["setter"], "Emerson")


class ConsultantDirectoryTests(unittest.TestCase):
    def test_owner_directory_omits_steven_from_roster_and_assigned_to(self):
        import sc_overview

        roster = [
            sc_overview.RepRosterEntry(STEVEN, "Steven Emerson", "virtual", "steven"),
            sc_overview.RepRosterEntry(JEFF, "Jeff Salas", "buffalo", "jeff"),
            sc_overview.RepRosterEntry(JAMIE, "Jamie Cole", "rochester", "jamie"),
        ]
        db = FakeDb({
            "ghl_opportunities_v2": {
                "o1": {"assignedTo": STEVEN, "pipelineId": "p-buffalo"},
                "o2": {"assignedTo": STEVEN, "pipelineId": "p-buffalo", "assignedToName": "Steven Emerson"},
                "o3": {"assignedTo": JEFF, "pipelineId": "p-buffalo"},
                "o4": {"assignedTo": "offRosterCloser1", "pipelineId": "p-buffalo", "assignedToName": "Alex Kim"},
            }
        })
        owners = sc_overview.build_owner_directory(
            db,
            roster,
            {JEFF: "Jeff Salas", STEVEN: "Steven Emerson"},
        )
        self.assertNotIn(STEVEN, owners)
        self.assertNotIn("Steven Emerson", {row["label"] for row in owners.values()})
        self.assertEqual(owners[JEFF]["label"], "Jeff Salas")
        self.assertEqual(owners[JAMIE]["label"], "Jamie Cole")
        self.assertEqual(owners["offRosterCloser1"]["label"], "Alex Kim")

    def test_unknown_user_assigned_to_is_omitted_by_id(self):
        import sc_overview

        roster = [sc_overview.RepRosterEntry(JEFF, "Jeff Salas", "buffalo", "jeff")]
        db = FakeDb({
            "ghl_opportunities_v2": {
                "o1": {"assignedTo": STEVEN, "pipelineId": "p-buffalo"},
                "o2": {"assignedTo": STEVEN, "pipelineId": "p-buffalo"},
                "o3": {"assignedTo": JEFF, "pipelineId": "p-buffalo"},
            }
        })
        owners = sc_overview.build_owner_directory(db, roster, {JEFF: "Jeff Salas"})
        self.assertEqual(set(owners), {JEFF})
        self.assertEqual(owners[JEFF]["label"], "Jeff Salas")


class ExclusionCallSiteTests(unittest.TestCase):
    def test_each_owner_rollup_calls_the_shared_helper(self):
        expected = {
            METRICS / "sales.py": 1,
            METRICS / "opportunities_ran.py": 1,
            METRICS / "opportunities_created.py": 2,
            METRICS / "demo_rate.py": 1,
            METRICS / "sales_cancellations.py": 1,
            API / "sc_overview.py": 2,
            API / "rep_daily_recap.py": 3,
        }
        for path, count in expected.items():
            src = path.read_text(encoding="utf-8")
            self.assertGreaterEqual(src.count("is_excluded_closer"), count, path.name)

        sales_src = (METRICS / "sales.py").read_text(encoding="utf-8")
        ran_src = (METRICS / "opportunities_ran.py").read_text(encoding="utf-8")
        self.assertIn(
            'add_casefold_count(owner_counts, owner_labels, oname, empty="unassigned")',
            sales_src,
        )
        self.assertIn(
            'add_casefold_count(by_owner, owner_labels, oname, empty="unassigned")',
            ran_src,
        )
        self.assertLess(
            sales_src.index("is_excluded_closer"),
            sales_src.index('add_casefold_count(owner_counts, owner_labels, oname, empty="unassigned")'),
        )

        ran_owner = ran_src.split("for r in matching_rows.values():", 1)[1].split('r["owner"] = oname', 1)[0]
        self.assertIn("is_excluded_closer", ran_owner)
        self.assertIn('add_casefold_count(by_owner, owner_labels, oname, empty="unassigned")', ran_owner)

        created_src = (METRICS / "opportunities_created.py").read_text(encoding="utf-8")
        rebooks = created_src.split("for r in rows:", 1)[1].split('r.pop("ownerId", None)', 1)[0]
        self.assertIn('add_casefold_count(by_setter, setter_labels, r.get("setterLastName"), empty="none")', rebooks)
        self.assertLess(rebooks.index("is_excluded_closer"), rebooks.index('add_casefold_count(by_owner, owner_labels'))

        demo_src = (METRICS / "demo_rate.py").read_text(encoding="utf-8")
        closer_block = demo_src.split("closer, closer_id, closer_email = resolve_closer", 1)[1].split(
            "by_pipeline[pname]", 1
        )[0]
        self.assertLess(closer_block.index("is_excluded_closer"), closer_block.index("ran_by_owner"))
        self.assertIn("sit_by_owner", closer_block)
        setter_before = demo_src.split("closer, closer_id, closer_email = resolve_closer", 1)[0]
        self.assertIn("ran_by_setter", setter_before)

        cancel_src = (METRICS / "sales_cancellations.py").read_text(encoding="utf-8")
        owner_touch = cancel_src.split("touch(owner_store", 1)[0][-500:]
        self.assertIn("is_excluded_closer", owner_touch)
        self.assertIn("touch(pipeline_store, pipeline_name, is_cancelled)", cancel_src)
        self.assertIn("touch(setter_store, setter, is_cancelled)", cancel_src)

        recap_src = (API / "rep_daily_recap.py").read_text(encoding="utf-8")
        seed = recap_src.split("Full sales roster first", 1)[1].split("def remember_opportunity", 1)[0]
        self.assertIn("is_excluded_closer", seed)
        appended = recap_src.split("def append_appointment", 1)[1].split("ghl_query =", 1)[0]
        self.assertLess(appended.index("is_excluded_closer"), appended.index("ensure_owner_bucket"))
        self.assertIn("return", appended[appended.index("is_excluded_closer"):appended.index("ensure_owner_bucket")])
        rendered = recap_src.split("for bucket in owner_buckets.values():", 1)[1].split("owners.sort", 1)[0]
        self.assertLess(rendered.index("is_excluded_closer"), rendered.index("owners.append"))


if __name__ == "__main__":
    unittest.main()
