import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


attr = load("t_marketing_attribution", ROOT / "api" / "metrics" / "marketing_attribution.py")
mirror = load("t_mirror_spec_attr", ROOT / "api" / "analyst_mirror_spec.py")
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def by_id(docs):
    return {d["contactId"]: d for d in docs}


class AttributionTests(unittest.TestCase):
    def test_dec3_website_leads_paid_meta_campaign(self):
        fills = [
            ("2026-12-03_a", {"date": "2026-12-03", "received_at": "2026-12-03T15:00:00Z", "ghlContactId": "tLM6weXhNCABTmZ54SWf",
                              "landingPage": "/estimate?utm_source=facebook&utm_medium=paid_social&utm_id=120252808250900744"}),
            ("2026-12-03_b", {"date": "2026-12-03", "received_at": "2026-12-03T18:00:00Z", "ghlContactId": "8Y6nOWkyUdrHnm1r1oSd",
                              "landingPage": "/estimate?fbclid=abc&utm_id=120252808250900744"}),
        ]
        docs, _ = attr.build_docs([], fills, {}, {}, NOW)
        got = by_id(docs)
        for cid in ("tLM6weXhNCABTmZ54SWf", "8Y6nOWkyUdrHnm1r1oSd"):
            self.assertEqual(got[cid]["channel"], "paid_meta")
            self.assertEqual(got[cid]["meta_campaign_id"], "120252808250900744")
            self.assertEqual(got[cid]["lead_kind"], "website_estimate")

    def test_dec4_paid_meta_and_organic_gbp(self):
        fills = [
            ("x", {"date": "2026-12-04", "received_at": "2026-12-04T15:00:00Z", "ghlContactId": "SOPSJtXX6GOysb37COXy",
                   "utmSource": "fb", "utmMedium": "paid_social"}),
            ("y", {"date": "2026-12-04", "received_at": "2026-12-04T16:00:00Z", "ghlContactId": "UuO6lYkwwhNU9EILJ5PP",
                   "utmSource": "wix_google_business_profile", "utmMedium": "organic"}),
        ]
        got = by_id(attr.build_docs([], fills, {}, {}, NOW)[0])
        self.assertEqual(got["SOPSJtXX6GOysb37COXy"]["channel"], "paid_meta")
        self.assertEqual(got["UuO6lYkwwhNU9EILJ5PP"]["channel"], "organic_utm")

    def test_quick_form_is_paid_meta_with_sheet_ids(self):
        qf = [("L1", {"status": "done", "outcome": "created", "contactId": "C1", "opportunityId": "O1",
                      "finishedAt": "2026-11-10T15:00:00.000Z", "createdTime": "2026-11-10T14:59:00+0000",
                      "campaignId": "c:120", "adsetId": "as:5", "adId": "ag:9"})]
        got = by_id(attr.build_docs(qf, [], {}, {}, NOW)[0])["C1"]
        self.assertEqual(got["channel"], "paid_meta")
        self.assertEqual(got["lead_kind"], "quick_form")
        self.assertEqual((got["meta_campaign_id"], got["meta_adset_id"], got["meta_ad_id"]), ("120", "5", "9"))
        self.assertEqual(got["opportunityId"], "O1")

    def test_google_paid_returning_and_direct(self):
        fills = [
            ("g", {"date": "2026-12-01", "received_at": "2026-12-01T15:00:00Z", "ghlContactId": "G", "landingPage": "/e?gclid=1"}),
            ("r", {"date": "2026-12-01", "received_at": "2026-12-01T15:00:00Z", "ghlContactId": "R"}),
            ("d", {"date": "2026-12-01", "received_at": "2026-12-01T15:00:00Z", "ghlContactId": "D", "landingPage": "/estimate"}),
        ]
        opps = {"R": [(datetime(2026, 10, 1, tzinfo=timezone.utc), "old")]}
        got = by_id(attr.build_docs([], fills, {}, opps, NOW)[0])
        self.assertEqual(got["G"]["channel"], "paid_google")
        self.assertEqual(got["R"]["channel"], "returning")
        self.assertEqual(got["D"]["channel"], "organic_direct")

    def test_paid_beats_returning(self):
        qf = [("L", {"status": "done", "contactId": "P", "finishedAt": "2026-11-10T15:00:00Z"})]
        opps = {"P": [(datetime(2026, 1, 1, tzinfo=timezone.utc), "old")]}
        got = by_id(attr.build_docs(qf, [], {}, opps, NOW)[0])["P"]
        self.assertEqual(got["channel"], "paid_meta")
        self.assertIn("returning_prior_opportunity", got["channel_reasons"])

    def test_fill_joined_by_email_in_process_only(self):
        fills = [("f", {"date": "2026-12-02", "received_at": "2026-12-02T15:00:00Z", "email": "jane@example.com",
                        "leadId": "lead-123", "utmSource": "google", "utmMedium": "organic"})]
        docs, stats = attr.build_docs([], fills, {"jane@example.com": "CJ"}, {}, NOW)
        self.assertEqual(docs[0]["contactId"], "CJ")
        self.assertEqual(docs[0]["source_refs"], ["web_funnel_named_fills_v1/leadId:lead-123"])
        self.assertNotIn("example", str(docs[0]))

    def test_doc_field_allowlist_no_pii(self):
        fills = [("2026-12-02_jane_example_com", {"date": "2026-12-02", "ghlContactId": "CJ", "name": "Jane",
                                                  "email": "jane@example.com", "phone": "5855550100", "address": "1 Main"})]
        docs, _ = attr.build_docs([], fills, {}, {}, NOW)
        self.assertEqual(set(docs[0]), set(attr.DOC_FIELDS))
        blob = str({k: v for k, v in docs[0].items()})
        for bad in ("Jane", "example.com", "5855550100", "Main"):
            self.assertNotIn(bad, blob)

    def test_analyst_mirror_closed_allowlist(self):
        entry = mirror.spec_for("marketing_lead_attribution_v1")
        self.assertEqual(entry["class"], mirror.CLASS_MIRROR)
        out = mirror.mirror_doc(entry, {"contactId": "C", "channel": "paid_meta", "email": "a@b.co", "name": "A", "landingPage": "/x?email=a@b.co"}, {})
        self.assertEqual(set(out), {"contactId", "channel"})
        sync = mirror.spec_for("marketing_attribution_sync_v1")
        self.assertEqual(set(mirror.mirror_doc(sync, {"docs_written": 1, "secret": "x"}, {})), {"docs_written"})


    def test_later_direct_fill_does_not_overwrite_earlier_quick_form(self):
        old = {"contactId": "C9", "lead_kind": "quick_form", "first_lead_at": datetime(2026, 12, 3, 15, tzinfo=timezone.utc),
               "lead_date_et": "2026-12-03", "channel": "paid_meta", "channel_reasons": ["fb_quick_form"],
               "meta_campaign_id": "120", "source_refs": ["fb_quick_form_processed_v1/L9"]}
        fills = [("f", {"date": "2026-12-07", "received_at": "2026-12-07T15:00:00Z", "ghlContactId": "C9", "landingPage": "/estimate"})]
        opps = {"C9": [(datetime(2026, 12, 3, 15, 1, tzinfo=timezone.utc), "o")]}
        docs, _ = attr.build_docs([], fills, {}, opps, NOW)
        merged = attr.merge_with_existing(docs, {"C9": old})[0]
        self.assertEqual(merged["channel"], "paid_meta")
        self.assertEqual(merged["lead_kind"], "quick_form")
        self.assertEqual(merged["lead_date_et"], "2026-12-03")
        self.assertEqual(merged["meta_campaign_id"], "120")

    def test_non_meta_paid_social_is_not_paid_meta_and_google_utm_id_not_meta_campaign(self):
        fills = [
            ("t", {"date": "2026-12-05", "received_at": "2026-12-05T15:00:00Z", "ghlContactId": "T",
                   "utmSource": "tiktok", "utmMedium": "paid_social"}),
            ("g", {"date": "2026-12-05", "received_at": "2026-12-05T15:00:00Z", "ghlContactId": "G2",
                   "landingPage": "/e?gclid=1&utm_id=999"}),
        ]
        got = by_id(attr.build_docs([], fills, {}, {}, NOW)[0])
        self.assertNotEqual(got["T"]["channel"], "paid_meta")
        self.assertEqual(got["G2"]["channel"], "paid_google")
        self.assertIsNone(got["G2"]["meta_campaign_id"])


    def test_repeat_submission_after_window_keeps_stored_organic_channel(self):
        old = {"contactId": "C7", "lead_kind": "website_estimate", "first_lead_at": datetime(2026, 12, 1, 15, tzinfo=timezone.utc),
               "lead_date_et": "2026-12-01", "channel": "organic_utm", "channel_reasons": ["utm google/organic"]}
        fills = [("f", {"date": "2026-12-06", "received_at": "2026-12-06T15:00:00Z", "ghlContactId": "C7", "landingPage": "/estimate"})]
        opps = {"C7": [(datetime(2026, 12, 1, 15, 1, tzinfo=timezone.utc), "o1")]}
        docs, _ = attr.build_docs([], fills, {}, opps, NOW)
        self.assertEqual(docs[0]["channel"], "returning")
        merged = attr.merge_with_existing(docs, {"C7": old})[0]
        self.assertEqual(merged["channel"], "organic_utm")
        self.assertEqual(merged["lead_date_et"], "2026-12-01")


    def test_later_google_repeat_does_not_take_stored_meta_lead(self):
        old = {"contactId": "M1", "lead_kind": "quick_form", "first_lead_at": datetime(2026, 12, 1, 15, tzinfo=timezone.utc),
               "lead_date_et": "2026-12-01", "channel": "paid_meta", "meta_campaign_id": "120"}
        fills = [("g", {"date": "2026-12-06", "received_at": "2026-12-06T15:00:00Z", "ghlContactId": "M1", "landingPage": "/e?gclid=1"})]
        docs, _ = attr.build_docs([], fills, {}, {}, NOW)
        self.assertEqual(docs[0]["channel"], "paid_google")
        merged = attr.merge_with_existing(docs, {"M1": old})[0]
        self.assertEqual(merged["channel"], "paid_meta")
        self.assertEqual(merged["meta_campaign_id"], "120")


    def test_later_meta_repeat_with_other_campaign_keeps_first_lead_campaign(self):
        old = {"contactId": "M2", "lead_kind": "quick_form", "first_lead_at": datetime(2026, 12, 1, 15, tzinfo=timezone.utc),
               "lead_date_et": "2026-12-01", "channel": "paid_meta", "meta_campaign_id": "120", "utm_source": "facebook"}
        fills = [("g", {"date": "2026-12-06", "received_at": "2026-12-06T15:00:00Z", "ghlContactId": "M2",
                        "landingPage": "/e?fbclid=1&utm_id=999&utm_source=facebook&utm_medium=paid_social"})]
        docs, _ = attr.build_docs([], fills, {}, {}, NOW)
        merged = attr.merge_with_existing(docs, {"M2": old})[0]
        self.assertEqual(merged["channel"], "paid_meta")
        self.assertEqual(merged["meta_campaign_id"], "120")


    def test_repeat_opportunity_is_kept_when_stored_lead_had_none(self):
        old = {"contactId": "O9", "lead_kind": "website_estimate", "first_lead_at": datetime(2026, 12, 1, 15, tzinfo=timezone.utc),
               "lead_date_et": "2026-12-01", "channel": "organic_utm", "opportunityId": None}
        fills = [("f", {"date": "2026-12-06", "received_at": "2026-12-06T15:00:00Z", "ghlContactId": "O9", "ghlOpportunityId": "OPP9"})]
        docs, _ = attr.build_docs([], fills, {}, {}, NOW)
        merged = attr.merge_with_existing(docs, {"O9": old})[0]
        self.assertEqual(merged["opportunityId"], "OPP9")


    def test_same_time_resync_keeps_stored_opportunity(self):
        at = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
        old = {"contactId": "O8", "first_lead_at": at, "lead_date_et": "2026-12-01", "channel": "organic_utm", "opportunityId": "OPP8"}
        fills = [("f", {"date": "2026-12-01", "received_at": "2026-12-01T15:00:00Z", "ghlContactId": "O8", "utmSource": "google", "utmMedium": "organic"})]
        docs, _ = attr.build_docs([], fills, {}, {}, NOW)
        merged = attr.merge_with_existing(docs, {"O8": old})[0]
        self.assertEqual(merged["opportunityId"], "OPP8")


if __name__ == "__main__":
    unittest.main()
