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


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _W:
    def __init__(self):
        self.buf = BytesIO()

    def write(self, data):
        self.buf.write(data)


def call(module, url, auth=None):
    inst = module.handler.__new__(module.handler)
    inst.path = url
    inst.wfile = _W()
    inst.headers = {"Authorization": auth} if auth else {}
    codes = []
    inst.send_response = lambda code: codes.append(code)
    inst.send_header = lambda *a: None
    inst.end_headers = lambda: None
    inst.do_GET()
    return codes[0], json.loads(inst.wfile.buf.getvalue().decode("utf-8"))


class RollupCronTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.route = load("hs_test_rollup_route", API / "web_funnel_rollup.py")

    def test_requires_cron_secret(self):
        with patch.dict(os.environ, {"CRON_SECRET": "s3cret"}):
            with patch.object(self.route.metric, "rollup_day") as rd:
                code, body = call(self.route, "/api/web_funnel_rollup")
                self.assertEqual(code, 401)
                code, body = call(self.route, "/api/web_funnel_rollup", "Bearer wrong")
                self.assertEqual(code, 401)
                rd.assert_not_called()
                rd.return_value = {"wrote": True}
                with patch.object(self.route.metric, "get_db", return_value=object()):
                    code, body = call(self.route, "/api/web_funnel_rollup?date=2026-12-01", "Bearer s3cret")
                self.assertEqual(code, 200)
                rd.assert_called_once()
                self.assertEqual(rd.call_args.args[1], "2026-12-01")

    def test_fails_closed_without_secret(self):
        with patch.dict(os.environ, {"CRON_SECRET": ""}):
            code, _ = call(self.route, "/api/web_funnel_rollup", "Bearer ")
            self.assertEqual(code, 401)


class _Doc:
    def __init__(self, db, coll, doc_id):
        self.db, self.coll, self.doc_id = db, coll, doc_id

    def set(self, data, merge=False):
        self.db.writes.append((self.coll, self.doc_id, data, merge))


class _Col:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def document(self, doc_id):
        return _Doc(self.db, self.name, doc_id)


class _Db:
    def __init__(self):
        self.writes = []

    def collection(self, name):
        return _Col(self, name)


class RollupGa4FailureTests(unittest.TestCase):
    def test_ga4_failure_writes_nothing(self):
        route = load("hs_test_rollup_route2", API / "web_funnel_rollup.py")
        metric = route.metric
        db = _Db()
        with patch.object(metric, "fetch_ga4_event_counts", return_value={"ga4": "not_configured", "error": "ga4_run_report_failed: x"}):
            out = metric.rollup_day(db, "2026-12-01")
        self.assertFalse(out["wrote"])
        self.assertEqual(out["skipped"], "ga4_not_ok")
        self.assertEqual(db.writes, [])

    def test_ga4_ok_writes_day(self):
        route = load("hs_test_rollup_route3", API / "web_funnel_rollup.py")
        metric = route.metric
        db = _Db()
        with patch.object(metric, "fetch_ga4_event_counts", return_value={"ga4": "ok", "sessions": 5, "starts": 1}):
            out = metric.rollup_day(db, "2026-12-01")
        self.assertTrue(out["wrote"])
        self.assertEqual([(w[0], w[1]) for w in db.writes], [("web_funnel_daily_v1", "2026-12-01")])


if __name__ == "__main__":
    unittest.main()
