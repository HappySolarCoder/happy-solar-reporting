# -*- coding: utf-8 -*-
"""Declarative mirror spec for the analyst database.

PLAN.md §3 is the source of truth. SAFE copies the document.
MIRROR copies an allowlist (or everything except an explicit drop list).
BLOCK is not copied. A collection that is not listed here is block,
and the job logs ``unclassified: <name>``.

Staff names stay. Homeowner and applicant identity does not.
Phone and email hashes are not kept. Stable system ids
(contactId, opportunity id, Raydar lead id, Monday item id) stay.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

CLASS_SAFE = "safe"
CLASS_MIRROR = "mirror"
CLASS_BLOCK = "block"

# customFields allowlist (contacts + opportunities). New ids stay dropped
# until someone adds them here.
CUSTOM_FIELD_ALLOWLIST: dict[str, str] = {
    "P9oBjgbZjJdeE0OkBj9T": "Date Sold",
    "hd5QqHEOVSsPom5bJ32P": "Lead Gen Source",
    "gVtRxWERJePrCsVWL8Od": "Lead Gen Method",
    "qONu0oPd1gCmKl9KvFWI": "Sale Type",
    "Eq4NLTSkJ56KTxbxypuE": "Setter Last Name",
    "Xhy6k4xfHRJ6s5IbfA5x": "Setter Name",
    "HWfjOp8MvE6soxBAL75f": "Sweeper/Rehash Last Name",
    "6QmaNZha745jNHnh3U86": "Scheduling Manager",
    "1v7xRbobwXIMmVmJiQoh": "Region Manager",
    "PeoSkp62uiAMldTrFmqu": "Internal Team Member",
    "W5JAQtruSvPPlOJpSlNT": "Sales Market",
    "IgFnPgkBnDFTrRC0SKzR": "Select Office",
    "MVpb9cXvTFTdUVjqybQl": "System Size (kW)",
    "8tycN7tqUjeAaqgLpJBG": "Sale PPW",
    "hEXThDFIgA9BhtrWQgxQ": "Sold PPW",
    "noxwi6BMCXhljV1JUGN1": "Redline",
    "t8xKL4iwQTQqqR75EcPb": "Adder Estimates",
    "3YNTohNGBVqcjIcSzDfJ": "Rebate",
    "3ll0GZxmBlol5NnJEN3Y": "Monthly Electric Bill",
    "gaUfeEjWzA0jOmyuIUKg": "Finance Product",
    "JbTL2wtTiUUZ5wPZswDn": "Installer",
    "WAmKZjrqKH3O8aqMQOll": "Battery",
    "uBHuLhTiJTZrvUeqd5mx": "Product/s to Sell",
    "7hFAZVboc7tCIrkk0Yn6": "Rehashed?",
    "uO6SaKUtjslY6Sj4jhwg": "3PL Source",
    "ES4R3zuhOkYlO3J6Rqtf": "Empower Plus?",
    "btVDhuTeuuikdjnGwnty": "Empower+",
    "SABlgaMxNfpDxDeLBwJD": "Discussed Empower+?",
    "qB7rjZU70B1K4f1uvUOz": "Empower Tier",
    "XjggiTCTlHa4ru4LPBO8": "Empower Estimated Band",
    "yaVrihjxyQcymTxC9GNS": "Empower Status",
    "kBQoYYeOL9HTOVtvz3x8": "Status of Submission",
    "7FuxSjtJKYvTynTQdmPu": "Submission Date",
    "AtZ3ULESU104Oyzmb1jm": "Disqualified Reason",
    "yev26bCCQEyADDKCdbQr": "existing solar",
    "zCfG4JWkldjxr4aGDEIZ": "community solar",
    "knMsfozlSxm8RJGc7AqV": "ESCO",
    "ZCm3R5P0lVAhdVzd2eme": "Call Count",
    "NQZ3UfZYJpb9g6K9htxe": "Post Sale Survey",
    "rIETjIYzbxcQLpc5HBn3": "consultant rating",
    "t3COW47IIxxP2GOZRdtT": "Survey Booked",
    "i0Ab4sZBAGmNh7zAqdK9": "Pre-Screening Completed",
}
CUSTOM_FIELD_IDS = frozenset(CUSTOM_FIELD_ALLOWLIST)
CUSTOM_FIELD_VALUE_KEYS = (
    "id",
    "value",
    "fieldValue",
    "fieldValueString",
    "fieldValueNumber",
    "fieldValueDate",
    "fieldValueArray",
    "fieldValueBoolean",
)

ATTRIBUTION_KEYS = (
    "utmSource",
    "utmMedium",
    "utmCampaign",
    "utmContent",
    "utmTerm",
    "medium",
    "sessionSource",
    "isFirst",
    "isLast",
)

MONDAY_COLUMN_TYPES = frozenset(
    {"status", "date", "numbers", "dropdown", "people", "checkbox", "timeline"}
)

# Numeric system ids can look like a US phone. The value scan skips the
# phone pattern on these field names only. Emails are still rejected.
PII_EXEMPT_FIELDS = frozenset(
    {
        "id",
        "callid",
        "contactId",
        "dealId",
        "userId",
        "powerListId",
        "boardId",
        "workspaceId",
        "raydarDocId",
        "setterId",
        "leadId",
        "submissionId",
        "conversationId",
        "locationId",
        "pipelineId",
        "pipelineStageId",
        "pipelineStageUId",
        "lostReasonId",
        "assignedTo",
        "claimedBy",
        "ownerId",
        "assignedUserId",
        "utm_id",
        "itemId",
        "groupId",
        "creatorId",
        "messageId",
        "agentId",
        "agent",
        "by",
        "stageId",
        "fromStageId",
        "toStageId",
        "lastEventId",
        "draftId",
        "projectId",
        "crossrefProjectId",
        "eventKey",
        "boardIds",
        "project",
        "settings_str",
        "responseId",
        "opportunityId",
        "uid",
    }
)

# Doc ids: an email, or a bare/underscore-delimited 10-digit US phone, means
# the source keyed the document by PII. Those documents are not mirrored.
DOC_ID_PII_RE = re.compile(r"@|(?:^|[_:])\+?1?\d{10}(?:$|[_:])")
# Monday item ids are 10-11 digit integers, not phones.
NUMERIC_ID_COLLECTIONS = frozenset(
    {"monday_projects_v1", "monday_hold_cancelled_call_tracker_v1", "monday_boards_v1"}
)
# Monday columns of an allowed type whose title marks them as identifying.
MONDAY_EXCLUDED_TITLE_RE = re.compile(r"meter|account|phone|e-?mail|address|zip|ssn|utility", re.I)


def doc_id_has_pii(collection: str, doc_id: str) -> bool:
    if collection in NUMERIC_ID_COLLECTIONS:
        return bool(EMAIL_RE.search(str(doc_id)))
    return bool(DOC_ID_PII_RE.search(str(doc_id)))

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
PHONE_RE = re.compile(r"(?<!\d)(\+?1[-. ]?)?\(?\d{3}\)?[-. ]?\d{3}[-. ]?\d{4}(?!\d)")

_GEOHASH_ALPHABET = "0123456789bcdefghjkmnpqrstuvwxyz"


def _fold(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def sensitive_key(key: str) -> bool:
    """True for homeowner/applicant identity keys. Staff name fields are not included.

    ``emailStatus`` is a delivery flag on calculator leads, not an address.
    """
    fold = _fold(key)
    if not fold or fold == "emailstatus":
        return False
    if fold in {"lat", "lng", "zip", "ssn", "dob", "note", "notes"}:
        return True
    if fold.startswith("knockgps"):
        return True
    needles = (
        "email",
        "phone",
        "mobile",
        "street",
        "postal",
        "zipcode",
        "latitude",
        "longitude",
        "recording",
        "rawdata",
        "payload",
        "dateofbirth",
        "homeaddress",
        "fromnumber",
        "tonumber",
        "phonenumber",
        "businessnumber",
        "profilephoto",
        "callmeta",
        "password",
        "secret",
        "credential",
        "apikey",
    )
    if "notes" in fold:
        return True
    return any(needle in fold for needle in needles)


def nested_sensitive_key(key: str) -> bool:
    """Keys removed inside kept objects. Bare ``name`` stays so staff labels survive."""
    return sensitive_key(key)


def _spec(
    cls: str,
    *,
    watermark: tuple[str, str] | None = None,
    keep: tuple[str, ...] | list[str] | None = None,
    drop: tuple[str, ...] | list[str] = (),
    drop_prefix: tuple[str, ...] | list[str] = (),
    drop_suffix: tuple[str, ...] | list[str] = (),
    transform=None,
    reconcile: str = "monthly",
) -> dict[str, Any]:
    return {
        "class": cls,
        "watermark": watermark,
        "keep": None if keep is None else tuple(keep),
        "drop": tuple(drop),
        "drop_prefix": tuple(drop_prefix),
        "drop_suffix": tuple(drop_suffix),
        "transform": transform,
        "reconcile": reconcile,
    }


def dropped_key(entry: dict[str, Any], key: str) -> bool:
    """True when a top-level key must not appear on a MIRROR document.

    Explicit drops win over a keep list. A closed keep list then rejects
    every other key. Drop-style collections (keep is None) also reject
    sensitive key names such as email and phone.
    """
    text = str(key)
    if text in (entry.get("drop") or ()):
        return True
    for prefix in entry.get("drop_prefix") or ():
        if text.startswith(prefix):
            return True
    for suffix in entry.get("drop_suffix") or ():
        if text.endswith(suffix):
            return True
    keep = entry.get("keep")
    if keep is not None:
        return text not in keep
    return sensitive_key(text)


def geohash_encode(lat: float, lng: float, precision: int = 5) -> str:
    """Geohash. Precision 5 is about 5 km, used as raydar ``geo_cell``."""
    if precision < 1:
        raise ValueError("precision")
    lat_range = [-90.0, 90.0]
    lng_range = [-180.0, 180.0]
    bits = (16, 8, 4, 2, 1)
    chars: list[str] = []
    bit = 0
    ch = 0
    even = True
    while len(chars) < precision:
        if even:
            mid = (lng_range[0] + lng_range[1]) / 2
            if lng >= mid:
                ch |= bits[bit]
                lng_range[0] = mid
            else:
                lng_range[1] = mid
        else:
            mid = (lat_range[0] + lat_range[1]) / 2
            if lat >= mid:
                ch |= bits[bit]
                lat_range[0] = mid
            else:
                lat_range[1] = mid
        even = not even
        if bit < 4:
            bit += 1
        else:
            chars.append(_GEOHASH_ALPHABET[ch])
            bit = 0
            ch = 0
    return "".join(chars)


def geo_cell(lat: Any, lng: Any) -> str | None:
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0):
        return None
    return geohash_encode(lat_f, lng_f, 5)


def slim_attribution(value: Any) -> Any:
    """Keep utm fields, medium, sessionSource, and isFirst/isLast."""

    def one(item: dict[str, Any]) -> dict[str, Any]:
        return {key: item[key] for key in ATTRIBUTION_KEYS if key in item}

    if isinstance(value, list):
        return [one(item) for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        return one(value)
    return None


def filter_custom_fields(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        field_id = str(item.get("id") or item.get("fieldId") or "")
        if field_id not in CUSTOM_FIELD_IDS:
            continue
        projected = {key: item[key] for key in CUSTOM_FIELD_VALUE_KEYS if key in item}
        projected["id"] = field_id
        kept.append(projected)
    return kept


def slim_disposition_history(value: Any) -> list[dict[str, Any]]:
    """Raydar history entries become status/at/by.

    Source rows use disposition or dispositionId, timestamp, and userId.
    ``by`` is the staff id. ``at`` is the event time.
    """
    if not isinstance(value, list):
        return []
    slim: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if status in (None, ""):
            status = entry.get("disposition")
        if status in (None, ""):
            status = entry.get("dispositionId")
        at = entry.get("at")
        if at in (None, ""):
            at = entry.get("timestamp")
        who = entry.get("by")
        if who in (None, ""):
            who = entry.get("userId")
        if who in (None, ""):
            who = entry.get("userName")
        item: dict[str, Any] = {}
        if status not in (None, ""):
            item["status"] = status
        if at not in (None, ""):
            item["at"] = at
        if who not in (None, ""):
            item["by"] = who
        slim.append(item)
    return slim


def landing_parts(url: Any) -> dict[str, Any]:
    """Path, utm_id, and click-id flags. The URL itself is not returned."""
    empty = {"landing_path": "", "utm_id": None, "has_fbclid": False, "has_gclid": False}
    text = str(url or "").strip()
    if not text:
        return empty
    try:
        parts = urlsplit(text)
    except Exception:
        return empty
    params = {key.lower(): values for key, values in parse_qs(parts.query).items()}
    utm_values = params.get("utm_id") or []
    utm_id = utm_values[0] if utm_values else None
    if isinstance(utm_id, str) and len(utm_id) > 200:
        utm_id = utm_id[:200]
    return {
        "landing_path": parts.path or "",
        "utm_id": utm_id,
        "has_fbclid": "fbclid" in params,
        "has_gclid": "gclid" in params,
    }


def _column_type(column: Any, types_for_board: dict[str, str]) -> tuple[str, str]:
    if not isinstance(column, dict):
        return "", ""
    column_id = str(column.get("id") or column.get("columnId") or "")
    own = str(column.get("type") or "").strip().lower()
    if str(types_for_board.get(column_id) or "") == "excluded_identifying":
        return "excluded_identifying", column_id
    if own:
        return own, column_id
    return str(types_for_board.get(column_id) or "").strip().lower(), column_id


def _board_types(original: dict[str, Any], ctx: dict[str, Any]) -> dict[str, str]:
    lookup = ctx.get("monday_column_types") or {}
    if not isinstance(lookup, dict):
        return {}
    for key in (original.get("boardId"), original.get("board_id")):
        if key is not None and str(key) in lookup:
            found = lookup[str(key)]
            return found if isinstance(found, dict) else {}
    return {}


def filter_column_values(value: Any, types_for_board: dict[str, str]) -> Any:
    """Keep columns whose type is status, date, numbers, dropdown, people, checkbox, or timeline.

    The raw Monday ``value`` JSON is dropped. It is where email and phone
    columns hide even when the visible text looks safe. Unknown types are dropped.
    """

    def project_column(column: dict[str, Any], column_type: str, column_id: str) -> dict[str, Any]:
        projected = {"id": column_id, "type": column_type}
        if "text" in column:
            projected["text"] = column.get("text")
        return projected

    if isinstance(value, list):
        kept = []
        for column in value:
            column_type, column_id = _column_type(column, types_for_board)
            if column_type not in MONDAY_COLUMN_TYPES:
                continue
            kept.append(project_column(column, column_type, column_id))
        return kept
    if isinstance(value, dict):
        kept_map: dict[str, Any] = {}
        for key, column in value.items():
            if isinstance(column, dict):
                column_type, column_id = _column_type(column, types_for_board)
                column_id = column_id or str(key)
            else:
                column_type = str(types_for_board.get(str(key)) or "").lower()
                column_id = str(key)
                column = {"text": column}
            if column_type not in MONDAY_COLUMN_TYPES:
                continue
            kept_map[str(key)] = project_column(column if isinstance(column, dict) else {}, column_type, column_id)
        return kept_map
    return []


def filter_column_text(value: Any, types_for_board: dict[str, str]) -> Any:
    if not isinstance(value, dict):
        return {}
    kept: dict[str, Any] = {}
    for key, text in value.items():
        column_type = str(types_for_board.get(str(key)) or "").strip().lower()
        if column_type not in MONDAY_COLUMN_TYPES:
            continue
        kept[str(key)] = text
    return kept


def transform_opportunity(original: dict[str, Any], projected: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    if "attributions" in original or "attributions" in projected:
        projected["attributions"] = slim_attribution(original.get("attributions"))
    if "customFields" in original or "customFields" in projected:
        projected["customFields"] = filter_custom_fields(original.get("customFields"))
    return projected


def transform_contact(original: dict[str, Any], projected: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    for key in ("attributionSource", "lastAttributionSource"):
        if key in original or key in projected:
            projected[key] = slim_attribution(original.get(key))
    if "customFields" in original or "customFields" in projected:
        projected["customFields"] = filter_custom_fields(original.get("customFields"))
    return projected


def transform_raydar_lead(original: dict[str, Any], projected: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    if "dispositionHistory" in original or "dispositionHistory" in projected:
        projected["dispositionHistory"] = slim_disposition_history(original.get("dispositionHistory"))
    cell = geo_cell(original.get("lat"), original.get("lng"))
    if cell:
        projected["geo_cell"] = cell
    projected.pop("lat", None)
    projected.pop("lng", None)
    return projected


def clean_monday_text(text: Any) -> Any:
    """People columns can carry staff emails; a mistyped number column can hold a phone.
    Emails are removed from the text and a phone-shaped value is blanked."""
    if not isinstance(text, str):
        return text
    cleaned = EMAIL_RE.sub("", text)
    cleaned = re.sub(r"\s*,\s*(,\s*)+", ", ", cleaned).strip(" ,")
    if PHONE_RE.search(cleaned):
        return None
    return cleaned


def transform_monday_project(original: dict[str, Any], projected: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    types_for_board = _board_types(original, ctx or {})
    if "columnValues" in original or "columnValues" in projected:
        values = filter_column_values(original.get("columnValues"), types_for_board)
        items = values.values() if isinstance(values, dict) else values
        for column in items:
            if isinstance(column, dict) and "text" in column:
                column["text"] = clean_monday_text(column.get("text"))
        projected["columnValues"] = values
    if "columnText" in original or "columnText" in projected:
        texts = filter_column_text(original.get("columnText"), types_for_board)
        projected["columnText"] = {key: clean_monday_text(value) for key, value in texts.items()}
    creator = projected.get("creator")
    if isinstance(creator, dict):
        projected["creator"] = {
            key: clean_monday_text(value) if key == "name" else value
            for key, value in creator.items()
            if not sensitive_key(str(key))
        }
    return projected


def transform_named_fill(original: dict[str, Any], projected: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    parts = landing_parts(original.get("landingPage"))
    projected["landing_path"] = parts["landing_path"]
    if parts["utm_id"]:
        projected["utm_id"] = parts["utm_id"]
    projected["has_fbclid"] = bool(parts["has_fbclid"])
    projected["has_gclid"] = bool(parts["has_gclid"])
    projected.pop("landingPage", None)
    return projected


ENERFLO_RESULT_KEEP = (
    "contactId",
    "contactUpdate",
    "fromStageId",
    "matchScore",
    "ok",
    "opportunityId",
    "opportunityUpdate",
    "pipelineId",
    "reason",
    "responseId",
    "soldStageId",
)
ENERFLO_UPDATE_KEEP = ("financeProduct", "financeProductRaw", "reason", "responseId", "salePpw", "updated")


def transform_enerflo_sync(original: dict[str, Any], projected: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Closed lists inside result; the homeowner match evidence (matchedName/Address/Phone) is dropped."""
    result = projected.get("result")
    if isinstance(result, dict):
        kept = {key: result[key] for key in ENERFLO_RESULT_KEEP if key in result}
        for key in ("contactUpdate", "opportunityUpdate"):
            if isinstance(kept.get(key), dict):
                kept[key] = {k: v for k, v in kept[key].items() if k in ENERFLO_UPDATE_KEEP}
        projected["result"] = kept
    return projected


def transform_web_funnel_daily(original: dict[str, Any], projected: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Drop test-traffic identifiers (test addresses, test emails/phones)."""
    for parent in ("filters", "dropped"):
        block = projected.get(parent)
        if isinstance(block, dict):
            projected[parent] = {
                key: value
                for key, value in block.items()
                if not str(key).startswith("test_address") and str(key) != "test_traffic"
            }
    return projected


def _strip_value(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return None
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if nested_sensitive_key(str(key)):
                continue
            cleaned[str(key)] = _strip_value(item, depth + 1)
        return cleaned
    if isinstance(value, list):
        return [_strip_value(item, depth + 1) for item in value]
    return value


def mirror_doc(entry: dict[str, Any], original: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    """Project one source document. Does not add ``_mirrored_at``."""
    ctx = ctx or {}
    if not isinstance(original, dict):
        return {}
    if entry.get("class") == CLASS_BLOCK:
        return {}
    if entry.get("class") == CLASS_SAFE:
        projected = dict(original)
        projected.pop("_mirrored_at", None)
        return projected
    projected = {}
    for key, value in original.items():
        if key == "_mirrored_at" or dropped_key(entry, str(key)):
            continue
        projected[str(key)] = value
    transform = entry.get("transform")
    if transform is not None:
        projected = transform(original, projected, ctx) or {}
        projected = {
            str(key): value
            for key, value in projected.items()
            if str(key) != "_mirrored_at" and not dropped_key(entry, str(key))
        }
    return _strip_value(projected)


def _walk_values(value: Any, path: str, found: list[str]) -> None:
    if isinstance(value, str):
        parts = [part for part in path.split(".") if part and not part.isdigit()] if path else []
        field = parts[-1] if parts else ""
        if EMAIL_RE.search(value):
            found.append(path or field or "value")
            return
        if field not in PII_EXEMPT_FIELDS and PHONE_RE.search(value):
            found.append(path or field or "value")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}" if path else str(key)
            _walk_values(item, child, found)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            child = f"{path}.{index}" if path else str(index)
            _walk_values(item, child, found)


def find_violations(entry: dict[str, Any], doc: dict[str, Any]) -> list[str]:
    """Allowlist keys for MIRROR docs, then email and US-phone strings.

    Returns field names or paths only. Callers log those, never the values.
    """
    if not isinstance(doc, dict):
        return ["value"]
    found: list[str] = []
    if entry.get("class") == CLASS_MIRROR:
        for key in doc:
            if dropped_key(entry, str(key)):
                found.append(str(key))
    if found:
        return found
    _walk_values(doc, "", found)
    return found


# Watermarks verified 2026-12-09. kixie_calls, monday_projects_v1, and the
# rehash collections had 0 changes in 7 days; the job reports the Python
# type of one sample value so a format mismatch is visible.
ISO = "iso_string"
TS = "timestamp"

CONTACT_KEEP = (
    "id",
    "locationId",
    "dateAdded",
    "dateUpdated",
    "source",
    "tags",
    "type",
    "assignedTo",
    "followers",
    "dnd",
    "state",
    "country",
    "timezone",
    "opportunities",
    "finance_type",
    "ppw_sold",
    "system_size",
    "attributionSource",
    "lastAttributionSource",
    "customFields",
)
CONTACT_DROP = (
    "firstName",
    "lastName",
    "contactName",
    "email",
    "additionalEmails",
    "validEmail",
    "phone",
    "additionalPhones",
    "phoneLabel",
    "address",
    "city",
    "postalCode",
    "dateOfBirth",
    "businessName",
    "companyName",
    "businessId",
    "website",
    "dndSettings",
    "inboundDndSettings",
    "searchAfter",
    "lastActivity",
)

OPP_DROP = ("name", "contact", "relations")

RAYDAR_LEAD_KEEP = (
    "id",
    "raydarDocId",
    "status",
    "disposition",
    "dispositionedAt",
    "dispositionHistory",
    "assignedTo",
    "assignedAt",
    "claimedBy",
    "claimedAt",
    "setterId",
    "createdAt",
    "syncedAt",
    "source",
    "state",
    "estimatedBill",
    "objectionType",
    "objectionRecordedAt",
    "objectionRecordedBy",
    "goBackScheduledDate",
    "goBackScheduledTime",
    "goBackScheduledBy",
    "gpsVerified",
    "gpsUnverifiedReason",
    "gpsDistanceM",
    "knockDistanceFromAddress",
    "solarTestedAt",
    "geo_cell",
)
RAYDAR_LEAD_DROP = (
    "name",
    "homeowner",
    "phone",
    "email",
    "address",
    "city",
    "zip",
    "lat",
    "lng",
    "notes",
    "goBackNotes",
    "objectionNotes",
)

KIXIE_KEEP = (
    "id",
    "callid",
    "contactId",
    "dealId",
    "agent",
    "agentName",
    "userId",
    "direction",
    "callStatus",
    "disposition",
    "outcome",
    "duration",
    "durationFormatted",
    "callDate",
    "callEndDate",
    "receivedAt",
    "updatedAt",
    "powerListId",
    "hookEvent",
)
KIXIE_DROP = (
    "customerNumber",
    "phoneNumber",
    "fromNumber",
    "toNumber",
    "businessNumber",
    "email",
    "fname",
    "lname",
    "recordingUrl",
    "rawData",
    "powerlistContactDetails",
    "customFields",
    "externalid",
)

MONDAY_PROJECT_KEEP = (
    "id",
    "boardId",
    "boardName",
    "group",
    "state",
    "createdAt",
    "updatedAt",
    "syncedAt",
    "workspaceId",
    "workspaceName",
    "creator",
    "source",
    "columnValues",
    "columnText",
)
MONDAY_PROJECT_DROP = ("name", "latestUpdate", "url")

NAMED_FILL_KEEP = (
    "leadId",
    "date",
    "received_at",
    "source",
    "experimentVariant",
    "utmSource",
    "utmMedium",
    "utmCampaign",
    "utmTerm",
    "utmContent",
    "hasElectricHeating",
    "hasVehicle",
    "hasHotTub",
    "hasPool",
    "noTallTrees",
    "preferredContactWindow",
    "landing_path",
    "utm_id",
    "has_fbclid",
    "has_gclid",
)
NAMED_FILL_DROP = (
    "name",
    "email",
    "phone",
    "address",
    "billFileName",
    "creditAbove620",
    "creditAbove650",
    "landingPage",
)

GHL_USER_KEEP = (
    "id",
    "name",
    "firstName",
    "lastName",
    "roles",
    "deleted",
    "dateAdded",
    "dateUpdated",
    "syncedAt",
)
GHL_USER_DROP = (
    "email",
    "phone",
    "lcPhone",
    "profilePhoto",
    "permissions",
    "scopes",
    "scopesAssignedToOnly",
    "freshdeskContactId",
    "membershipContactId",
    "lastLoginTime",
)

CALL_LOG_DROP = ("fromNumber", "toNumber", "callMeta")

NEW_SAFE = (
    "meta_ads_insights_daily_v1",
    "meta_ads_entities_v1",
    "meta_ads_sync_v1",
    "indeed_spend_daily_v1",
)

COLLECTIONS: dict[str, dict[str, Any]] = {
    "ghl_opportunities_v2": _spec(
        CLASS_MIRROR,
        watermark=("updatedAt", ISO),
        drop=OPP_DROP,
        transform=transform_opportunity,
        reconcile="daily",
    ),
    "ghl_opportunity_cycles_v1": _spec(
        CLASS_MIRROR,
        watermark=("updatedAt", ISO),
        drop=OPP_DROP,
        transform=transform_opportunity,
        reconcile="monthly",
    ),
    "ghl_contacts_v2": _spec(
        CLASS_MIRROR,
        watermark=("dateUpdated", ISO),
        keep=CONTACT_KEEP,
        drop=CONTACT_DROP,
        drop_suffix=("LowerCase",),
        transform=transform_contact,
        reconcile="daily",
    ),
    "ghl_opportunity_stage_history_v1": _spec(CLASS_SAFE, watermark=("observedAt", TS)),
    "ghl_appointment_events_v2": _spec(CLASS_SAFE, watermark=("dateAdded", ISO)),
    "ghl_call_logs_v1": _spec(
        CLASS_MIRROR,
        watermark=("syncedAt", TS),
        drop=CALL_LOG_DROP,
    ),
    "ghl_selfgen_rebooks_v1": _spec(CLASS_SAFE, watermark=("observedAt", TS)),
    "ghl_empower_stage_events": _spec(CLASS_SAFE),
    "ghl_pipelines_v2": _spec(CLASS_SAFE),
    "ghl_pipelines": _spec(CLASS_SAFE),
    "ghl_custom_fields_v2": _spec(CLASS_SAFE),
    # No reliable syncedAt: small, so it is fully overwritten on every run.
    "ghl_users_v2": _spec(
        CLASS_MIRROR,
        keep=GHL_USER_KEEP,
        drop=GHL_USER_DROP,
    ),
    "ghl_users": _spec(CLASS_SAFE),
    "ghl_contacts": _spec(CLASS_BLOCK),
    "ghl_opportunities": _spec(CLASS_BLOCK),
    "ghl_sync": _spec(CLASS_BLOCK),
    "ghl_sync_v2": _spec(CLASS_BLOCK),
    "manual_opportunity_created_at_overrides_v1": _spec(CLASS_SAFE),
    "notification_events_v1": _spec(CLASS_SAFE, watermark=("updatedAt", TS)),
    "kixie_calls": _spec(
        CLASS_MIRROR,
        watermark=("receivedAt", ISO),
        keep=KIXIE_KEEP,
        drop=KIXIE_DROP,
        reconcile="weekly",
    ),
    "kixie_sms": _spec(CLASS_BLOCK),
    "raydar_leads_v1": _spec(
        CLASS_MIRROR,
        watermark=("syncedAt", ISO),
        keep=RAYDAR_LEAD_KEEP,
        drop=RAYDAR_LEAD_DROP,
        drop_prefix=("knockGps",),
        transform=transform_raydar_lead,
        reconcile="weekly",
    ),
    "raydar_field_knock_events_v1": _spec(CLASS_SAFE, watermark=("syncedAt", ISO)),
    "raydar_users_v1": _spec(
        CLASS_MIRROR,
        watermark=("syncedAt", ISO),
        drop=("email", "homeAddress", "mustChangePassword"),
    ),
    "raydar_dispositions_v1": _spec(CLASS_SAFE),
    "raydar_sync_v1": _spec(CLASS_SAFE),
    "monday_projects_v1": _spec(
        CLASS_MIRROR,
        # syncedAt is a mix of ISO strings and Timestamps; both bounds are queried.
        watermark=("syncedAt", ISO, TS),
        keep=MONDAY_PROJECT_KEEP,
        drop=MONDAY_PROJECT_DROP,
        transform=transform_monday_project,
        reconcile="weekly",
    ),
    "monday_boards_v1": _spec(CLASS_SAFE),
    "monday_config_v1": _spec(CLASS_SAFE),
    "monday_sync_v1": _spec(CLASS_SAFE),
    "monday_hold_cancelled_call_tracker_v1": _spec(
        CLASS_MIRROR,
        drop=("customerName", "phone", "email", "address"),
    ),
    "rehash_call_tracker_v1": _spec(
        CLASS_MIRROR,
        watermark=("updatedAt", TS),
        drop=("contactName", "phone", "notes"),
    ),
    "rehash_call_tracker_events_v1": _spec(
        CLASS_MIRROR,
        watermark=("updatedAt", TS),
        drop=("contactName", "phone", "notes"),
    ),
    "roster_people_v1": _spec(
        CLASS_MIRROR,
        drop=("email", "ghl_email", "email_source", "email_backfilled_at", "notes"),
    ),
    "empower_bump_events_v1": _spec(
        CLASS_MIRROR,
        watermark=("createdAt", TS),
        drop=("name", "town", "householdSize", "assistanceYes"),
    ),
    "empower_bump_opps_v1": _spec(CLASS_SAFE),
    "empower_links": _spec(CLASS_SAFE, watermark=("updated_at", ISO)),
    "nyhep_empower_stage_events": _spec(CLASS_MIRROR, drop=("customer",)),
    "nyhep_empower_portal": _spec(CLASS_BLOCK),
    "nyhep_empower_portal_raw": _spec(CLASS_BLOCK),
    "nyhep_empower_post_commit": _spec(CLASS_BLOCK),
    "nyhep_empower_portal_snapshots": _spec(
        CLASS_MIRROR,
        keep=("total", "open", "closed", "cancelled", "checkedAt", "updatedAt"),
        drop=("projects", "hiddenProjects", "changes", "snapshot"),
    ),
    "enerflo_project_sync_v1": _spec(
        CLASS_MIRROR,
        keep=("createdAt", "eventKey", "mode", "projectId", "result", "resynced", "updatedAt"),
        transform=transform_enerflo_sync,
    ),
    "enerflo_webhook_events_v1": _spec(CLASS_BLOCK),
    "leads": _spec(
        CLASS_MIRROR,
        drop=(
            "first_name",
            "last_name",
            "phone",
            "street",
            "city",
            "appointment_notes",
            "appointment_notes_new",
        ),
    ),
    "sales_list_notes_v1": _spec(CLASS_BLOCK),
    "web_funnel_named_fills_v1": _spec(
        CLASS_MIRROR,
        keep=NAMED_FILL_KEEP,
        drop=NAMED_FILL_DROP,
        transform=transform_named_fill,
    ),
    "web_funnel_calculator_leads_v1": _spec(
        CLASS_MIRROR,
        keep=(
            "leadId",
            "submissionId",
            "kind",
            "createdAt",
            "updatedAt",
            "emailStatus",
            "followUpComplete",
        ),
        drop=("payloadJson", "phoneKey", "emailKey", "dueKey", "emailSentAt", "notifyAfter"),
    ),
    "web_funnel_daily_v1": _spec(
        CLASS_MIRROR,
        keep=(
            "address_complete", "bill_complete", "by_page", "completed_forms", "cta_clicks", "date",
            "dropped", "estimate_submit", "filters", "ga4", "ga4_error", "generated_at", "measurement_id",
            "sessions", "starts", "visits_calculator", "visits_calculator_unit", "visits_total",
            "visits_wny", "wix_form_submits", "ga4_form_submits", "leads_named_fills",
        ),
        transform=transform_web_funnel_daily,
    ),
    "fb_quick_form_processed_v1": _spec(CLASS_SAFE),
    "goals_monthly_v1": _spec(CLASS_SAFE),
    "buffalo_overrides_monthly": _spec(CLASS_SAFE),
    "bot_kpi_cost_week_v1": _spec(CLASS_SAFE),
    "settings_cache_v1": _spec(CLASS_BLOCK),
    "copilot_active": _spec(CLASS_BLOCK),
    "copilot_audit": _spec(CLASS_BLOCK),
    "copilot_conversations": _spec(CLASS_BLOCK),
    "copilot_idempotency": _spec(CLASS_BLOCK),
    "copilot_quota": _spec(CLASS_BLOCK),
    "copilot_revisions": _spec(CLASS_BLOCK),
    "agent_memory_v1": _spec(CLASS_BLOCK),
    "agent_memory_sync_v1": _spec(CLASS_BLOCK),
    "agent_secret_v1": _spec(CLASS_BLOCK),
    "data_glossary_v1": _spec(CLASS_SAFE),
}

for _name in NEW_SAFE:
    COLLECTIONS[_name] = _spec(CLASS_SAFE)
MARKETING_ATTRIBUTION_KEEP = (
    "contactId", "lead_kind", "first_lead_at", "lead_date_et", "channel", "channel_reasons",
    "meta_campaign_id", "meta_adset_id", "meta_ad_id",
    "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "utm_id",
    "has_fbclid", "has_gclid", "landing_path", "source_refs", "opportunityId", "synced_at",
)
MARKETING_ATTRIBUTION_SYNC_KEEP = ("last_run_at", "window_since", "docs_written", "error")

COLLECTIONS["marketing_lead_attribution_v1"] = _spec(CLASS_MIRROR, keep=MARKETING_ATTRIBUTION_KEEP)
COLLECTIONS["marketing_attribution_sync_v1"] = _spec(CLASS_MIRROR, keep=MARKETING_ATTRIBUTION_SYNC_KEEP)

# Recruiting export (fma-recruiting-app /api/cron/warehouse-export). The export already writes only
# these keys; the closed keep lists here are the second lock so a name, email, phone or address
# added to a warehouse doc by mistake is dropped before it reaches the analyst DB.
RECRUITING_KEEP: dict[str, tuple[str, ...]] = {
    "recruiting_applications_v1": (
        "application_id", "candidate_id", "job_id", "job_title", "market", "source", "applied_at",
        "created_at", "updated_at", "zoho_candidate_id", "has_screener", "synced_at",
    ),
    "recruiting_candidates_v1": (
        "candidate_id", "market", "nearest_market", "markets", "source", "sources", "stage",
        "stages_reached", "applied_at", "created_at", "updated_at", "interview_at", "last_contact_at",
        "last_touch_at", "application_count", "fit_tier", "fit_score", "overall_score", "tier",
        "distance_miles", "owner_uid", "zoho_ids", "synced_at",
    ),
    "recruiting_jobs_v1": ("job_id", "zoho_job_id", "title", "market", "city", "active", "updated_at", "synced_at"),
    "recruiting_pipeline_daily_v1": ("date_et", "market", "stage_counts", "applications_new", "stage_changes", "synced_at"),
    "recruiting_warehouse_sync_v1": ("last_run_at", "watermark", "docs_written", "error", "mode"),
}
for _name, _keep in RECRUITING_KEEP.items():
    COLLECTIONS[_name] = _spec(CLASS_MIRROR, keep=_keep)

# marketing_lead_attribution_v1: closed keep list = the brief's field table. Anything
# else (e.g. an accidental name/email) is dropped before it reaches the analyst DB.

# Drop-style MIRROR collections are closed to their 2026-12-09 field inventory.
# A field added at the source later is dropped until someone adds it here.
FROZEN_KEEP: dict[str, tuple[str, ...]] = {
    "ghl_opportunities_v2": (
        "appointmentCycle",
        "appointmentCycleStartedOn",
        "appointmentEventId",
        "appointmentOccurredAt",
        "appointmentOccurredAtBackfilledAt",
        "appointmentOccurredAtSource",
        "appointmentOccurredAtTz",
        "appointmentScheduledAtCanonical",
        "appointmentScheduledAtSource",
        "appointmentStartTime",
        "assignedTo",
        "attributions",
        "contactId",
        "createdAt",
        "createdAtBackfillAppliedAt",
        "createdAtBackfillSourceContactDocId",
        "createdAtBackfillSourceContactId",
        "createdAtBackfilledFromContactDateAdded",
        "customFields",
        "dispositionDate",
        "dispositionDateSource",
        "dispositionSource",
        "dispositionValue",
        "effectiveProbability",
        "followers",
        "forecastDaysSlipped",
        "forecastExpectedCloseDate",
        "forecastOriginalCloseDate",
        "forecastProbability",
        "forecastSlippageCount",
        "id",
        "indexVersion",
        "lastStageChangeAt",
        "lastStatusChangeAt",
        "locationId",
        "lostReasonId",
        "monetaryValue",
        "pipelineId",
        "pipelineStageId",
        "pipelineStageUId",
        "priorCycleAppointmentOccurredAt",
        "priorCycleDispositionDate",
        "priorCycleDispositionValue",
        "rebookCycleStaleDispo",
        "selfGenRebookDate",
        "sort",
        "source",
        "stageTime",
        "status",
        "syncedAt",
        "updatedAt",
    ),
    "ghl_opportunity_cycles_v1": (
        "appointmentEventId",
        "appointmentOccurredAt",
        "appointmentOccurredAtSource",
        "appointmentScheduledAtCanonical",
        "appointmentScheduledAtSource",
        "appointmentStartTime",
        "assignedTo",
        "attributions",
        "contactId",
        "createdAt",
        "customFields",
        "cycleEndedAt",
        "cycleEndedByRebookLogId",
        "cycleEndedOn",
        "cycleNumber",
        "cycleOf",
        "cycleOwnerSource",
        "cycleSchemaVersion",
        "cycleStageSource",
        "dispositionDate",
        "dispositionDateSource",
        "dispositionValue",
        "effectiveProbability",
        "followers",
        "forecastProbability",
        "frozenAt",
        "id",
        "indexVersion",
        "lastStageChangeAt",
        "lastStatusChangeAt",
        "locationId",
        "lostReasonId",
        "monetaryValue",
        "pipelineId",
        "pipelineStageId",
        "pipelineStageUId",
        "seenAtReviveAppointmentEventId",
        "seenAtReviveAppointmentScheduledAtCanonical",
        "seenAtReviveAppointmentStartTime",
        "sort",
        "source",
        "status",
        "updatedAt",
    ),
    "ghl_call_logs_v1": (
        "attempt",
        "connected",
        "contactId",
        "conversationId",
        "direction",
        "durationSeconds",
        "locationId",
        "messageId",
        "messageType",
        "noAnswer",
        "occurredAt",
        "phoenixDay",
        "source",
        "status",
        "syncedAt",
        "userId",
        "userName",
    ),
    "raydar_users_v1": (
        "approvalRequestedAt",
        "approvalStatus",
        "approved",
        "assignedLeadCount",
        "color",
        "createdAt",
        "deleted",
        "deletedAt",
        "deletedBy",
        "dispositionRadiusFeet",
        "features",
        "id",
        "isActive",
        "isTestAccount",
        "lastLogin",
        "name",
        "raydarDocId",
        "requestedRole",
        "role",
        "status",
        "syncedAt",
        "team",
        "territory",
        "testData",
    ),
    "monday_hold_cancelled_call_tracker_v1": (
        "attemptCount",
        "bucket",
        "createdAt",
        "crossrefProjectId",
        "daysInBucket",
        "dealer",
        "lastCalledAt",
        "outcome",
        "projectId",
        "salesRep",
        "source",
        "updatedAt",
        "updatedBy",
    ),
    "rehash_call_tracker_v1": (
        "appointmentAt",
        "attemptCount",
        "contactId",
        "lastCalledAt",
        "opportunityId",
        "outcome",
        "pipelineStage",
        "repName",
        "setterLastName",
        "source",
        "updatedAt",
        "updatedBy",
    ),
    "rehash_call_tracker_events_v1": (
        "appointmentAt",
        "attemptCount",
        "calledAt",
        "changed",
        "contactId",
        "opportunityId",
        "outcome",
        "pipelineStage",
        "previousOutcome",
        "repName",
        "setterLastName",
        "source",
        "updatedAt",
        "updatedBy",
    ),
    "roster_people_v1": (
        "display_name",
        "ghl_setter_last_name",
        "ghl_user_id",
        "person_key",
        "raydar_user_id",
        "role",
        "updatedAt",
    ),
    "empower_bump_events_v1": (
        "actedAt",
        "contactId",
        "createdAt",
        "createdAtMs",
        "deliveryClaimedAtMs",
        "deliveryResponseStatus",
        "deliverySource",
        "deliveryUpdatedAtMs",
        "draftId",
        "estimatedTierLabel",
        "leadId",
        "opportunityCreated",
        "opportunityId",
        "outcome",
        "repName",
        "source",
        "status",
        "uid",
    ),
    "nyhep_empower_stage_events": (
        "due_date",
        "ended_at",
        "enrollment_id",
        "enrollment_status",
        "first_seen_at",
        "first_seen_is_start",
        "last_seen_at",
        "on_todo",
        "owner_side",
        "program",
        "project_type",
        "source_snapshots",
        "stage",
        "step_status",
    ),
    "leads": (
        "adder_estimates",
        "appointment_date_time",
        "asi",
        "created_date",
        "dispo",
        "finance_type",
        "id",
        "ppw_sold",
        "rep",
        "scheduling_manager",
        "setter",
        "sit_no_sit",
        "sold_date",
        "synced_at",
        "system_size",
        "team",
        "updated_date",
    ),
}
for _name, _keep in FROZEN_KEEP.items():
    COLLECTIONS[_name]["keep"] = _keep


def spec_for(name: str) -> dict[str, Any]:
    """Known collections return their entry. Anything else is block."""
    found = COLLECTIONS.get(name)
    if found is not None:
        return found
    blocked = _spec(CLASS_BLOCK)
    blocked["unclassified"] = True
    return blocked


def parse_iso(value: Any) -> datetime:
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def format_iso_like(original: Any, moment: datetime) -> str:
    moment = moment.astimezone(timezone.utc)
    text = str(original)
    if text.endswith("Z"):
        if "." in text:
            millis = f"{moment.microsecond // 1000:03d}"
            return moment.strftime("%Y-%m-%dT%H:%M:%S.") + millis + "Z"
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    return moment.isoformat()


def coerce_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, bool):
        raise TypeError("bool")
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 10_000_000_000:
            seconds = seconds / 1000.0
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    if isinstance(value, str):
        return parse_iso(value)
    raise TypeError(type(value).__name__)


def value_type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, str):
        return "str"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, datetime):
        return "datetime"
    if value is None:
        return "missing"
    return type(value).__name__
