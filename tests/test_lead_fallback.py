import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


patch = load("t_fta_leads", ROOT / "api" / "metrics" / "funnel_test_address.py")
kpi = load("t_bot_kpi_leads", ROOT / "api" / "metrics" / "bot_kpi.py")
funnel = load("t_wf_leads", ROOT / "api" / "metrics" / "website_funnel.py")

TEST = {"name": "Test Test", "email": "adchday@gmail.com", "address": "313 E Stonebridge Dr"}


class Snap:
    def __init__(self, data):
        self._d = data

    def to_dict(self):
        return dict(self._d)


class Query:
    def __init__(self, rows, fail=False):
        self.rows, self.fail, self.bounds = rows, fail, []

    def where(self, *a, filter=None, **k):
        self.bounds.append(filter)
        return self

    def limit(self, n):
        return self

    def stream(self):
        if self.fail:
            raise RuntimeError("boom")
        return [Snap(r) for r in self.rows]


class Db:
    def __init__(self, rows, fail=False):
        self.q = Query(rows, fail)

    def collection(self, name):
        assert name == "web_funnel_named_fills_v1"
        return self.q


class LeadFallbackTests(unittest.TestCase):
    def test_range_counts_live_only_per_day(self):
        db = Db([
            {"date": "2026-12-07", "name": "Jane", "email": "jane@example.com"},
            {"date": "2026-12-07", **TEST},
            {"date": "2026-12-08", "name": "Sam", "email": "sam@example.com"},
            {"date": "2026-12-08", "name": "Ann", "email": "ann@example.com"},
        ])
        counts, ok = patch.live_named_fill_counts_by_day(db, "2026-12-07", "2026-12-08")
        self.assertTrue(ok)
        self.assertEqual(counts, {"2026-12-07": 1, "2026-12-08": 2})

    def test_failed_read_is_not_zero(self):
        counts, ok = patch.live_named_fill_counts_by_day(Db([], fail=True), "2026-12-07", "2026-12-08")
        self.assertFalse(ok)
        self.assertEqual(patch.leads_for_day({}, "2026-12-07", counts, ok), (None, "named_fills_unavailable"))

    def test_stored_field_wins_and_never_ga4(self):
        doc = {"completed_forms": 8, "estimate_submit": 8, "leads_named_fills": 2}
        self.assertEqual(patch.leads_for_day(doc, "2026-12-07", {}, True)[0], 2)
        old = {"completed_forms": 8, "estimate_submit": 8}
        self.assertEqual(patch.leads_for_day(old, "2026-12-07", {"2026-12-07": 2}, True), (2, "live_named_fills_fallback"))

    def test_bot_kpi_volume_uses_named_fill_leads(self):
        docs = [
            {"date": "2026-12-07", "completed_forms": 4, "sessions": 700, "ga4": "ok", "leads_named_fills": 2},
            {"date": "2026-12-08", "completed_forms": 6, "sessions": 600, "ga4": "ok"},
        ]
        lane = kpi.score_designer(docs, docs, week_dates=["2026-12-07", "2026-12-08"],
                                  lead_counts={"2026-12-08": 3}, lead_counts_ok=True, today="2026-12-09")
        row = next(r for r in lane["rows"] if r["name"] == "Lead volume (named fills)")
        self.assertEqual(row["value"], 5)
        sessions = next(r for r in lane["rows"] if r["name"] == "Sessions → completed form")
        self.assertAlmostEqual(sessions["value"], 10 / 1300)

    def test_month_payload_exposes_leads(self):
        docs = [{"date": "2026-12-07", "ga4": "ok", "sessions": 10, "completed_forms": 4}]
        from datetime import date
        out = funnel.aggregate_daily_docs(docs, year=2026, month=12, as_of=date(2026, 12, 9),
                                          leads_by_day={"2026-12-07": 2}, lead_sources={"2026-12-07": "live_named_fills_fallback"})
        self.assertEqual(out["totals"]["leads_named_fills"], 2)
        self.assertEqual(out["totals"]["completed_forms"], 4)
        self.assertEqual(out["kpis"]["leads_named_fills"]["value"], 2)


    def test_week_total_null_when_one_fallback_day_failed(self):
        docs = [
            {"date": "2026-12-07", "completed_forms": 4, "sessions": 700, "ga4": "ok", "leads_named_fills": 2},
            {"date": "2026-12-08", "completed_forms": 6, "sessions": 600, "ga4": "ok"},
        ]
        lane = kpi.score_designer(docs, docs, week_dates=["2026-12-07", "2026-12-08"],
                                  lead_counts={}, lead_counts_ok=False, today="2026-12-09")
        row = next(r for r in lane["rows"] if r["name"] == "Lead volume (named fills)")
        self.assertIsNone(row["value"])

    def test_month_total_null_when_one_day_unknown(self):
        from datetime import date
        docs = [{"date": "2026-12-07", "ga4": "ok", "sessions": 10, "completed_forms": 4}]
        out = funnel.aggregate_daily_docs(docs, year=2026, month=12, as_of=date(2026, 12, 9),
                                          leads_by_day={"2026-12-07": 2, "2026-12-08": None})
        self.assertIsNone(out["totals"]["leads_named_fills"])


if __name__ == "__main__":
    unittest.main()
