# -*- coding: utf-8 -*-

"""Vercel Python function: /api/metrics/channel_goals

Company Overview lead-gen channel goals and the actuals that are not in
company_snapshot.

CHANNEL_GOALS is the single store for these monthly targets (Evan, 2026-10-09).
Leads are only tracked for 3PL and Inbound.

Actuals served here, for the calendar month, or for an optional
YYYY-MM-DD start/end (America/New_York, end inclusive) when both are given:
- Sweeper/Rehash: rows whose contact "Sweeper/Rehash Last Name" (opportunity
  fallback) is filled with any name. Appointments = opportunities_created
  (pipeline_scope=all) rows, sales = locked Sales grain, ran / demos = demo_rate
  rows. Same field reader as sweeper_credit.
- Leads: new opportunities in the Inbound/Lead Locker pipeline created in the
  window (America/New_York). Inbound = lead_gen_source.is_inbound_lead_source
  (Inbound, or a Facebook Quick Form variant such as FB Quick Form). 3PL = the
  remaining NR (non-refunded) Lead Locker / Solar Reviews title-bucket leads
  from inbound_cac.

Doors, Self Gen, 3PL and Inbound sales / appointments / ran / demos stay on
company_snapshot lead-source breakdowns. Reads only.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

METRICS_DIR = Path(__file__).resolve().parent
if str(METRICS_DIR) not in sys.path:
    sys.path.insert(0, str(METRICS_DIR))

from lead_gen_source import inbound_source_label, is_inbound_lead_source
from sweeper_rehash_attribution import (
    is_blank_last_name,
    stage_is_one_legger,
    sweeper_ran_and_demos,
    sweeper_rehash_last_name,
)

NY = ZoneInfo("America/New_York")

# Monthly targets. Percent goals are whole percents. None = not tracked.
CHANNEL_GOALS: dict[str, dict[str, Any]] = {
    "Doors": {"sales": 34, "opp2prelim_pct": 23, "appointments": 148, "leads": None, "demo_rate_pct": 45, "demos": 67},
    "Self Gen": {"sales": 17, "opp2prelim_pct": 30, "appointments": 57, "leads": None, "demo_rate_pct": 50, "demos": 28},
    "3PL": {"sales": 7, "opp2prelim_pct": 25, "appointments": 28, "leads": 108, "demo_rate_pct": 50, "demos": 14},
    "Inbound": {"sales": 3, "opp2prelim_pct": 30, "appointments": 10, "leads": 30, "demo_rate_pct": 60, "demos": 6},
    "Sweeper/Rehash": {"sales": 7, "opp2prelim_pct": 50, "appointments": 14, "leads": None, "demo_rate_pct": 50, "demos": 10},
}
LEADS_CHANNELS = ("3PL", "Inbound")
SELF_GEN_LEAD_SOURCES = frozenset({"self gen", "selfgen", "self-gen", "self generated", "self-generated"})
BLANK_LEAD_SOURCES = frozenset({"", "none", "null", "n/a", "crm ui", "hand", "manual"})


def _fold(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def owner_last_name(owner: Any) -> str:
    parts = _fold(owner).split(" ")
    return parts[-1] if parts and parts[-1] not in ("", "unassigned", "none", "unknown") else ""


def self_gen_reason(lead_source: Any, setter_last: Any, owner: Any, sweeper_last: Any = None) -> str | None:
    """'lead_source', 'fallback', 'override' or None (Evan, 2026-10-10).

    A setter last name equal to the opportunity owner's last name
    (case-insensitive, trimmed) is Self Gen whatever the Lead Gen Source says
    ('fallback' when the source is blank, 'override' when it named another
    channel). Lead Gen Source Self Gen also counts.

    A filled Sweeper/Rehash Last Name is never Self Gen (Evan, 2026-10-16),
    including when Lead Gen Source is Self Gen or the setter's last name
    matches the owner. Cancel resets carry that name and stay sweeper/rehash.
    """
    if not is_blank_last_name(sweeper_last):
        return None
    lead = _fold(lead_source)
    if lead in SELF_GEN_LEAD_SOURCES:
        return "lead_source"
    setter = _fold(setter_last)
    if setter and setter == owner_last_name(owner):
        return "fallback" if lead in BLANK_LEAD_SOURCES else "override"
    return None


def self_gen_actuals(created_payload: dict[str, Any], demo_payload: dict[str, Any], sales_reasons: dict[str, tuple[str, str]]) -> dict[str, Any]:
    """sales_reasons: contact id -> (reason, lead source label as in sales breakdown).

    moved_from[label] counts overridden rows under the lead-source label the
    snapshot breakdowns used, so the page can take them out of that channel.
    """
    from booking_rebooks import created_row_identity

    keys = ("appointments", "ran", "demos", "sales")
    out = dict.fromkeys(keys, 0)
    split = {r: dict.fromkeys(keys, 0) for r in ("lead_source", "fallback", "override", "rebook")}
    moved: dict[str, dict[str, int]] = {}

    def bump(reason, key, label):
        out[key] += 1
        split[reason][key] += 1
        if reason == "override":
            moved.setdefault(str(label), dict.fromkeys(keys, 0))[key] += 1

    seen: set[str] = set()
    credited_contacts: set[str] = set()
    for row in created_payload.get("sample_rows") or []:
        if not isinstance(row, dict):
            continue
        oid = created_row_identity(row)
        if not oid or oid in seen:
            continue
        seen.add(oid)
        sweeper_last = row.get("sweeperRehashLastName")
        if filled(sweeper_last):
            continue
        reason = self_gen_reason(row.get("leadGenSource"), row.get("setterLastName"), row.get("owner"), sweeper_last)
        if reason:
            bump(reason, "appointments", row.get("leadGenSource"))
            credited_contacts.add(str(row.get("contactId") or ""))
    # Consultant Booking Hub rebooks (opportunities_created include_rebooks).
    # Self Gen only: never in moved_from, so no other channel loses a count.
    rebook_contacts: set[str] = set()
    for row in created_payload.get("self_gen_rebooks") or []:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("contactId") or "")
        if not cid or cid in credited_contacts or cid in rebook_contacts or filled(row.get("sweeperRehashLastName")):
            continue
        rebook_contacts.add(cid)
        bump("rebook", "appointments", row.get("leadGenSource"))
    seen = set()
    for row in demo_payload.get("rows") or []:
        if not isinstance(row, dict):
            continue
        oid = str(row.get("opportunityId") or "")
        if oid in seen:
            continue
        seen.add(oid)
        sweeper_last = row.get("sweeperRehashLastName")
        if filled(sweeper_last):
            continue
        reason = self_gen_reason(row.get("lead_source"), row.get("setter"), row.get("closer"), sweeper_last)
        if reason:
            bump(reason, "ran", row.get("lead_source"))
            if row.get("disposition") == "Sit":
                bump(reason, "demos", row.get("lead_source"))
    for reason, label in sales_reasons.values():
        bump(reason, "sales", label)
    return {
        **out,
        "from_lead_source": split["lead_source"],
        "from_fallback": split["fallback"],
        "from_override": split["override"],
        "from_rebook": split["rebook"],
        "moved_from": moved,
    }


def filled(value: Any) -> bool:
    text = " ".join(str(value or "").split())
    return bool(text) and not is_blank_last_name(text)


def sweeper_created(created_payload: dict[str, Any]) -> int:
    from booking_rebooks import created_row_identity

    ids = {
        created_row_identity(row)
        for row in created_payload.get("sample_rows") or []
        if isinstance(row, dict) and filled(row.get("sweeperRehashLastName"))
    }
    ids.discard("")
    return len(ids)


def sweeper_ran(demo_payload: dict[str, Any]) -> tuple[int, int]:
    """Ran and demos for any pipeline whose Sweeper/Rehash Last Name is filled.

    One Legger is ran and not a demo. A later Virtual (or other) sit is not
    dropped because the contact already had an FMA sit.
    """
    return sweeper_ran_and_demos(demo_payload.get("rows") or [])


def split_leads(raws: list, sources: dict[str, str], start_local, end_local) -> dict[str, int]:
    """raws: inbound_cac RawInboundOpp. sources: opportunity id -> lead gen source.

    A refunded lead (Lead Locker stage Refunded) is in neither channel, whatever
    its Lead Gen Source says.
    """
    inbound: set[str] = set()
    three_pl: set[str] = set()
    for raw in raws:
        if not (raw.created_local and start_local <= raw.created_local < end_local):
            continue
        oid = raw.opportunity_id
        if not oid:
            continue
        if is_inbound_lead_source(sources.get(oid)) and not raw.refunded:
            inbound.add(oid)
        elif raw.bucket and not raw.refunded and not is_inbound_lead_source(sources.get(oid)):
            three_pl.add(oid)
    return {"Inbound": len(inbound), "3PL": len(three_pl)}


def lead_contact_states(raws: list) -> dict[str, dict[str, bool]]:
    """contactId -> what the Inbound/Lead Locker pipeline holds for that contact.

    live = an opportunity that is not refunded, bucket = a non-refunded Lead Locker /
    Solar Reviews title, refunded = a Refunded opportunity. Any creation date.
    """
    out: dict[str, dict[str, bool]] = {}
    for raw in raws:
        cid = str(getattr(raw, "contact_id", "") or "").strip()
        if not cid:
            continue
        state = out.setdefault(cid, {"live": False, "bucket": False, "refunded": False})
        if raw.refunded:
            state["refunded"] = True
        else:
            state["live"] = True
            if raw.bucket:
                state["bucket"] = True
    return out


def split_lead_demos(demo_rows: list, contacts: dict[str, dict[str, bool]]) -> dict[str, int]:
    """Demos from the same channels split_leads counts, month to date.

    A demo is Appointment Outcome Sit. A One Legger is never a demo, a filled
    Sweeper/Rehash Last Name is never Ollie's, and a contact counts once, on its
    first Sit. The contact has to hold a lead in the Inbound/Lead Locker
    pipeline that is not refunded, and its channel follows the lead split:
    Lead Gen Source Inbound (incl. Facebook Quick Form) is Inbound, and any
    other source whose lead has a Lead Locker / Solar Reviews title is 3PL. A
    contact with no such lead, or whose Lead Locker opportunities are all
    refunded, is in neither channel. The lead itself may have been created in an
    earlier month; leads are counted by creation month and demos by Sit month.
    """
    first: dict[str, tuple[str, str]] = {}
    for row in demo_rows or []:
        if not isinstance(row, dict) or row.get("disposition") != "Sit":
            continue
        if stage_is_one_legger(row.get("pipelineStageName") or row.get("pipelineStage") or row.get("stageName")):
            continue
        if filled(row.get("sweeperRehashLastName")):
            continue
        cid = str(row.get("contactId") or "").strip()
        key = cid or "opp:" + str(row.get("opportunityId") or "")
        if key == "opp:":
            continue
        when = str(row.get("frozenAppointmentOccurredAt") or row.get("appointmentOccurredAt") or "")
        kept = first.get(key)
        if kept is None or (when and (not kept[0] or when < kept[0])):
            first[key] = (when, str(row.get("lead_source") or ""))
    out = {"Inbound": 0, "3PL": 0}
    for key, (_, source) in first.items():
        state = contacts.get(key)
        if not state or not state["live"]:
            continue
        if is_inbound_lead_source(source):
            out["Inbound"] += 1
        elif state["bucket"]:
            out["3PL"] += 1
    return out


def compute_leads(db, start_local, end_local, opps: list | None = None) -> dict[str, int]:
    import inbound_cac as ic

    if opps is None:
        opps = ic.load_inbound_opps(db)
    raws, contact_of = [], {}
    for opp in opps:
        raw = ic.raw_from_opp(opp, NY)
        if raw.created_local and start_local <= raw.created_local < end_local:
            raws.append(raw)
            contact_of[raw.opportunity_id] = raw.contact_id
    contacts = ic.load_contacts_by_ids(db, list(contact_of.values()))
    sources = {
        oid: ic.normalize_lead_gen_source(
            ic.contact_custom_field(contacts.get(cid) or {}, ic.LEAD_GEN_SOURCE_CONTACT_CF_ID)
        )
        for oid, cid in contact_of.items()
    }
    return split_leads(raws, sources, start_local, end_local)


def compute_lead_demos(opps: list, demo_payload: dict[str, Any]) -> dict[str, int]:
    import inbound_cac as ic

    raws = [ic.raw_from_opp(opp, NY) for opp in opps]
    return split_lead_demos(demo_payload.get("rows") or [], lead_contact_states(raws))


def parse_date_range(start: str | None, end: str | None) -> tuple[str | None, str | None]:
    """Optional YYYY-MM-DD window. Both empty keeps the calendar month.

    A span is the number of days from start to end. More than 93 is rejected.
    """
    if start is None and end is None:
        return None, None
    if not start or not end:
        raise ValueError("start and end must both be provided")
    try:
        start_d = datetime.strptime(start, "%Y-%m-%d").date()
        end_d = datetime.strptime(end, "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise ValueError("start and end must be YYYY-MM-DD") from exc
    if start_d.isoformat() != start or end_d.isoformat() != end:
        raise ValueError("start and end must be YYYY-MM-DD")
    if end_d < start_d:
        raise ValueError("end must be on or after start")
    if (end_d - start_d).days > 93:
        raise ValueError("date range cannot exceed 93 days")
    return start, end


def compute_channel_goals(db, *, year: int, month: int, start: str | None = None, end: str | None = None) -> dict[str, Any]:
    import demo_rate
    from opportunities_created import MetricContract, compute, date_range_window, month_window
    from sales import SalesMetricContract, compute_sales

    start, end = parse_date_range(start, end)
    if start and end:
        start_local, end_local, window_start_local, window_end_local = date_range_window(start, end, "America/New_York")
    else:
        start_local, end_local, window_start_local, window_end_local = month_window(year, month, "America/New_York")
    import sales as sales_mod

    sold: set[str] = set()
    self_sold: dict[str, tuple[str, str]] = {}
    sc = SalesMetricContract()

    def contact_cf(contact, field_id):
        for cf in (contact or {}).get("customFields") or []:
            if isinstance(cf, dict) and cf.get("id") == field_id:
                val = cf.get("value")
                return cf.get("fieldValueString") if val in (None, "") else val
        return None

    def on_sale(*, opp, contact, contact_id, sold_date, salesperson):
        if contact_id and filled(sweeper_rehash_last_name(contact, opp)):
            sold.add(str(contact_id))
        lead = contact_cf(contact, sc.lead_gen_source_custom_field_id)
        if not lead:
            attr = (contact or {}).get("attributionSource") or {}
            if isinstance(attr, dict):
                lead = attr.get("sessionSource") or attr.get("medium")
        primary = str(contact_cf(contact, sc.setter_last_name_custom_field_id) or "").strip()
        fallback = str(contact_cf(contact, sc.setter_last_name_fallback_custom_field_id) or "").strip()
        setter = primary
        if not setter or (setter.casefold() in sales_mod.INVALID_PRIMARY_SETTERS and fallback):
            setter = fallback or setter
        reason = self_gen_reason(lead, setter, salesperson, sweeper_rehash_last_name(contact, opp))
        label = str(lead).strip() if lead is not None else ""
        if label.casefold() in {"crm ui", "hand", "", "none", "null", "n/a"}:
            label = "none"
        label = inbound_source_label(label) or label
        if contact_id and reason:
            self_sold[str(contact_id)] = (reason, label)

    with ThreadPoolExecutor(max_workers=4) as ex:
        if start and end:
            f_created = ex.submit(compute, db, MetricContract(), year=year, month=month, pipeline_scope="all", start=start, end=end, include_rebooks=True)
            f_demo = ex.submit(demo_rate.build_payload, db, year, month, {}, start=start, end=end)
            f_sales = ex.submit(
                compute_sales, db, SalesMetricContract(),
                year=year, month=month, tz="America/New_York", start=start, end=end, on_sale=on_sale,
            )
        else:
            f_created = ex.submit(compute, db, MetricContract(), year=year, month=month, pipeline_scope="all", include_rebooks=True)
            f_demo = ex.submit(demo_rate.build_payload, db, year, month, {})
            f_sales = ex.submit(compute_sales, db, SalesMetricContract(), year=year, month=month, tz="America/New_York", on_sale=on_sale)
        def lead_job():
            import inbound_cac as ic

            opps = ic.load_inbound_opps(db)
            try:
                return opps, compute_leads(db, start_local, end_local, opps=opps)
            except Exception:
                return opps, {"Inbound": None, "3PL": None}

        f_leads = ex.submit(lead_job)
        created = f_created.result()
        demo_payload = f_demo.result()
        ran, demos = sweeper_ran(demo_payload)
        f_sales.result()
        lead_opps = None
        try:
            lead_opps, leads = f_leads.result()
        except Exception:
            leads = {"Inbound": None, "3PL": None}
        try:
            lead_demos: dict[str, Any] = (
                compute_lead_demos(lead_opps, demo_payload) if lead_opps is not None else {"Inbound": None, "3PL": None}
            )
        except Exception:
            lead_demos = {"Inbound": None, "3PL": None}

    return {
        "metric": "channel_goals",
        "year": year,
        "month": month,
        "start": start,
        "end": end,
        "timezone": "America/New_York",
        "window_start_local": window_start_local,
        "window_end_local": window_end_local,
        "goals": CHANNEL_GOALS,
        "leads_channels": list(LEADS_CHANNELS),
        "leads": leads,
        "lead_demos": lead_demos,
        "self_gen": self_gen_actuals(created, demo_payload, self_sold),
        "sweeper": {"appointments": sweeper_created(created), "ran": ran, "demos": demos, "sales": len(sold)},
        "contract": {
            "sweeper": "Sweeper/Rehash Last Name filled (any name), contact then opportunity",
            "leads_inbound": "Non-refunded Inbound/Lead Locker pipeline opps created in month whose Lead Gen Source counts as Inbound, including Facebook Quick Form and FB Quick Form",
            "leads_3pl": "Remaining non-refunded Lead Locker / Solar Reviews title-bucket opps created in month",
            "lead_demos": "Demos in the month (Appointment Outcome Sit, one per contact, never a One Legger, never a filled Sweeper/Rehash Last Name) from contacts holding a non-refunded Inbound/Lead Locker lead: Lead Gen Source Inbound is Inbound, any other source whose lead has a Lead Locker / Solar Reviews title is 3PL; refunded-only and non-lead contacts are left out",
            "self_gen": "Lead Gen Source Self Gen, or setter last name equals the opportunity owner's last name (case-insensitive), which overrides any other Lead Gen Source. A filled Sweeper/Rehash Last Name is never Self Gen. Appointments also add consultant Booking Hub rebooks (opportunities_created self_gen_rebooks, split from_rebook), at most one per contact and never a contact already counted through createdAt.",
            "demo_rate": "demos / appointments ran",
            "opp2prelim": "sales / appointments ran",
            "excluded_pipeline_ids": ["5hPKCGzAskcC6LEZuc1H"],
        },
        "generated_at": datetime.utcnow().isoformat() + "Z",
    }


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            now = datetime.now(NY)
            year = int(qs.get("year", [str(now.year)])[0])
            month = int(qs.get("month", [str(now.month)])[0])
            if not (1 <= month <= 12 and 2020 <= year <= 2100):
                raise ValueError("valid year and month are required")
            start = (qs.get("start") or [None])[0]
            end = (qs.get("end") or [None])[0]
            start, end = parse_date_range(start, end)
            from sales import get_db

            body = json.dumps(compute_channel_goals(get_db(), year=year, month=month, start=start, end=end)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "public, s-maxage=600, stale-while-revalidate=3600")
            self.end_headers()
            self.wfile.write(body)
        except ValueError as e:
            self._err(400, "ERROR: " + str(e))
        except Exception:
            self._err(500, "ERROR: channel goals unavailable")

    def _err(self, code: int, text: str):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(text.encode("utf-8"))
