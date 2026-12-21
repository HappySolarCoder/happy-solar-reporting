# -*- coding: utf-8 -*-

"""Momentum "TPP CA Pipeline Report" parser and dashboard view.

Source: Momentum Solar's daily email (subject "TPP CA Pipeline Report") with
the xlsx "TPP - Group CA - Pipeline and Stips Report as of MM-DD-YYYY".
The workbook is read with the standard library (zipfile + xml), so no new
dependency ships. Nothing here touches Firestore or GHL.

The report carries no phone, email or street address. It does carry the
customer name, which stays on the dashboard screen only.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Iterable
from xml.etree import ElementTree as ET

NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "pr": "http://schemas.openxmlformats.org/package/2006/relationships",
}
EXCEL_EPOCH = datetime(1899, 12, 30)
FILENAME_RE = re.compile(r"Pipeline and Stips Report as of (\d{2})-(\d{2})-(\d{4})", re.I)
MAX_XLSX_BYTES = 5_000_000
JEFF_SA_BUSINESS_DAYS = 5  # Jeff 2026-12-14: was 3, now 5 full business days
MISSING_SALE_BUSINESS_DAYS = 3
MISSING_SALE_LOOKBACK_DAYS = 60
SECTION_ORDER = (
    "Pre-Install Pipeline",
    "CP1 Pending + Install",
    "Post-Install, Not System Energized",
    "Retention / Cancelled",
    "System Energized",
)
INACTIVE_SECTIONS = frozenset({"Retention / Cancelled", "System Energized"})

# "Sales missing from the report": rows hidden from that dashboard list only
# (Jeff 2026-12-14). Keyed by GHL contact_id. Nothing in GHL, the Sales
# metric, matched/waiting or the stored snapshot changes.
MISSING_SALES_DASHBOARD_EXCLUSIONS: dict[str, str] = {
    "nGkRrR7FeQGl1GBUOrPi": "Nick Latona: cancelled (GHL stage Sale Cancelled)",
    "C999TfNfnC3WsbnmyZvo": "Jen Bentley: = Jennifer Lerch, TPP-CA-192702 on the report",
    "ZdPEtc2fNR1ew8pReywM": "Temple Boggs: = Mary Mccullough-Boggs, TPP-CA-192776 on the report",
    "PoarLnMtUe78JTxExQQy": "Tracy Koepp: = Tracy Dulniak, TPP-CA-193716 on the report",
    "PGCOFDEvD2hsfFe0yxbZ": "Afton Brousse: not a sale; marked 12/4, later deleted from GHL",
}

# "Stips and blockers" aging colors (Jeff 2026-12-14). Keyed off the project's
# "Design Complete" date column (design_complete), not a stage name: calendar
# days from that date to the report date, whatever the current ops step.
DESIGN_AGING_COLUMN = "Design Complete"
# "Past 7 days" = more than 7 (>= 8) yellow; "past 21 days" = more than 21
# (>= 22) red. Exactly 7 stays uncolored, exactly 21 stays yellow.
DESIGN_AGING_YELLOW_AFTER_DAYS = 7
DESIGN_AGING_RED_AFTER_DAYS = 21

# Retention vs GHL "Sale Cancelled" check (read-only, computed at ingest).
RETENTION_OPS_STEP = "Retention"
RETENTION_UNCERTAIN_TIERS = frozenset({"nickname", "household", "spelling", "name_only"})
# A row is cleared (flag False) only on a reliable link: see link_reliable.
RETENTION_STRICT_SPELLING_DAYS = 7
RETENTION_UNCONFIRMED_NOTE = "check match: GHL contact not confirmed as this customer"

PROJECT_COLUMNS = {
    "Project Number": "project_number",
    "Sale Date": "sale_date",
    "Rep Name": "rep",
    "Customer Name": "customer",
    "Current System Size": "system_kw",
    "Current Financing": "financing",
    "Current Ops Step": "ops_step",
    "Sub Status": "sub_status",
    "Site Assessment Date": "sa_date",
    "Site Assessment Upload Date": "sa_upload_date",
    "Design Complete": "design_complete",
    "PTI Sent Date": "pti_sent",
    "PTI Approved Date": "pti_approved",
    "Permit Sent Date": "permit_sent",
    "Permit Approved Date": "permit_approved",
    "Checkpoint 1 Enter Date": "cp1_enter",
    "Checkpoint 1 Approved Date": "cp1_approved",
    "Scheduled Installed Date": "install_scheduled",
    "Racking Installed Date": "racking_installed",
    "Panels Installed Date": "panels_installed",
    "Construction Complete Date": "construction_complete",
    "M2 Approved Date": "m2_approved",
    "PTO Sent Date": "pto_sent",
    "PTO Received Date": "pto_received",
    "Energization Date": "energized",
    "M3 Approved Date": "m3_approved",
}
FINANCE_COLUMNS = {
    "M1 Submitted": "m1_submitted",
    "M1 Approval Date": "m1_approved",
    "M1 Paid Date": "m1_paid",
    "M1 Status": "m1_status",
    "M2 Submitted": "m2_submitted",
    "M2 Paid": "m2_paid",
    "M2 Status": "m2_status",
    "M3 Submitted": "m3_submitted",
    "M3 Paid": "m3_paid",
    "M3 Status": "m3_status",
}
STIP_COLUMNS = {
    "Project Number": "project_number",
    "Savajo Status": "savajo_status",
    "Stip Initial Reported Date": "reported_at",
    "Current Active Stip(s)": "active_stips",
    "Finance Stip Details": "finance_details",
    "Operations Stips": "operations_stips",
    "Other TPP Action Needed": "other_action",
    "Last Stip Added": "last_stip_added",
    "Days Outanding": "days_outstanding",
    "Ops Stop Stip": "ops_stop",
    "Last Notification": "last_notification",
    "Total Times Notified": "times_notified",
}
# Milestone dates that mark progress. "Days since last milestone" uses these.
PROGRESS_FIELDS = (
    "sale_date", "sa_date", "sa_upload_date", "design_complete", "pti_sent",
    "pti_approved", "permit_sent", "permit_approved", "cp1_enter", "cp1_approved",
    "racking_installed", "panels_installed", "construction_complete", "m2_approved",
    "pto_sent", "pto_received", "energized", "m3_approved",
)
# Never stored or rendered, even if Momentum adds them later.
FORBIDDEN_HEADER_WORDS = ("phone", "email", "e-mail", "address", "street", "zip", "postal")


# ---------------------------------------------------------------- xlsx reader

def _col_index(ref: str) -> int:
    letters = "".join(ch for ch in ref if ch.isalpha())
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


_DATE_FMT_IDS = set(range(14, 23)) | {45, 46, 47}


def _date_style_ids(zf: zipfile.ZipFile) -> set[int]:
    try:
        root = ET.fromstring(zf.read("xl/styles.xml"))
    except KeyError:
        return set()
    custom: dict[int, str] = {}
    for fmt in root.findall("m:numFmts/m:numFmt", NS):
        custom[int(fmt.get("numFmtId", "0"))] = fmt.get("formatCode", "")
    out: set[int] = set()
    xfs = root.find("m:cellXfs", NS)
    if xfs is None:
        return out
    for idx, xf in enumerate(xfs.findall("m:xf", NS)):
        fid = int(xf.get("numFmtId", "0"))
        if fid in _DATE_FMT_IDS:
            out.add(idx)
            continue
        code = re.sub(r"\[[^\]]*\]|\"[^\"]*\"", "", custom.get(fid, "")).lower()
        if code and any(t in code for t in ("yy", "dd", "mm", "d/", "m/", "h:")):
            out.add(idx)
    return out


def excel_serial_to_datetime(value: float) -> datetime:
    return EXCEL_EPOCH + timedelta(days=float(value))


def read_xlsx(data: bytes) -> dict[str, list[list[Any]]]:
    """Return {sheet name: rows}. Dates come back as datetime."""
    if not data or len(data) > MAX_XLSX_BYTES:
        raise ValueError("size")
    try:
        return _read_xlsx(data)
    except (zipfile.BadZipFile, KeyError, ET.ParseError, IndexError) as exc:
        raise ValueError("not an xlsx workbook") from exc


def _read_xlsx(data: bytes) -> dict[str, list[list[Any]]]:
    zf = zipfile.ZipFile(io.BytesIO(data))
    shared: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
        for si in sroot.findall("m:si", NS):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % NS["m"])))
    date_styles = _date_style_ids(zf)
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    targets = {rel.get("Id"): rel.get("Target") for rel in rels.findall("pr:Relationship", NS)}
    sheets: dict[str, list[list[Any]]] = {}
    for sheet in wb.findall("m:sheets/m:sheet", NS):
        rid = sheet.get("{%s}id" % NS["r"])
        target = (targets.get(rid) or "").lstrip("/")
        path = target if target.startswith("xl/") else "xl/" + target
        root = ET.fromstring(zf.read(path))
        rows: list[list[Any]] = []
        for row in root.findall("m:sheetData/m:row", NS):
            rnum = int(row.get("r", len(rows) + 1))
            while len(rows) < rnum - 1:
                rows.append([])
            cells: list[Any] = []
            for c in row.findall("m:c", NS):
                idx = _col_index(c.get("r", ""))
                kind = c.get("t", "n")
                v = c.find("m:v", NS)
                value: Any = None
                if kind == "s" and v is not None:
                    value = shared[int(v.text)]
                elif kind == "inlineStr":
                    value = "".join(t.text or "" for t in c.iter("{%s}t" % NS["m"]))
                elif kind in ("str", "e") and v is not None:
                    value = v.text
                elif kind == "b" and v is not None:
                    value = v.text == "1"
                elif v is not None and v.text not in (None, ""):
                    num = float(v.text)
                    if int(c.get("s", "0")) in date_styles:
                        value = excel_serial_to_datetime(num)
                    else:
                        value = int(num) if num.is_integer() else num
                while len(cells) < idx:
                    cells.append(None)
                cells.append(value)
            rows.append(cells)
        sheets[sheet.get("name", "")] = rows
    return sheets


# ------------------------------------------------------------------ helpers

def _text(value: Any, limit: int = 300) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    return " ".join(str(value).split())[:limit]


def _day(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _text(value)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return text[:10]
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if m:
        return f"{int(m.group(3)):04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return None


def _num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _nonempty(row: list[Any]) -> list[Any]:
    return [c for c in row if c not in (None, "")]


def _meta(rows: list[list[Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for row in rows[:8]:
        vals = _nonempty(row)
        if len(vals) == 2 and isinstance(vals[0], str) and vals[0].endswith(":"):
            out[vals[0].rstrip(":").strip()] = vals[1]
    return out


def _safe_headers(header: list[Any]) -> list[str]:
    out = []
    for h in header:
        name = _text(h)
        if any(word in name.lower() for word in FORBIDDEN_HEADER_WORDS):
            name = ""  # dropped: never store contact info
        out.append(name)
    return out


def _sectioned_table(rows: list[list[Any]], first_header: str = "Project Number"):
    """Yield (section, {header: value}) for each data row under each header."""
    section = ""
    header: list[str] | None = None
    for row in rows:
        vals = _nonempty(row)
        if not vals:
            continue
        if _text(row[0] if row else "") == first_header:
            header = _safe_headers(row)
            continue
        if header is None:
            if len(vals) == 1 and isinstance(vals[0], str):
                section = vals[0].strip()
            continue
        if len(vals) == 1 and isinstance(vals[0], str) and not _text(row[0]).upper().startswith("TPP-"):
            section = vals[0].strip()
            continue
        if not _text(row[0]):
            continue
        record = {}
        for i, h in enumerate(header):
            if h:
                record[h] = row[i] if i < len(row) else None
        yield section, record


def report_date_from_filename(filename: str) -> str | None:
    m = FILENAME_RE.search(filename or "")
    if not m:
        return None
    return f"{m.group(3)}-{m.group(1)}-{m.group(2)}"


def split_stips(value: Any) -> list[str]:
    return [p.strip() for p in _text(value, 1000).split(";") if p.strip()]


# --------------------------------------------------------------- the parser

def parse_report(data: bytes, filename: str = "") -> dict[str, Any]:
    sheets = read_xlsx(data)
    listing = sheets.get("Project Listing")
    if not listing:
        raise ValueError("no Project Listing sheet")
    meta = _meta(listing)
    report_date = _day(meta.get("Report Date")) or report_date_from_filename(filename)
    if not report_date:
        raise ValueError("no report date")

    projects: list[dict[str, Any]] = []
    by_number: dict[str, dict[str, Any]] = {}
    for section, rec in _sectioned_table(listing):
        number = _text(rec.get("Project Number"), 40)
        if not number or number in by_number:
            continue
        item: dict[str, Any] = {"section": section}
        for header, key in PROJECT_COLUMNS.items():
            raw = rec.get(header)
            if key in ("project_number", "rep", "customer", "financing", "ops_step", "sub_status"):
                item[key] = _text(raw, 200)
            elif key == "system_kw":
                item[key] = _num(raw)
            else:
                item[key] = _day(raw)
        by_number[number] = item
        projects.append(item)

    for _section, rec in _sectioned_table(sheets.get("Financial Partner Milestones") or []):
        item = by_number.get(_text(rec.get("Project Number"), 40))
        if not item:
            continue
        for header, key in FINANCE_COLUMNS.items():
            raw = rec.get(header)
            item[key] = _text(raw, 80) if key.endswith("_status") else _day(raw)

    stips: dict[str, dict[str, Any]] = {}
    for sheet_name in ("All Stips", "Ops Stop Stips"):
        for _section, rec in _sectioned_table(sheets.get(sheet_name) or []):
            number = _text(rec.get("Project Number"), 40)
            if not number:
                continue
            stip = stips.setdefault(number, {"project_number": number})
            for header, key in STIP_COLUMNS.items():
                if header not in rec or key == "project_number":
                    continue
                raw = rec.get(header)
                if key == "active_stips":
                    stip[key] = split_stips(raw)
                elif key == "ops_stop":
                    stip[key] = bool(_text(raw)) or stip.get(key, False)
                elif key in ("reported_at", "last_notification", "last_stip_added"):
                    stip[key] = _day(raw)
                elif key in ("days_outstanding", "times_notified"):
                    stip[key] = _num(raw)
                else:
                    stip[key] = _text(raw, 400)
            if sheet_name == "Ops Stop Stips":
                stip["ops_stop"] = True
    for number, stip in stips.items():
        item = by_number.get(number)
        stip.setdefault("ops_stop", False)
        if item:
            stip["customer"] = item.get("customer", "")
            stip["rep"] = item.get("rep", "")
            stip["sale_date"] = item.get("sale_date")
            stip["ops_step"] = item.get("ops_step", "")

    summary = sheets.get("Pipeline Summary") or []
    stage_rows: list[dict[str, Any]] = []
    section = ""
    for row in summary:
        vals = _nonempty(row)
        if len(vals) == 1 and isinstance(vals[0], str) and vals[0] in SECTION_ORDER:
            section = vals[0]
        elif len(vals) == 4 and isinstance(vals[0], (int, float)) and isinstance(vals[1], str):
            stage_rows.append({"section": section, "stage": vals[1], "count": int(vals[2])})

    milestones = []
    review = sheets.get("Milestone Review") or []
    review_meta = _meta(review)
    in_table = False
    for row in review:
        vals = _nonempty(row)
        if vals[:1] == ["Milestone"]:
            in_table = True
            continue
        if in_table and len(vals) == 4 and isinstance(vals[0], str):
            milestones.append({
                "milestone": vals[0],
                "current": _num(vals[1]),
                "prior": _num(vals[2]),
                "change": _num(vals[3]),
            })

    cycle: dict[str, list[dict[str, Any]]] = {"stage_to_stage": [], "contract_to_stage": []}
    bucket = None
    for row in sheets.get("Cycle Times") or []:
        vals = _nonempty(row)
        if not vals:
            continue
        label = _text(vals[0])
        if label.startswith("Stage-to-Stage"):
            bucket = "stage_to_stage"
        elif label.startswith("Contract-to-Stage"):
            bucket = "contract_to_stage"
        elif label.startswith("Per-Project"):
            bucket = None
        elif bucket and len(vals) == 5 and "->" in label:
            cycle[bucket].append({
                "transition": label.replace("->", "→"),
                "avg_days": _num(vals[1]),
                "min_days": _num(vals[2]),
                "max_days": _num(vals[3]),
                "projects": _num(vals[4]),
            })

    return {
        "report_date": report_date,
        "tpp_group": _text(meta.get("TPP Group"), 80),
        "total_projects": int(_num(meta.get("Total Projects")) or len(projects)),
        "filename": _text(filename, 200),
        "sheets": sorted(sheets),
        "projects": projects,
        "stips": sorted(stips.values(), key=lambda s: (s.get("reported_at") or "", s["project_number"])),
        "summary_stages": stage_rows,
        "milestones": milestones,
        "report_week": _text(review_meta.get("Report Week"), 40),
        "prior_week": _text(review_meta.get("Prior Week"), 40),
        "cycle_times": cycle,
    }


# ------------------------------------------------------------ business days

def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def us_holidays(year: int) -> set[date]:
    """Installer office holidays: federal holidays Momentum-style offices close.

    New Year's, MLK, Presidents, Memorial, Juneteenth, Independence, Labor,
    Thanksgiving + the Friday after, Christmas. Fixed dates move to the
    Friday/Monday when they land on a weekend. Columbus and Veterans Day stay
    business days.
    """
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    return {
        _observed(date(year, 1, 1)),
        _nth_weekday(year, 1, 0, 3),
        _nth_weekday(year, 2, 0, 3),
        _last_weekday(year, 5, 0),
        _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),
        thanksgiving,
        thanksgiving + timedelta(days=1),
        _observed(date(year, 12, 25)),
    }


def is_business_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    return d not in us_holidays(d.year) and d not in us_holidays(d.year + 1)


def business_days_between(start: str | date, end: str | date) -> int:
    """Full business days strictly after start and strictly before end.

    The report lands in the morning, so the report day itself is not a full
    day yet. A survey on Monday with no photos is 3 days late on Friday's report.
    """
    s = date.fromisoformat(start) if isinstance(start, str) else start
    e = date.fromisoformat(end) if isinstance(end, str) else end
    if e <= s:
        return 0
    n = 0
    d = s + timedelta(days=1)
    while d < e:
        if is_business_day(d):
            n += 1
        d += timedelta(days=1)
    return n


def _days(start: str | None, end: str) -> int | None:
    if not start:
        return None
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


# ----------------------------------------------------- daily stage tracking

def carry_stage_since(projects: list[dict[str, Any]], previous: dict[str, Any] | None, report_date: str) -> None:
    """Set stage_since on each project from the prior daily snapshot.

    Same project + same ops step as yesterday keeps yesterday's stage_since.
    A new project or a changed step starts today. Without a prior snapshot
    the last milestone date is the best known start (stage_since_basis).
    """
    prior = {}
    if previous and previous.get("report_date", "") < report_date:
        prior = {p.get("project_number"): p for p in previous.get("projects") or []}
    for p in projects:
        old = prior.get(p.get("project_number"))
        if old and old.get("ops_step") == p.get("ops_step") and old.get("stage_since"):
            p["stage_since"] = old["stage_since"]
            p["stage_since_basis"] = old.get("stage_since_basis", "snapshot")
        elif old:
            p["stage_since"] = report_date
            p["stage_since_basis"] = "snapshot"
        else:
            last = last_milestone(p, report_date)
            p["stage_since"] = last or report_date
            p["stage_since_basis"] = "milestone"


def last_milestone(p: dict[str, Any], report_date: str) -> str | None:
    days = [p.get(k) for k in PROGRESS_FIELDS if p.get(k) and p.get(k) <= report_date]
    return max(days) if days else None


# ---------------------------------------------------------------- the rules

def sa_photo_overdue(projects: Iterable[dict[str, Any]], report_date: str, threshold: int = JEFF_SA_BUSINESS_DAYS) -> list[dict[str, Any]]:
    """Jeff's rule: survey done, no assessment photos after 5+ business days.

    Survey done = Site Assessment Date on or before the report date.
    No photos = Site Assessment Upload Date blank. Retention / Cancelled and
    System Energized projects are skipped.
    """
    out = []
    for p in projects:
        if p.get("section") in INACTIVE_SECTIONS:
            continue
        sa = p.get("sa_date")
        if not sa or sa >= report_date or p.get("sa_upload_date"):
            continue
        late = business_days_between(sa, report_date)
        if late >= threshold:
            out.append({**_row_ids(p), "sa_date": sa, "business_days": late, "ops_step": p.get("ops_step", "")})
    out.sort(key=lambda r: (-r["business_days"], r["project_number"]))
    return out


def _row_ids(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "project_number": p.get("project_number", ""),
        "customer": p.get("customer", ""),
        "rep": p.get("rep", ""),
        "sale_date": p.get("sale_date"),
    }


_SUFFIX = {"jr", "sr", "ii", "iii", "iv"}
NICKNAMES = {
    "bob": "robert", "rob": "robert", "bobby": "robert", "bill": "william", "will": "william",
    "jim": "james", "jimmy": "james", "mike": "michael", "joe": "joseph", "joey": "joseph",
    "steve": "steven", "stephen": "steven", "sue": "susan", "suzy": "susan", "shawn": "sean",
    "shaun": "sean", "jen": "jennifer", "jenn": "jennifer", "jenny": "jennifer", "tom": "thomas",
    "dick": "richard", "rick": "richard", "rich": "richard", "dave": "david", "dan": "daniel",
    "danny": "daniel", "matt": "matthew", "nick": "nicholas", "tony": "anthony", "pat": "patrick",
    "peggy": "margaret", "maggie": "margaret", "liz": "elizabeth", "beth": "elizabeth",
    "betty": "elizabeth", "kathy": "katherine", "kathleen": "katherine", "kate": "katherine",
    "katie": "katherine", "cathy": "catherine", "chuck": "charles", "charlie": "charles",
    "ed": "edward", "eddie": "edward", "ted": "edward", "andy": "andrew", "drew": "andrew",
    "ben": "benjamin", "greg": "gregory", "jon": "jonathan", "larry": "lawrence", "ray": "raymond",
    "sam": "samuel", "tim": "timothy", "vince": "vincent", "deb": "deborah", "debbie": "deborah",
    "barb": "barbara", "pam": "pamela", "sandy": "sandra", "cindy": "cynthia", "terry": "terrence",
}


def name_key(value: Any) -> tuple[str, str]:
    """(first, last) lowercased. Accepts "First Last" and "Last, First"."""
    text = _text(value, 200).lower()
    if "," in text:
        last, _, first = text.partition(",")
        text = f"{first} {last}"
    tokens = [t for t in re.sub(r"[^a-z\s'-]", " ", text).replace("'", "").split() if t not in _SUFFIX]
    if not tokens:
        return ("", "")
    return (tokens[0], tokens[-1])


def first_names_compatible(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b or a.startswith(b) or b.startswith(a):
        return True
    if len(a) >= 3 and len(b) >= 3 and a[:3] == b[:3]:
        return True
    return NICKNAMES.get(a, a) == NICKNAMES.get(b, b)


def _last_close(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.75


def match_tier(sale: dict[str, Any], project: dict[str, Any]) -> str | None:
    """How a GHL sale matches a report row, or None.

    exact      same first and last name, sale dates within 35 days
    nickname   same last name, first names compatible (Nick/Nicholas), 35 days
    household  same last name, different first name, sale dates within 3 days
               (the contract is in the spouse's name)
    spelling   compatible first name, last name 75%+ alike, within 7 days
    """
    sf, sl = name_key(sale.get("customer"))
    pf, pl = name_key(project.get("customer"))
    if not sl or not pl:
        return None
    sold, booked = sale.get("sold_date"), project.get("sale_date")
    if not sold or not booked:
        return None
    gap = abs(_days(booked, sold) or 0)
    if sl == pl:
        if sf == pf and gap <= 35:
            return "exact"
        if first_names_compatible(sf, pf) and gap <= 35:
            return "nickname"
        if gap <= 3:
            return "household"
        return None
    if first_names_compatible(sf, pf) and _last_close(sl, pl) and gap <= 7:
        return "spelling"
    return None


_TIER_RANK = {"exact": 0, "nickname": 1, "household": 2, "spelling": 3}


def _person(value: Any) -> str:
    return " ".join(_text(value, 120).lower().split())


def _possible_project(sale: dict[str, Any], projects: list[dict[str, Any]], used: set[str]) -> str:
    """A still-unmatched report row with the same rep and the same sale date.

    Shown next to a missing sale so a person can check it. It never counts as
    a match: the customer name differs, so it may be a different deal.
    """
    hits = [
        p.get("project_number", "")
        for p in projects
        if p.get("project_number") not in used
        and p.get("sale_date") == sale.get("sold_date")
        and _person(p.get("rep")) == _person(sale.get("salesperson"))
    ]
    return hits[0] if len(hits) == 1 else ""


def _sale_link_tied(sales: list[dict[str, Any]], project: dict[str, Any] | None, tier: str) -> bool:
    """True when two or more different sold contacts match the project at the
    chosen tier or better (match_tier), among the sales passed in. At ingest
    that is the loaded list only (report date minus MISSING_SALE_LOOKBACK_DAYS
    up to the report date), so a same-name contact sold before that range or
    after the report date is not seen here; retention_check closes that gap
    with contact_ties_link against ghl_contacts_v2. Repeat rows for one
    contact_id count once; a sale with no contact_id counts as its own
    contact (cannot tell, so it ties)."""
    if project is None:
        return True
    rank = _TIER_RANK.get(tier, 9)
    ids: set[str] = set()
    for i, s in enumerate(sales):
        t = match_tier(s, project)
        if t and _TIER_RANK[t] <= rank:
            ids.add(str(s.get("contact_id") or "") or f"#row{i}")
            if len(ids) > 1:
                return True
    return False


def match_sales_to_report(
    sales: list[dict[str, Any]],
    projects: list[dict[str, Any]],
    report_date: str,
    *,
    min_business_days: int = MISSING_SALE_BUSINESS_DAYS,
    lookback_days: int = MISSING_SALE_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """Our Momentum sales that are not on the report yet.

    The report has no GHL id, so the key is the customer name plus the sale
    date (see match_tier). Each report row is used once, best tier first.
    Window: sold within lookback_days of the report date, and at least
    min_business_days full business days before it, so a brand-new sale has
    time to reach Momentum's system before it counts as missing.
    """
    start = (date.fromisoformat(report_date) - timedelta(days=lookback_days)).isoformat()
    in_window = [s for s in sales if s.get("sold_date") and start <= s["sold_date"] <= report_date]
    pairs = []
    for i, s in enumerate(in_window):
        for p in projects:
            tier = match_tier(s, p)
            if tier:
                gap = abs(_days(p.get("sale_date"), s["sold_date"]) or 0)
                pairs.append((_TIER_RANK[tier], gap, i, p.get("project_number", ""), tier))
    pairs.sort()
    used_sales: dict[int, tuple[str, str]] = {}
    used_projects: set[str] = set()
    for _rank, _gap, i, number, tier in pairs:
        if i in used_sales or number in used_projects:
            continue
        used_sales[i] = (number, tier)
        used_projects.add(number)
    by_number = {p.get("project_number", ""): p for p in projects}
    missing, matched, waiting = [], [], []
    for i, s in enumerate(in_window):
        row = {
            "contact_id": s.get("contact_id", ""),
            "customer": s.get("customer", ""),
            "sold_date": s["sold_date"],
            "salesperson": s.get("salesperson", ""),
            "business_days": business_days_between(s["sold_date"], report_date),
        }
        if i in used_sales:
            number, tier = used_sales[i]
            m = {**row, "project_number": number, "match": tier}
            if _sale_link_tied(sales, by_number.get(number), tier):
                m["ambiguous"] = True
            matched.append(m)
        elif row["business_days"] >= min_business_days:
            row["possible_project"] = _possible_project(s, projects, used_projects)
            missing.append(row)
        else:
            waiting.append(row)
    missing.sort(key=lambda r: (r["sold_date"], r["contact_id"]))
    waiting.sort(key=lambda r: (r["sold_date"], r["contact_id"]))
    tiers: dict[str, int] = {}
    possible = sum(1 for m in missing if m.get("possible_project"))
    for m in matched:
        tiers[m["match"]] = tiers.get(m["match"], 0) + 1
    return {
        "window_start": start,
        "window_end": report_date,
        "min_business_days": min_business_days,
        "lookback_days": lookback_days,
        "checked": len(in_window),
        "matched": len(matched),
        "match_tiers": tiers,
        "missing": missing,
        "missing_with_possible_row": possible,
        "waiting": waiting,
        "matched_rows": matched,
    }


# --------------------------------------------- retention vs GHL (pure part)
# The reads live in momentum_pipeline_ingest.retention_check; everything here
# works on plain dicts so it can be tested without Firestore.

def is_retention(p: dict[str, Any]) -> bool:
    return _text(p.get("ops_step")).lower() == RETENTION_OPS_STEP.lower()


# One-letter typo candidates for the lastName query. Substitutions only
# between letters that are easy to confuse (n/m look alike; the vowel pairs are
# common misspellings). Fetching a candidate never makes it a match: it still
# has to pass match_tier (compatible first name, last name 75%+ alike, sale
# dates within 7 days). name_only needs the exact last name.
_CONFUSABLE = {
    "n": "m", "m": "n",
    "i": "ey", "e": "ia", "a": "eo", "o": "au", "u": "o", "y": "i",
}
TYPO_MIN_LEN = 4
TYPO_MAX_VARIANTS = 30  # Title-case typo spellings per name, on top of the exact spellings


def _typo_candidates(base: str) -> list[str]:
    """Lowercase one-edit spellings of base (letters only): confusable-letter
    substitutions, adjacent transpositions, single-letter deletions. Capped."""
    if len(base) < TYPO_MIN_LEN or not base.isalpha():
        return []
    out: list[str] = []
    for i, ch in enumerate(base):
        for sub in _CONFUSABLE.get(ch, ""):
            out.append(base[:i] + sub + base[i + 1 :])
    for i in range(len(base) - 1):
        if base[i] != base[i + 1]:
            out.append(base[:i] + base[i + 1] + base[i] + base[i + 2 :])
    for i in range(len(base)):
        out.append(base[:i] + base[i + 1 :])
    seen: list[str] = []
    for v in out:
        if v != base and v not in seen:
            seen.append(v)
    return seen[:TYPO_MAX_VARIANTS]


def last_name_variants(customer: Any) -> list[str]:
    """Spellings of the report's last name to query ghl_contacts_v2.lastName.

    Firestore 'in' is exact and case-sensitive, so this lists: case variants of
    the report spelling, of its hyphen parts and of the apostrophe-free form
    (O'Connor -> Oconnor / OConnor), plus up to TYPO_MAX_VARIANTS Title-case
    one-letter typo spellings of the apostrophe-free name (Dzimian -> Dzimiam).
    At most ~5 per exact spelling + 30, so a project adds well under 50 values.
    """
    text = _text(customer, 200)
    if "," in text:
        toks = text.partition(",")[0].split()
        raw = toks[-1] if toks else ""
    else:
        toks = [t for t in text.split() if t.lower().strip(".") not in _SUFFIX]
        raw = toks[-1] if len(toks) >= 2 else ""
    if not raw:
        return []
    bare = re.sub(r"['’`]", "", raw)
    parts = [raw] + ([bare] if bare != raw else []) + ([x for x in bare.split("-") if x] if "-" in bare else [])
    # Multi-word last names ("Maria De La Cruz"): GHL may hold the whole tail
    # ("De La Cruz") or the last two words ("La Cruz") as lastName.
    tails: list[str] = []
    if "," in text:
        last_toks = toks
    else:
        last_toks = toks[1:]
    if len(last_toks) >= 2:
        for tail in (" ".join(last_toks), " ".join(last_toks[-2:])):
            if tail not in tails:
                tails.append(tail)
    out: list[str] = []
    for part in parts + tails:
        for v in (part, part.title(), part.lower(), part.upper(), part[:1].upper() + part[1:].lower(), *_mc_variants(part)):
            if v and v not in out:
                out.append(v)
    for typo in _typo_candidates(bare.lower()):
        v = typo[:1].upper() + typo[1:]
        if v not in out:
            out.append(v)
    return out[:LAST_NAME_MAX_VARIANTS]


LAST_NAME_MAX_VARIANTS = 45  # per project; exact/case spellings come first, typo spellings last


def _mc_variants(part: str) -> list[str]:
    """MCDONALD / mcdonald -> McDonald; MACDONALD -> MacDonald (same prefix only)."""
    low = part.lower()
    if not low.isalpha():
        return []
    if low.startswith("mac") and len(low) >= 6:
        return ["Mac" + low[3:].title()]
    if low.startswith("mc") and len(low) >= 5:
        return ["Mc" + low[2:].title()]
    return []


def best_contact_match(project: dict[str, Any], contacts: Iterable[dict[str, Any]]) -> tuple[str, str, bool] | None:
    """(contact_id, tier, ambiguous) for a report row, or None.

    contacts: {"id", "customer", "sold_date"}. Uses match_tier (name + sale
    date). A contact with no Sold Date (never sold, e.g. still open) can match
    on a compatible first name + same last name as tier "name_only".
    ambiguous = more than one contact ties at the best tier.
    """
    pf, pl = name_key(project.get("customer"))
    scored = []
    for c in contacts:
        cid = c.get("id")
        if not cid:
            continue
        tier = match_tier({"customer": c.get("customer"), "sold_date": c.get("sold_date")}, project)
        if not tier and not c.get("sold_date"):
            cf, cl = name_key(c.get("customer"))
            if cl and cl == pl and first_names_compatible(cf, pf):
                tier = "name_only"
        if tier:
            scored.append((_TIER_RANK.get(tier, 9), str(cid), tier))
    if not scored:
        return None
    scored.sort()
    best = scored[0]
    ties = {cid for rank, cid, _t in scored if rank == best[0]}
    return best[1], best[2], len(ties) > 1


def contact_ties_link(project: dict[str, Any], contacts: Iterable[dict[str, Any]], linked_id: Any, tier: str) -> bool:
    """True when a contact other than linked_id could be the project's
    customer at the link's tier or better.

    contacts: {"id", "customer", "sold_date"} (as retention_check builds them
    from ghl_contacts_v2). Another contact ties when match_tier gives the
    link's tier or better, or when it has no Sold Date and the same last name
    + a compatible first name (the name_only rule best_contact_match uses).
    Ids are compared as strings.
    """
    rank = _TIER_RANK.get(_text(tier, 40), 9)
    linked = str(linked_id or "")
    pf, pl = name_key(project.get("customer"))
    for c in contacts:
        cid = str(c.get("id") or "")
        if not cid or cid == linked:
            continue
        t = match_tier({"customer": c.get("customer"), "sold_date": c.get("sold_date")}, project)
        if t and _TIER_RANK[t] <= rank:
            return True
        if not c.get("sold_date"):
            cf, cl = name_key(c.get("customer"))
            if cl and cl == pl and first_names_compatible(cf, pf):
                return True
    return False


def _one_edit_same_length(a: str, b: str) -> bool:
    """Same length, one substitution or one adjacent transposition."""
    if not a or len(a) != len(b) or a == b:
        return False
    diff = [i for i in range(len(a)) if a[i] != b[i]]
    if len(diff) == 1:
        return True
    return len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]


def strict_spelling_match(customer_a: Any, date_a: Any, customer_b: Any, date_b: Any) -> bool:
    """Identical first name (name_key), last names of the same length that
    differ by one substitution or transposition (Dzimian/Dzimiam), and dates
    within RETENTION_STRICT_SPELLING_DAYS."""
    af, al = name_key(customer_a)
    bf, bl = name_key(customer_b)
    if not af or af != bf or not _one_edit_same_length(al, bl):
        return False
    if not date_a or not date_b:
        return False
    gap = _days(str(date_a), str(date_b))
    return gap is not None and abs(gap) <= RETENTION_STRICT_SPELLING_DAYS


def link_reliable(
    tier: Any,
    ambiguous: bool,
    project: dict[str, Any] | None = None,
    other_customer: Any = None,
    other_date: Any = None,
) -> bool:
    """May a Sale Cancelled stage on this link clear the Retention flag?

    Reliable: tier "exact" and not ambiguous, or tier "spelling" that is also a
    strict_spelling_match (needs the GHL-side name and date). Everything else
    (nickname, household, other spelling, name_only, ambiguous) is not.
    """
    tier = _text(tier, 40)
    if ambiguous or not tier:
        return False
    if tier == "exact":
        return True
    if tier == "spelling" and project is not None and other_customer:
        return strict_spelling_match(project.get("customer"), project.get("sale_date"), other_customer, other_date)
    return False


def _link_is_reliable(link: dict[str, Any]) -> bool:
    """Links stored without "reliable" count only as an unambiguous exact tier."""
    if "reliable" in link:
        return bool(link.get("reliable"))
    return _text(link.get("match"), 60) in ("exact", "sale:exact")


def _opp_deleted(opp: dict[str, Any]) -> bool:
    return bool(opp.get("deleted")) or _text(opp.get("status")).lower() == "deleted"


def classify_retention_stage(
    opps: Iterable[dict[str, Any]],
    stage_names: dict[str, str],
    sold_ids: Iterable[str],
    cancelled_ids: Iterable[str],
) -> tuple[str, list[str], bool]:
    """(ghl_stage label, all live stage labels, flag) for one contact's opps.

    flag is False only when the contact has a Sale Cancelled opportunity and
    no Sold one. Deleted opportunities are ignored.
    """
    sold, cancelled = set(sold_ids), set(cancelled_ids)
    labels: list[str] = []
    for o in opps:
        if _opp_deleted(o):
            continue
        sid = _text(o.get("pipelineStageId"), 80)
        if sid in cancelled:
            label = "Sale Cancelled"
        elif sid in sold:
            label = "Sold"
        else:
            label = stage_names.get(sid) or _text(o.get("stageName"), 80) or sid or "unknown stage"
        if label not in labels:
            labels.append(label)
    if not labels:
        return "no opportunity", [], True
    if "Sold" in labels:
        primary = "Sold"
    elif "Sale Cancelled" in labels:
        primary = "Sale Cancelled"
    else:
        primary = " + ".join(labels)
    return primary, labels, primary != "Sale Cancelled"


def build_retention_check(
    projects: Iterable[dict[str, Any]],
    links: dict[str, dict[str, Any]],
    opps_by_contact: dict[str, list[dict[str, Any]]],
    stage_names: dict[str, str],
    sold_ids: Iterable[str],
    cancelled_ids: Iterable[str],
    *,
    checked_at: str = "",
) -> dict[str, Any]:
    """One row per Retention project. No phone, email or address."""
    rows = []
    seen: set[str] = set()
    for p in projects:
        number = p.get("project_number", "")
        if not is_retention(p) or number in seen:
            continue
        seen.add(number)
        link = links.get(number) or {}
        cid = link.get("contact_id") or None
        unconfirmed = False
        if cid:
            stage, stages, flag = classify_retention_stage(opps_by_contact.get(cid) or [], stage_names, sold_ids, cancelled_ids)
            unconfirmed = not _link_is_reliable(link)
            if unconfirmed:
                # A possibly-wrong person's Sale Cancelled never clears the row.
                flag = True
        else:
            stage, stages, flag = "not found", [], True
        row = {
            "project_number": number,
            "customer": p.get("customer", ""),
            "sale_date": p.get("sale_date"),
            "contact_id": cid,
            "match": link.get("match") or None,
            "uncertain": bool(link.get("uncertain")) or unconfirmed,
            "unconfirmed": unconfirmed,
            "ghl_stage": stage,
            "ghl_stages": stages,
            "flag": flag,
        }
        if unconfirmed:
            row["note"] = RETENTION_UNCONFIRMED_NOTE
        rows.append(row)
    rows.sort(key=lambda r: (not r["flag"], r["project_number"]))
    return {
        "checked_at": checked_at,
        "total": len(rows),
        "flagged": sum(1 for r in rows if r["flag"]),
        "unconfirmed": sum(1 for r in rows if r["unconfirmed"]),
        "rows": rows,
    }


# ------------------------------------------------------------- the view

def days_since_design_complete(design_complete: Any, report_date: Any) -> int | None:
    """Calendar days from the Design Complete date to the report date.

    None when either date is blank or unparseable. Never raises: a bad cell
    must not break the page. A future date gives a negative number."""
    start = _day(design_complete)
    end = _day(report_date)
    if not start or not end:
        return None
    try:
        return (date.fromisoformat(end) - date.fromisoformat(start)).days
    except ValueError:
        return None


def design_complete_aging(days_since: int | None) -> str:
    """"yellow" / "red" / "" for a stip row from days_since_design_complete.

    More than 21 days red, more than 7 yellow; None or <= 7 (including
    a future date) uncolored. Independent of the project's ops step."""
    if days_since is None:
        return ""
    if days_since > DESIGN_AGING_RED_AFTER_DAYS:
        return "red"
    if days_since > DESIGN_AGING_YELLOW_AFTER_DAYS:
        return "yellow"
    return ""


def filter_missing_sales(stored: dict[str, Any]) -> dict[str, Any]:
    """The stored missing_sales block minus MISSING_SALES_DASHBOARD_EXCLUSIONS.

    Returns a new dict; the stored snapshot is not changed or rewritten.
    """
    out = {k: v for k, v in stored.items() if k != "matched_rows"}
    rows = stored.get("missing") or []
    kept = [m for m in rows if m.get("contact_id") not in MISSING_SALES_DASHBOARD_EXCLUSIONS]
    out["missing"] = kept
    if "missing_with_possible_row" in stored:
        out["missing_with_possible_row"] = sum(1 for m in kept if m.get("possible_project"))
    out["excluded"] = len(rows) - len(kept)
    return out


def retention_view(block: Any) -> dict[str, Any]:
    """Snapshots from before the check have no block: say "not available"."""
    if not isinstance(block, dict) or not isinstance(block.get("rows"), list):
        out: dict[str, Any] = {"available": False}
        if isinstance(block, dict) and block.get("error"):
            out["error"] = _text(block["error"], 120)
        return out
    rows = [_retention_view_row(r) for r in block["rows"] if isinstance(r, dict)]
    return {
        "available": True,
        "checked_at": block.get("checked_at", ""),
        "total": len(rows),
        "flagged": sum(1 for r in rows if r.get("flag")),
        "uncertain": sum(1 for r in rows if r.get("uncertain")),
        "unconfirmed": sum(1 for r in rows if r.get("unconfirmed")),
        "rows": rows,
    }


def _retention_view_row(r: dict[str, Any]) -> dict[str, Any]:
    """Copy of a stored row for the page. An unconfirmed link is always red
    with the check badge; the note rides in the GHL stage and match text,
    which the page renders through esc(). ghl_stage_found keeps the raw stage."""
    out = dict(r)
    if r.get("unconfirmed") and r.get("contact_id"):
        note = _text(r.get("note") or RETENTION_UNCONFIRMED_NOTE, 160)
        stage = _text(r.get("ghl_stage"), 120)
        out["flag"] = True
        out["uncertain"] = True
        out["note"] = note
        out["ghl_stage_found"] = r.get("ghl_stage")
        out["ghl_stage"] = stage + " (" + note + ")"
        out["match"] = (_text(r.get("match"), 60) or "match") + " - " + note
    return out


def _median(values: list[int]) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    return float(vals[mid]) if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2


def build_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Everything the page draws, from one stored snapshot. No reads."""
    report_date = snapshot.get("report_date") or ""
    projects = snapshot.get("projects") or []
    stage_map: dict[tuple[str, str], dict[str, Any]] = {}
    for p in projects:
        key = (p.get("section", ""), p.get("ops_step", ""))
        row = stage_map.setdefault(key, {"section": key[0], "stage": key[1], "count": 0, "_sale": [], "_stage": [], "_idle": []})
        row["count"] += 1
        row["_sale"].append(_days(p.get("sale_date"), report_date))
        row["_stage"].append(_days(p.get("stage_since"), report_date))
        row["_idle"].append(_days(last_milestone(p, report_date), report_date))
    order = {name: i for i, name in enumerate(SECTION_ORDER)}
    summary_order = {(r["section"], r["stage"]): i for i, r in enumerate(snapshot.get("summary_stages") or [])}
    stages = []
    for key, row in sorted(stage_map.items(), key=lambda kv: (order.get(kv[0][0], 99), summary_order.get(kv[0], 999), kv[0][1])):
        stages.append({
            "section": row["section"],
            "stage": row["stage"],
            "count": row["count"],
            "median_days_since_sale": _median(row["_sale"]),
            "median_days_in_stage": _median(row["_stage"]),
            "max_days_in_stage": max([v for v in row["_stage"] if v is not None], default=None),
            "median_days_since_milestone": _median(row["_idle"]),
        })
    active = [p for p in projects if p.get("section") not in INACTIVE_SECTIONS]
    by_number = {p.get("project_number"): p for p in projects}
    stips = []
    for s in snapshot.get("stips") or []:
        proj = by_number.get(s.get("project_number")) or {}
        in_stage = _days(proj.get("stage_since"), report_date)
        design_complete = proj.get("design_complete") or None
        since_design = days_since_design_complete(design_complete, report_date)
        stips.append({
            **s,
            "sale_date": s.get("sale_date") or proj.get("sale_date"),
            "days_open": _days(s.get("reported_at"), report_date),
            "stage_since": proj.get("stage_since"),
            "stage_since_basis": proj.get("stage_since_basis", ""),
            "days_in_stage": in_stage,
            "design_complete": design_complete,
            "days_since_design_complete": since_design,
            "aging": design_complete_aging(since_design),
        })
    overdue = sa_photo_overdue(projects, report_date)
    stip_types: dict[str, int] = {}
    for s in stips:
        for t in s.get("active_stips") or []:
            stip_types[t] = stip_types.get(t, 0) + 1
    missing_view = filter_missing_sales(snapshot.get("missing_sales") or {})
    missing = missing_view.get("missing") or []
    retention = retention_view(snapshot.get("retention_check"))
    list_rows = []
    for p in sorted(projects, key=lambda p: (order.get(p.get("section", ""), 99), p.get("sale_date") or "")):
        list_rows.append({
            **_row_ids(p),
            "section": p.get("section", ""),
            "ops_step": p.get("ops_step", ""),
            "sub_status": p.get("sub_status", ""),
            "financing": p.get("financing", ""),
            "system_kw": p.get("system_kw"),
            "days_since_sale": _days(p.get("sale_date"), report_date),
            "days_in_stage": _days(p.get("stage_since"), report_date),
            "stage_since_basis": p.get("stage_since_basis", ""),
        })
    return {
        "report_date": report_date,
        "tpp_group": snapshot.get("tpp_group", ""),
        "ingested_at": snapshot.get("ingested_at", ""),
        "kpis": {
            "total_projects": len(projects),
            "active_projects": len(active),
            "projects_with_stips": len(stips),
            "ops_stop_stips": sum(1 for s in stips if s.get("ops_stop")),
            "sa_photos_overdue": len(overdue),
            "missing_sales": len(missing),
            "retention_flagged": retention.get("flagged"),
            "retention": sum(1 for p in projects if p.get("section") == "Retention / Cancelled"),
            "energized": sum(1 for p in projects if p.get("section") == "System Energized"),
        },
        "stages": stages,
        "stips": stips,
        "stip_types": sorted(({"type": k, "count": v} for k, v in stip_types.items()), key=lambda r: (-r["count"], r["type"])),
        "sa_photo_overdue": overdue,
        "missing_sales": missing_view,
        "retention_check": retention,
        "milestones": snapshot.get("milestones") or [],
        "report_week": snapshot.get("report_week", ""),
        "cycle_times": snapshot.get("cycle_times") or {},
        "projects": list_rows,
    }
