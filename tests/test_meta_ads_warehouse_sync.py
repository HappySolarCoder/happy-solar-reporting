# -*- coding: utf-8 -*-

"""Meta ads warehouse sync: doc ids, lead actions, partial-day refusal, read-only Graph."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import sys
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))

import meta_ads_warehouse_sync as sync  # noqa: E402

TOKEN = "EAAB-warehouse-token-do-not-leak"
ACCOUNT = sync.META_ACCOUNT_ID
PHOENIX = ZoneInfo("America/Phoenix")


class Resp:
    def __init__(self, payload: dict):
        self.payload = payload

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Ref:
    def __init__(self, path: str):
        self.path = path


class Col:
    def __init__(self, name: str):
        self.name = name

    def document(self, doc_id: str) -> Ref:
        return Ref(f"{self.name}/{doc_id}")


class Batch:
    def __init__(self, db: "DB"):
        self.db = db
        self.ops: list[tuple[str, dict]] = []

    def set(self, ref: Ref, doc: dict):
        self.ops.append((ref.path, doc))

    def commit(self):
        self.db.commits.append(list(self.ops))
        self.db.docs.update(dict(self.ops))
        self.ops = []


class DB:
    def __init__(self):
        self.commits: list[list[tuple[str, dict]]] = []
        self.docs: dict[str, dict] = {}

    def batch(self) -> Batch:
        return Batch(self)

    def collection(self, name: str) -> Col:
        return Col(name)


class ExplodingDB:
    def batch(self):
        raise AssertionError("dry run must not write")

    def collection(self, name: str):
        raise AssertionError(f"dry run must not touch {name}")


def insight_row(**overrides) -> dict:
    row = {
        "date_start": "2026-12-07",
        "campaign_id": "120252808250900744",
        "campaign_name": "Dec26",
        "adset_id": "set1",
        "adset_name": "Set",
        "ad_id": "120252808250900999",
        "ad_name": "Ad",
        "spend": "8.00",
        "impressions": "1000",
        "reach": "800",
        "clicks": "10",
        "inline_link_clicks": "4",
        "outbound_clicks": [
            {"action_type": "outbound_click", "value": "4"},
            {"action_type": "outbound_click", "value": "1"},
        ],
        "actions": [
            {"action_type": "lead", "value": "2"},
            {"action_type": "onsite_conversion.lead_grouped", "value": "2"},
            {"action_type": "offsite_conversion.fb_pixel_lead", "value": "1"},
            {"action_type": "landing_page_view", "value": "4"},
            {"action_type": "link_click", "value": "1"},
            {"action_type": "link_click", "value": "2"},
            {"action_type": "purchase", "value": "9"},
        ],
        "cost_per_action_type": [{"action_type": "lead", "value": "4"}],
    }
    row.update(overrides)
    return row


def invoke(path: str, headers: dict | None) -> tuple[int, dict]:
    captured: dict = {}

    class _W:
        def __init__(self):
            self.buf = io.BytesIO()

        def write(self, data):
            self.buf.write(data)

    inst = sync.handler.__new__(sync.handler)
    inst.path = path
    inst.headers = headers or {}
    inst.wfile = _W()
    inst.send_response = lambda code: captured.__setitem__("code", code)
    inst.send_header = lambda key, value: captured.setdefault("headers", {}).__setitem__(key, value)
    inst.end_headers = lambda: captured.__setitem__("ended", True)
    inst.do_GET()
    body = json.loads(inst.wfile.buf.getvalue().decode("utf-8"))
    return captured["code"], body


class DocShapeTests(unittest.TestCase):
    def test_doc_id_is_deterministic(self):
        doc = sync.build_insight_doc(
            insight_row(),
            account_id=ACCOUNT,
            api_version_value="v21.0",
            synced_at="STAMP",
        )
        self.assertIsNotNone(doc)
        assert doc is not None
        self.assertEqual(sync.insight_doc_id(doc["date"], doc["ad_id"]), "2026-12-07_120252808250900999")
        again = sync.build_insight_doc(
            insight_row(spend="9.00"),
            account_id=ACCOUNT,
            api_version_value="v21.0",
            synced_at="STAMP",
        )
        assert again is not None
        self.assertEqual(sync.insight_doc_id(again["date"], again["ad_id"]), "2026-12-07_120252808250900999")
        self.assertEqual(again["spend"], 9.0)

    def test_leads_parsing_and_allowlist(self):
        doc = sync.build_insight_doc(
            insight_row(),
            account_id=ACCOUNT,
            api_version_value="v21.0",
            synced_at="STAMP",
        )
        assert doc is not None
        self.assertEqual(doc["leads_quick_form"], 2)
        self.assertEqual(doc["leads_pixel"], 1)
        self.assertEqual(doc["leads_meta_total"], 2)
        self.assertEqual(doc["landing_page_views"], 4)
        self.assertEqual(doc["outbound_clicks"], 5)
        self.assertEqual(doc["actions"]["link_click"], 3)
        self.assertNotIn("purchase", doc["actions"])
        self.assertEqual(doc["source"], "meta_graph_insights")
        self.assertEqual(doc["account_timezone"], "America/Phoenix")
        self.assertEqual(doc["cpl_meta"], 4.0)
        self.assertEqual(doc["ctr"], 0.01)
        self.assertEqual(doc["cpm"], 8.0)
        self.assertEqual(doc["cpc_link"], 2.0)
        self.assertNotIn("cost_per_action_type", doc)

    def test_null_on_zero_denominators(self):
        doc = sync.build_insight_doc(
            insight_row(
                spend="4.00",
                impressions="0",
                clicks="3",
                inline_link_clicks="0",
                actions=[],
                outbound_clicks=[],
            ),
            account_id=ACCOUNT,
            api_version_value="v21.0",
            synced_at="STAMP",
        )
        assert doc is not None
        self.assertIsNone(doc["ctr"])
        self.assertIsNone(doc["cpm"])
        self.assertIsNone(doc["cpc_link"])
        self.assertIsNone(doc["cpl_meta"])
        self.assertEqual(doc["leads_meta_total"], 0)
        self.assertEqual(doc["outbound_clicks"], 0)

    def test_budgets_are_dollars_and_entity_id_is_level_plus_id(self):
        campaign = sync.build_entity_doc(
            "campaign",
            {
                "id": "120252808250900744",
                "name": "Dec26",
                "objective": "OUTCOME_LEADS",
                "effective_status": "ACTIVE",
                "daily_budget": "2500",
                "lifetime_budget": "10000",
                "start_time": "2026-12-01T00:00:00-0700",
                "created_time": "2026-11-01T00:00:00-0700",
                "updated_time": "2026-12-07T00:00:00-0700",
            },
            synced_at="STAMP",
        )
        assert campaign is not None
        self.assertEqual(sync.entity_doc_id("campaign", campaign["id"]), "campaign_120252808250900744")
        self.assertEqual(campaign["daily_budget"], 25.0)
        self.assertEqual(campaign["lifetime_budget"], 100.0)
        self.assertEqual(campaign["objective"], "OUTCOME_LEADS")
        self.assertIsNone(campaign["adset_id"])
        self.assertIsNone(campaign["optimization_goal"])
        ad = sync.build_entity_doc(
            "ad",
            {
                "id": "120252808250900999",
                "name": "Ad",
                "adset_id": "set1",
                "campaign_id": "120252808250900744",
                "effective_status": "PAUSED",
                "creative": {"id": "cr1", "object_type": "SHARE", "url_tags": "utm_id=120252808250900744"},
            },
            synced_at="STAMP",
        )
        assert ad is not None
        self.assertEqual(ad["creative_id"], "cr1")
        self.assertEqual(ad["creative_object_type"], "SHARE")
        self.assertEqual(ad["url_tags"], "utm_id=120252808250900744")
        self.assertIsNone(ad["objective"])
        self.assertIsNone(ad["daily_budget"])

    def test_entity_selection_is_active_plus_window_without_a_read(self):
        insights, skipped, error = sync.group_insight_docs(
            [insight_row(ad_id="111", adset_id="set1", campaign_id="camp", date_start="2026-12-01")],
            ["2026-12-01"],
            account_id=ACCOUNT,
            api_version_value="v21.0",
            synced_at="STAMP",
        )
        self.assertEqual(skipped, [])
        self.assertIsNone(error)
        chosen = sync.select_entity_docs(
            {
                "campaign": [
                    {"id": "camp", "name": "C", "effective_status": "PAUSED"},
                    {"id": "quiet", "name": "Q", "effective_status": "ACTIVE"},
                    {"id": "old", "name": "O", "effective_status": "PAUSED"},
                ],
                "adset": [
                    {"id": "set1", "name": "S", "campaign_id": "camp", "effective_status": "PAUSED"},
                    {"id": "set9", "name": "N", "campaign_id": "camp", "effective_status": "ARCHIVED"},
                ],
                "ad": [
                    {"id": "111", "name": "A", "adset_id": "set1", "campaign_id": "camp", "effective_status": "PAUSED"},
                    {"id": "333", "name": "B", "adset_id": "set9", "campaign_id": "camp", "effective_status": "PAUSED"},
                ],
            },
            insights,
            synced_at="STAMP",
            insights_complete=True,
        )
        self.assertEqual(
            set(chosen),
            {"campaign_camp", "campaign_quiet", "adset_set1", "ad_111"},
        )

    def test_api_version_is_the_inbound_cac_constant(self):
        text = (API / "metrics" / "inbound_cac.py").read_text(encoding="utf-8")
        match = re.search(r'^META_GRAPH_API_VERSION = "([^"]+)"', text, re.M)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(sync.api_version(), match.group(1))
        self.assertEqual(sync.graph_host(), "https://graph.facebook.com")

    def test_default_window_is_seven_complete_phoenix_days(self):
        before_midnight = datetime(2026, 12, 9, 6, 30, tzinfo=timezone.utc)
        self.assertEqual(sync.default_window(before_midnight), ("2026-12-01", "2026-12-07"))
        afternoon = datetime(2026, 12, 9, 12, 0, tzinfo=PHOENIX)
        self.assertEqual(sync.default_window(afternoon), ("2026-12-02", "2026-12-08"))

    def test_window_caps_at_120_days(self):
        self.assertIsNone(sync.validate_window("2026-01-01", "2026-04-30"))
        self.assertEqual(sync.validate_window("2026-01-01", "2026-05-01"), "window_exceeds_120_days")
        self.assertEqual(sync.validate_window("2026-12-02", "2026-12-01"), "until_before_since")
        self.assertEqual(sync.validate_window("12/01/2026", "2026-12-07"), "bad_date")
        since, until, error = sync.resolve_window("2026-12-01", "", now=datetime(2026, 12, 9, tzinfo=PHOENIX))
        self.assertEqual(error, "since_and_until_required")
        self.assertEqual(since, "")
        self.assertEqual(until, "")


class GraphReadOnlyTests(unittest.TestCase):
    def test_no_graph_write_verbs(self):
        src = (API / "meta_ads_warehouse_sync.py").read_text(encoding="utf-8")
        for needle in (
            'method="POST"',
            "method='POST'",
            "requests.post",
            "requests.delete",
            "requests.put",
            "requests.patch",
            ".stream(",
            ".delete(",
        ):
            self.assertNotIn(needle, src, needle)
        for line in src.splitlines():
            if "/adsets" in line and re.search(r"(?<!effective_)status=", line):
                self.fail(line)
        self.assertIn("batch.set(", src)
        self.assertNotIn("merge=True", src)

    def test_insights_and_entity_urls_are_gets_with_the_requested_fields(self):
        url = sync.insights_url(ACCOUNT, "TOKEN", "2026-12-01", "2026-12-07")
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "graph.facebook.com")
        self.assertTrue(parsed.path.endswith("/insights"))
        self.assertEqual(query["level"], ["ad"])
        self.assertEqual(query["time_increment"], ["1"])
        self.assertEqual(query["limit"], ["500"])
        self.assertEqual(query["use_account_attribution_setting"], ["true"])
        self.assertEqual(json.loads(query["time_range"][0]), {"since": "2026-12-01", "until": "2026-12-07"})
        fields = query["fields"][0]
        for name in (
            "date_start",
            "campaign_id",
            "ad_id",
            "spend",
            "inline_link_clicks",
            "outbound_clicks",
            "actions",
            "cost_per_action_type",
        ):
            self.assertIn(name, fields)
        adsets = sync.entity_url(ACCOUNT, "TOKEN", "adsets", sync.ADSET_FIELDS, sync.ADSET_STATUSES)
        adset_query = urllib.parse.parse_qs(urllib.parse.urlparse(adsets).query)
        statuses = json.loads(adset_query["effective_status"][0])
        self.assertIn("ACTIVE", statuses)
        self.assertIn("PAUSED", statuses)
        self.assertIn("ARCHIVED", statuses)
        for group in (sync.CAMPAIGN_STATUSES, sync.ADSET_STATUSES, sync.AD_STATUSES):
            self.assertNotIn("DELETED", group)
        self.assertNotIn("status=", adsets.replace("effective_status", ""))
        self.assertTrue(urllib.parse.urlparse(adsets).path.endswith("/adsets"))


class SyncBehaviorTests(unittest.TestCase):
    def _run(self, opener, **kwargs):
        buf = io.StringIO()
        params = {
            "since": "2026-12-01",
            "until": "2026-12-02",
            "token": TOKEN,
            "account_id": ACCOUNT,
            "opener": opener,
            "db": kwargs.pop("db", ExplodingDB()),
            "dry_run": kwargs.pop("dry_run", True),
            "with_checks": kwargs.pop("with_checks", False),
            "synced_at": kwargs.pop("synced_at", "STAMP"),
        }
        params.update(kwargs)
        with redirect_stdout(buf):
            result = sync.run_sync(**params)
        blob = json.dumps(result) + buf.getvalue()
        self.assertNotIn(TOKEN, blob)
        self.assertNotIn("access_token=", blob)
        return result

    def test_failed_page_writes_nothing_for_any_date_in_the_window(self):
        nxt = "https://graph.facebook.com/v21.0/act_1624979685613708/insights?after=page2"
        db = DB()

        def opener(req, timeout=None):
            url = req.full_url
            if "after=page2" in url:
                raise RuntimeError(f"page failed {TOKEN} access_token={TOKEN}")
            if "/insights" in url:
                return Resp(
                    {
                        "data": [insight_row(date_start="2026-12-01", ad_id="111", spend="1.25")],
                        "paging": {"next": nxt},
                    }
                )
            return Resp({"data": []})

        result = self._run(opener, db=db, dry_run=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["rows_written"], 0)
        self.assertEqual(result["dates_skipped"], ["2026-12-01", "2026-12-02"])
        self.assertEqual(result["error"], "graph_request_failed")
        self.assertEqual(result["sum_spend"], 0.0)
        written = list(db.docs)
        self.assertEqual(written, [f"{sync.STATUS_COLLECTION}/latest"])
        status = db.docs[written[0]]
        self.assertEqual(status["dates_skipped"], ["2026-12-01", "2026-12-02"])
        self.assertEqual(status["rows_written"], 0)
        self.assertEqual(status["error"], "graph_request_failed")
        self.assertNotIn(TOKEN, status["error"])

    def test_token_from_an_http_error_does_not_escape(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 400, f"bad {TOKEN}", hdrs=None, fp=None)

        result = self._run(opener)
        self.assertIn("graph_http_400", result["error"])
        self.assertNotIn(TOKEN, result["error"])

    def test_successful_pages_upsert_full_docs_and_skip_a_bad_date(self):
        db = DB()
        pages = {
            "insights": {
                "data": [
                    insight_row(date_start="2026-12-01", ad_id="111", adset_id="set1", campaign_id="camp", spend="1.50"),
                    insight_row(date_start="2026-12-02", ad_id="", spend="9.00"),
                ]
            }
        }

        def opener(req, timeout=None):
            url = req.full_url
            if "/insights" in url:
                return Resp(pages["insights"])
            if url.endswith("/campaigns") or "/campaigns?" in url:
                return Resp(
                    {
                        "data": [
                            {
                                "id": "camp",
                                "name": "C",
                                "effective_status": "PAUSED",
                                "daily_budget": "500",
                                "updated_time": "2026-12-02T00:00:00-0700",
                            },
                            {"id": "quiet", "name": "Q", "effective_status": "ACTIVE"},
                            {"id": "old", "name": "O", "effective_status": "PAUSED"},
                        ]
                    }
                )
            if "/adsets?" in url:
                return Resp(
                    {
                        "data": [
                            {
                                "id": "set1",
                                "name": "S",
                                "campaign_id": "camp",
                                "effective_status": "PAUSED",
                                "daily_budget": "100",
                            }
                        ]
                    }
                )
            if "/ads?" in url:
                return Resp(
                    {
                        "data": [
                            {
                                "id": "111",
                                "name": "A",
                                "adset_id": "set1",
                                "campaign_id": "camp",
                                "effective_status": "PAUSED",
                                "creative": {"id": "cr1", "object_type": "SHARE", "url_tags": "utm_id=camp"},
                            }
                        ]
                    }
                )
            raise AssertionError(url.split("access_token")[0])

        result = self._run(opener, db=db, dry_run=False, synced_at=None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["dates_skipped"], ["2026-12-02"])
        self.assertEqual(result["rows_written"], 1)
        self.assertEqual(result["sum_spend"], 1.5)
        self.assertEqual(result["error"], "malformed_insight_row")
        insight = db.docs["meta_ads_insights_daily_v1/2026-12-01_111"]
        self.assertEqual(insight["spend"], 1.5)
        self.assertEqual(insight["account_timezone"], "America/Phoenix")
        self.assertIs(insight["synced_at"], sync.firestore.SERVER_TIMESTAMP)
        self.assertNotIn("meta_ads_insights_daily_v1/2026-12-02_", " ".join(db.docs))
        self.assertIn("meta_ads_entities_v1/campaign_camp", db.docs)
        self.assertIn("meta_ads_entities_v1/campaign_quiet", db.docs)
        self.assertNotIn("meta_ads_entities_v1/campaign_old", db.docs)
        self.assertIn("meta_ads_entities_v1/adset_set1", db.docs)
        self.assertIn("meta_ads_entities_v1/ad_111", db.docs)
        self.assertEqual(db.docs["meta_ads_entities_v1/campaign_camp"]["daily_budget"], 5.0)
        status = db.docs["meta_ads_sync_v1/latest"]
        self.assertEqual(
            set(status),
            {
                "last_run_at",
                "window_since",
                "window_until",
                "rows_written",
                "entity_docs_written",
                "dates_skipped",
                "error",
                "api_version",
            },
        )
        self.assertLessEqual(max(len(commit) for commit in db.commits), sync.WRITE_BATCH_LIMIT)
        for commit in db.commits:
            for path, _doc in commit:
                self.assertNotIn(".stream", path)

    def test_overlong_window_does_not_fetch_or_write(self):
        def opener(req, timeout=None):
            raise AssertionError("fetched")

        result = self._run(
            opener,
            since="2026-01-01",
            until="2026-05-01",
            db=ExplodingDB(),
            dry_run=False,
        )
        self.assertEqual(result["error"], "window_exceeds_120_days")
        self.assertEqual(result["rows_written"], 0)
        self.assertEqual(result["dates_skipped"], [])

    def test_account_mismatch_does_not_fetch(self):
        def opener(req, timeout=None):
            raise AssertionError("fetched")

        result = self._run(opener, account_id="act_other")
        self.assertEqual(result["error"], "account_mismatch")
        self.assertEqual(result["rows_written"], 0)

    def test_batches_stop_at_500(self):
        db = DB()
        items = [
            (sync.INSIGHTS_COLLECTION, f"2026-01-01_{index}", {"spend": 1})
            for index in range(sync.WRITE_BATCH_LIMIT + 1)
        ]
        written = sync.write_upserts(db, items)
        self.assertEqual(written, 501)
        self.assertEqual(len(db.commits), 2)
        self.assertEqual(len(db.commits[0]), 500)
        self.assertEqual(len(db.commits[1]), 1)

    def test_incomplete_insights_do_not_select_paused_entities_from_partial_rows(self):
        chosen = sync.select_entity_docs(
            {
                "campaign": [{"id": "camp", "name": "C", "effective_status": "PAUSED"}],
                "adset": [],
                "ad": [{"id": "111", "name": "A", "effective_status": "ACTIVE"}],
            },
            {},
            synced_at="STAMP",
            insights_complete=False,
        )
        self.assertEqual(set(chosen), {"ad_111"})


class HandlerTests(unittest.TestCase):
    def test_missing_or_wrong_bearer_is_401(self):
        with patch.dict(os.environ, {"CRON_SECRET": "cron-secret"}, clear=False):
            code, body = invoke("/api/meta_ads_warehouse_sync", {})
            self.assertEqual(code, 401)
            self.assertEqual(body, {"error": "unauthorized"})
            code, body = invoke(
                "/api/meta_ads_warehouse_sync",
                {"Authorization": "Bearer wrong"},
            )
            self.assertEqual(code, 401)
            self.assertNotIn("cron-secret", json.dumps(body))
        with patch.dict(os.environ, {"CRON_SECRET": ""}, clear=False):
            code, _body = invoke(
                "/api/meta_ads_warehouse_sync",
                {"Authorization": "Bearer cron-secret"},
            )
            self.assertEqual(code, 401)

    def test_dry_run_query_is_passed_through_and_failures_hide_the_token(self):
        seen = {}

        def fake(**kwargs):
            seen.update(kwargs)
            return {
                "ok": True,
                "dry_run": True,
                "error": "",
                "rows_written": 65,
                "entity_docs_written": 3,
                "dates_skipped": [],
                "sum_spend": 10.0,
                "window_since": kwargs["since"],
                "window_until": kwargs["until"],
            }

        headers = {"Authorization": "Bearer cron-secret"}
        with patch.dict(os.environ, {"CRON_SECRET": "cron-secret"}, clear=False):
            with patch.object(sync, "run_sync", side_effect=fake):
                code, body = invoke(
                    "/api/meta_ads_warehouse_sync?since=2026-12-01&until=2026-12-07&dry_run=1&prune=1",
                    headers,
                )
        self.assertEqual(code, 200)
        self.assertTrue(seen["dry_run"])
        self.assertEqual(seen["since"], "2026-12-01")
        self.assertEqual(seen["until"], "2026-12-07")
        self.assertNotIn("prune", seen)
        self.assertEqual(body["rows_written"], 65)

        def explode(**kwargs):
            raise RuntimeError(f"nope {TOKEN}")

        with patch.dict(os.environ, {"CRON_SECRET": "cron-secret"}, clear=False):
            with patch.object(sync, "run_sync", side_effect=explode):
                code, body = invoke("/api/meta_ads_warehouse_sync?dry_run=1", headers)
        self.assertEqual(code, 500)
        self.assertEqual(body, {"error": "sync_failed"})
        self.assertNotIn(TOKEN, json.dumps(body))

    def test_overlong_window_is_400_before_sync(self):
        def explode(**kwargs):
            raise AssertionError("synced")

        headers = {"Authorization": "Bearer cron-secret"}
        with patch.dict(os.environ, {"CRON_SECRET": "cron-secret"}, clear=False):
            with patch.object(sync, "run_sync", side_effect=explode):
                code, body = invoke(
                    "/api/meta_ads_warehouse_sync?since=2026-01-01&until=2026-05-01",
                    headers,
                )
        self.assertEqual(code, 400)
        self.assertEqual(body["error"], "window_exceeds_120_days")

    def test_vercel_cron_and_existing_rewrite(self):
        vercel = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
        cron = next(item for item in vercel["crons"] if item["path"] == "/api/meta_ads_warehouse_sync")
        self.assertEqual(cron["schedule"], "30 11 * * *")
        self.assertGreaterEqual(vercel["functions"]["api/meta_ads_warehouse_sync.py"]["maxDuration"], 90)
        rewrite = next(item for item in vercel["rewrites"] if item["source"] == "/api/:path*")
        self.assertEqual(rewrite["destination"], "/api?hs=:path*")
        spec = importlib.util.spec_from_file_location("hs_index_for_meta_sync", API / "index.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.dispatch_route("/api/meta_ads_warehouse_sync"), "meta_ads_warehouse_sync")
        routed = module.dispatch_file("meta_ads_warehouse_sync")
        self.assertEqual(routed, API / "meta_ads_warehouse_sync.py")
        loaded = module._load_api_module(routed)
        cls = module._handler_class(loaded)
        self.assertIsNotNone(cls)
        self.assertEqual(cls.__name__, "handler")
        self.assertTrue(hasattr(cls, "do_GET"))


if __name__ == "__main__":
    unittest.main()
