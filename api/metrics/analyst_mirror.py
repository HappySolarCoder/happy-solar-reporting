# -*- coding: utf-8 -*-
"""Copy happy-solar into the analyst database without homeowner PII.

Reads database ``happy-solar`` and writes database ``analyst`` in project
gemini-assistant-bot. Both clients use the analyst-mirror service account
(Vercel OIDC impersonation, or a JSON key). The app's Firebase credential
is not used.

Incremental reads are ``where field >= watermark - 10 minutes``, ordered by
that field then document id, 500 docs per page. The watermark moves only
after every page in the run has committed. ``full=1`` walks ids from
``backfill_cursor`` and stops near 80 seconds. Reconcile lists ids only and
deletes analyst-only ids. It never writes to happy-solar.

A failed page does not advance the watermark, and no reconcile deletes run
in that execution. A failed id listing skips deletes for that collection.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

_API_DIR = Path(__file__).resolve().parent.parent
if str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))

import analyst_mirror_spec as mirror_spec

READ_DATABASE = "happy-solar"
WRITE_DATABASE = "analyst"
PROJECT_ID_DEFAULT = "gemini-assistant-bot"
DEFAULT_SERVICE_ACCOUNT = "analyst-mirror@gemini-assistant-bot.iam.gserviceaccount.com"
DATASTORE_SCOPE = "https://www.googleapis.com/auth/datastore"
STATE_COLLECTION = "_mirror_state"
RUN_DOC_ID = "_run"
PAGE_SIZE = 500
OVERLAP = timedelta(hours=2)
BACKFILL_HANDOFF = timedelta(hours=6)
ID_PAGE_SIZE = 5000
COMMIT_CHUNK = 100
DEFAULT_DEADLINE_S = 80.0
PHOENIX = ZoneInfo("America/Phoenix")
EXPECTED_VALUE_TYPE = {
    "iso_string": "str",
    "timestamp": "datetime",
    "epoch_ms": "int",
}


class ListingFailed(Exception):
    """An id listing did not finish. Deletes for that collection are skipped."""


@dataclass
class RunOptions:
    dry_run: bool = False
    collections: tuple[str, ...] | None = None
    full: bool = False
    reconcile: bool = False
    deadline_s: float = DEFAULT_DEADLINE_S


def parse_query(query: str) -> RunOptions:
    from urllib.parse import parse_qs

    params = parse_qs(query or "", keep_blank_values=True)

    def flag(name: str) -> bool:
        raw = (params.get(name, [""])[0] or "").strip().lower()
        return raw in {"1", "true", "yes"}

    raw_names = (params.get("collections", [""])[0] or "").strip()
    names = tuple(part.strip() for part in raw_names.split(",") if part.strip()) or None
    return RunOptions(
        dry_run=flag("dry_run"),
        collections=names,
        full=flag("full"),
        reconcile=flag("reconcile"),
    )


def authorized(headers: Any) -> bool:
    secret = os.environ.get("CRON_SECRET") or ""
    if not secret or headers is None:
        return False
    getter = getattr(headers, "get", None)
    raw = getter("Authorization") if getter else ""
    raw = raw or (getter("authorization") if getter else "") or ""
    if not str(raw).startswith("Bearer "):
        return False
    token = str(raw)[7:].strip()
    return hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8"))


def mirror_enabled() -> bool:
    return os.environ.get("ANALYST_MIRROR_ENABLED") == "true"


def _project_id() -> str:
    return (
        os.environ.get("ANALYST_MIRROR_PROJECT_ID")
        or os.environ.get("GCP_PROJECT_ID")
        or PROJECT_ID_DEFAULT
    )


def _mirrored_stamp() -> Any:
    from google.cloud import firestore

    return firestore.SERVER_TIMESTAMP


def mirror_credentials() -> Any:
    """OIDC impersonation of analyst-mirror, or a JSON key.

    Same shape as Ronald's IdentityPoolClient: Vercel OIDC subject token,
    STS exchange, then generateAccessToken for the mirror service account.
    """
    scopes = [DATASTORE_SCOPE]
    raw = (os.environ.get("ANALYST_MIRROR_SERVICE_ACCOUNT") or "").strip()
    if raw:
        from google.oauth2 import service_account

        try:
            info = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("invalid_mirror_credentials") from exc
        return service_account.Credentials.from_service_account_info(info, scopes=scopes)

    audience = (os.environ.get("ANALYST_MIRROR_AUDIENCE") or "").strip()
    email = (os.environ.get("ANALYST_MIRROR_SERVICE_ACCOUNT_EMAIL") or DEFAULT_SERVICE_ACCOUNT).strip()
    if not audience:
        raise RuntimeError("missing_mirror_credentials")
    from google.auth import identity_pool

    class _VercelOidcSupplier(identity_pool.SubjectTokenSupplier):
        def get_subject_token(self, context, request):
            token = (os.environ.get("VERCEL_OIDC_TOKEN") or "").strip()
            if not token:
                raise RuntimeError("missing_oidc_token")
            return token

    impersonation = (
        "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
        + urllib.parse.quote(email, safe="")
        + ":generateAccessToken"
    )
    return identity_pool.Credentials(
        audience=audience,
        subject_token_type="urn:ietf:params:oauth:token-type:jwt",
        token_url="https://sts.googleapis.com/v1/token",
        service_account_impersonation_url=impersonation,
        subject_token_supplier=_VercelOidcSupplier(),
        scopes=scopes,
    )


def firestore_client(credentials: Any, database: str) -> Any:
    from google.cloud import firestore

    return firestore.Client(project=_project_id(), database=database, credentials=credentials)


def open_clients() -> tuple[Any, Any]:
    """Read client is happy-solar. Write client is analyst. Same service account."""
    credentials = mirror_credentials()
    source = firestore_client(credentials, READ_DATABASE)
    analyst = firestore_client(credentials, WRITE_DATABASE)
    return source, analyst


def commit_analyst_writes(analyst: Any, collection: str, docs: list[tuple[str, dict[str, Any]]]) -> None:
    """Full-document set() on the analyst database only."""
    if not docs:
        return
    col = analyst.collection(collection)
    # Firestore caps one commit request at 10 MiB; wide docs (monday_projects_v1)
    # exceed that at 500 per batch, so commit in smaller chunks.
    for start in range(0, len(docs), COMMIT_CHUNK):
        batch = analyst.batch()
        for doc_id, data in docs[start : start + COMMIT_CHUNK]:
            batch.set(col.document(str(doc_id)), data)
        batch.commit()


def delete_analyst_docs(analyst: Any, collection: str, doc_ids: list[str]) -> None:
    """Delete analyst-only ids. There is no delete path for happy-solar."""
    if not doc_ids:
        return
    col = analyst.collection(collection)
    for start in range(0, len(doc_ids), PAGE_SIZE):
        chunk = doc_ids[start : start + PAGE_SIZE]
        batch = analyst.batch()
        for doc_id in chunk:
            batch.delete(col.document(str(doc_id)))
        batch.commit()


def _field_filter(field: str, op: str, value: Any) -> Any:
    from google.cloud.firestore_v1.base_query import FieldFilter

    return FieldFilter(field, op, value)


def read_incremental_page(
    col: Any, field: str, bound: Any, cursor: Any
) -> list[Any]:
    # An inequality only matches values of the bound's own type, so a
    # mixed-type field needs one query per stored type.
    query = col.where(filter=_field_filter(field, ">=", bound)).order_by(field).order_by("__name__")
    if cursor is not None:
        query = query.start_after(cursor)
    return list(query.limit(PAGE_SIZE).stream())


def full_backfill_page(col: Any, cursor: str | None) -> list[Any]:
    query = col.order_by("__name__")
    if cursor:
        query = query.start_after({"__name__": cursor})
    return list(query.limit(PAGE_SIZE).stream())


def reconcile_id_page(col: Any, cursor: str | None) -> list[Any]:
    query = col.order_by("__name__").select(["__name__"])
    if cursor:
        query = query.start_after({"__name__": cursor})
    return list(query.limit(ID_PAGE_SIZE).stream())


def sample_watermark_page(col: Any, field: str) -> list[Any]:
    return list(col.select([field]).limit(5).stream())


def dry_run_sample_page(col: Any) -> list[Any]:
    return list(col.order_by("__name__").limit(PAGE_SIZE).stream())


def _count_value(col: Any) -> int | None:
    try:
        result = col.count().get()
    except Exception:
        return None
    try:
        if isinstance(result, list) and result and result[0]:
            return int(result[0][0].value)
        if hasattr(result, "value"):
            return int(result.value)
    except (TypeError, ValueError, IndexError):
        return None
    return None


def load_state(analyst: Any, name: str) -> dict[str, Any]:
    try:
        snap = analyst.collection(STATE_COLLECTION).document(name).get()
    except Exception:
        return {}
    if not getattr(snap, "exists", False):
        return {}
    data = snap.to_dict() or {}
    return dict(data) if isinstance(data, dict) else {}


def save_state(analyst: Any, name: str, state: dict[str, Any]) -> None:
    payload = {key: value for key, value in state.items() if value is not None}
    commit_analyst_writes(analyst, STATE_COLLECTION, [(name, payload)])


def shift_watermark(value: Any, kind: str) -> Any:
    """Bound for ``field >= watermark - 10 minutes``. The stored type is preserved."""
    if value is None:
        return None
    if kind == "iso_string":
        shifted = mirror_spec.parse_iso(value) - OVERLAP
        return mirror_spec.format_iso_like(value, shifted)
    if kind == "timestamp":
        return mirror_spec.coerce_datetime(value) - OVERLAP
    if kind == "epoch_ms":
        return int(value) - int(OVERLAP.total_seconds() * 1000)
    raise ValueError("watermark_kind")


def _comparable(value: Any, kind: str) -> Any:
    if kind == "epoch_ms":
        return int(value)
    if kind == "iso_string":
        return mirror_spec.parse_iso(value)
    return mirror_spec.coerce_datetime(value)


def pick_newer(current: Any, candidate: Any, kind: str) -> Any:
    """Keep the later watermark. A bad value does not move it backwards."""
    if candidate is None:
        return current
    if current is None:
        return candidate
    try:
        if _comparable(candidate, kind) > _comparable(current, kind):
            return candidate
    except (TypeError, ValueError):
        return current
    return current


def reconcile_is_due(cadence: str, now: datetime, *, forced: bool) -> bool:
    if forced:
        return True
    if cadence == "daily":
        return True
    local = now.astimezone(PHOENIX)
    if cadence == "weekly":
        return local.weekday() == 6
    if cadence == "monthly":
        return local.day == 1
    return False


def _reconcile_requested(options: RunOptions) -> bool:
    if options.full and not options.reconcile:
        return False
    if options.reconcile:
        return True
    if options.collections:
        return False
    return True


def _sample_type(col: Any, field: str) -> str:
    try:
        page = sample_watermark_page(col, field)
    except Exception:
        return "missing"
    for snap in page:
        data = snap.to_dict() or {}
        if field in data and data.get(field) is not None:
            return mirror_spec.value_type_name(data.get(field))
    return "missing"


def _monday_column_types(source: Any) -> dict[str, dict[str, str]]:
    lookup: dict[str, dict[str, str]] = {}
    try:
        page = list(source.collection("monday_boards_v1").order_by("__name__").limit(50).stream())
    except Exception:
        print("monday_columns_unavailable", flush=True)
        return lookup
    for snap in page:
        data = snap.to_dict() or {}
        columns = data.get("columns") or []
        mapping: dict[str, str] = {}
        if isinstance(columns, dict):
            for column_id, meta in columns.items():
                if isinstance(meta, dict):
                    kind = str(meta.get("type") or "").strip().lower()
                    if mirror_spec.MONDAY_EXCLUDED_TITLE_RE.search(str(meta.get("title") or "")):
                        kind = "excluded_identifying"
                    mapping[str(column_id)] = kind
                else:
                    mapping[str(column_id)] = str(meta or "").strip().lower()
        elif isinstance(columns, list):
            for meta in columns:
                if not isinstance(meta, dict):
                    continue
                kind = str(meta.get("type") or "").strip().lower()
                if mirror_spec.MONDAY_EXCLUDED_TITLE_RE.search(str(meta.get("title") or "")):
                    kind = "excluded_identifying"
                mapping[str(meta.get("id") or "")] = kind
        keys = [str(snap.id)]
        for extra in (data.get("id"), data.get("boardId")):
            if extra is not None:
                keys.append(str(extra))
        for key in keys:
            if key:
                lookup[key] = mapping
    return lookup


def _empty_result(entry: dict[str, Any]) -> dict[str, Any]:
    watermark = entry.get("watermark")
    result: dict[str, Any] = {
        "class": entry.get("class"),
        "read": 0,
        "written": 0,
        "skipped_pii": 0,
        "reconcile": entry.get("reconcile"),
    }
    if watermark:
        result["watermark_field"] = watermark[0]
        result["watermark_kind"] = watermark[1]
    return result


def _note_types(result: dict[str, Any], seen: str, kind: str | None) -> None:
    if not kind:
        return
    result["sample_value_type"] = seen
    if seen == "missing":
        result["watermark_type_ok"] = None
        return
    ok = seen == EXPECTED_VALUE_TYPE.get(kind)
    result["watermark_type_ok"] = ok
    if not ok:
        result["note"] = "watermark_type_mismatch"


def _prepare_write(
    entry: dict[str, Any],
    name: str,
    doc_id: str,
    data: dict[str, Any],
    ctx: dict[str, Any],
    output_keys: set[str],
) -> tuple[dict[str, Any] | None, int]:
    if mirror_spec.doc_id_has_pii(name, doc_id):
        print(f"{name}/pii_doc_id_skipped", flush=True)
        return None, 1
    projected = mirror_spec.mirror_doc(entry, data, ctx)
    violations = mirror_spec.find_violations(entry, projected)
    if violations:
        for field in violations:
            print(f"{name}/{doc_id}/{field}", flush=True)
        return None, 1
    projected["_mirrored_at"] = _mirrored_stamp()
    output_keys |= {str(key) for key in projected}
    return projected, 0


def _pii_output_keys(keys: set[str]) -> list[str]:
    return sorted(key for key in keys if key != "_mirrored_at" and mirror_spec.sensitive_key(key))



def _wm_parse(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        return mirror_spec.coerce_datetime(value)
    except (TypeError, ValueError):
        return None


def _wm_pick(current: Any, candidate: Any) -> Any:
    """Latest watermark across ISO strings and Timestamps."""
    if candidate is None:
        return current
    if current is None:
        return candidate
    a, b = _wm_parse(current), _wm_parse(candidate)
    if a is None or b is None:
        return current
    return candidate if b > a else current


def _iso(value: Any) -> str | None:
    parsed = _wm_parse(value)
    if parsed is None:
        return None
    return mirror_spec.format_iso_like(value if isinstance(value, str) else "+00:00", parsed)


def _wm_stream(source: Any, analyst: Any, name: str, entry: dict[str, Any], state: dict[str, Any],
               ctx: dict[str, Any], options: RunOptions, past: Callable[[], bool]) -> dict[str, Any]:
    """Incremental copy for a watermark field that mixes ISO strings and Timestamps.

    Firestore inequalities only match values of the bound's own type, so one
    bounded query runs per stored type. Both streams restart from the stored
    watermark each run. The watermark only advances when both streams finish
    inside the time budget; otherwise it is kept so the next run rereads.
    """
    result = _empty_result(entry)
    result["watermark_type_ok"] = True
    result["sample_value_type"] = "mixed"
    field = entry["watermark"][0]
    previous = state.get("watermark")
    if previous is None:
        result["needs_backfill"] = True
        return result
    try:
        bound_iso = shift_watermark(_iso(previous), "iso_string")
        bound_ts = mirror_spec.parse_iso(bound_iso)
    except (TypeError, ValueError):
        result["note"] = "watermark_type_mismatch"
        result["watermark_type_ok"] = False
        return result
    max_seen = previous
    output_keys: set[str] = set()
    finished_streams = 0
    failed = False
    for bound in (bound_iso, bound_ts):
        col = source.collection(name)
        cursor = None
        while True:
            if past():
                break
            try:
                page = read_incremental_page(col, field, bound, cursor)
            except Exception:
                print(f"page_failed collection={name}", flush=True)
                failed = True
                break
            if not page:
                finished_streams += 1
                break
            batch: list[tuple[str, dict[str, Any]]] = []
            for snap in page:
                data = snap.to_dict() or {}
                result["read"] += 1
                max_seen = _wm_pick(max_seen, data.get(field))
                projected, skipped = _prepare_write(entry, name, snap.id, data, ctx, output_keys)
                result["skipped_pii"] += skipped
                if projected is not None:
                    batch.append((snap.id, projected))
            if batch and not options.dry_run:
                try:
                    commit_analyst_writes(analyst, name, batch)
                except Exception:
                    print(f"page_failed collection={name}", flush=True)
                    failed = True
                    break
            result["written"] += len(batch)
            cursor = page[-1]
            if len(page) < PAGE_SIZE:
                finished_streams += 1
                break
        if failed:
            break
    if failed:
        result["page_failed"] = True
    elif finished_streams == 2 and not options.dry_run:
        state["watermark"] = _iso(_wm_pick(previous, max_seen)) or previous
        state["last_run_at"] = _mirrored_stamp()
        save_state(analyst, name, state)
    else:
        result["stopped_early"] = True
    if options.dry_run:
        result["output_keys"] = sorted(output_keys)
        result["pii_output_keys"] = _pii_output_keys(output_keys)
        result["written"] = 0
    return result



def copy_incremental(
    source: Any,
    analyst: Any,
    name: str,
    entry: dict[str, Any],
    state: dict[str, Any],
    ctx: dict[str, Any],
    options: RunOptions,
    past: Callable[[], bool],
) -> dict[str, Any]:
    result = _empty_result(entry)
    field, kind = entry["watermark"][0], entry["watermark"][1]
    if len(entry["watermark"]) > 2:
        return _wm_stream(source, analyst, name, entry, state, ctx, options, past)
    seen = _sample_type(source.collection(name), field)
    _note_types(result, seen, kind)
    previous = state.get("watermark")
    if previous is None:
        result["needs_backfill"] = True
        if options.dry_run:
            result["source_count"] = _count_value(source.collection(name))
            _collect_sample(source, name, entry, ctx, result)
        return result
    try:
        bound = shift_watermark(previous, kind)
    except (TypeError, ValueError):
        result["note"] = "watermark_type_mismatch"
        result["watermark_type_ok"] = False
        return result
    cursor = None
    max_seen = previous
    pages_ok = True
    stopped_early = False
    output_keys: set[str] = set()
    while True:
        if past():
            stopped_early = True
            break
        try:
            page = read_incremental_page(source.collection(name), field, bound, cursor)
        except Exception:
            print(f"page_failed collection={name}", flush=True)
            pages_ok = False
            break
        if not page:
            break
        batch: list[tuple[str, dict[str, Any]]] = []
        for snap in page:
            data = snap.to_dict() or {}
            result["read"] += 1
            max_seen = pick_newer(max_seen, data.get(field), kind)
            projected, skipped = _prepare_write(entry, name, snap.id, data, ctx, output_keys)
            result["skipped_pii"] += skipped
            if projected is not None:
                batch.append((snap.id, projected))
        if batch and not options.dry_run:
            try:
                commit_analyst_writes(analyst, name, batch)
            except Exception:
                print(f"page_failed collection={name}", flush=True)
                pages_ok = False
                break
        result["written"] += len(batch)
        cursor = page[-1]
        if len(page) < PAGE_SIZE:
            break
    if pages_ok and not stopped_early and not options.dry_run:
        state["watermark"] = max_seen
        state["last_run_at"] = _mirrored_stamp()
        save_state(analyst, name, state)
    elif not pages_ok:
        result["page_failed"] = True
    if result["read"] == 0 and result.get("watermark_type_ok") is True:
        result["note"] = "idle_or_unchanged"
    if options.dry_run:
        result["output_keys"] = sorted(output_keys)
        result["pii_output_keys"] = _pii_output_keys(output_keys)
        result["source_count"] = _count_value(source.collection(name))
        result["written"] = 0
    return result


def _collect_sample(
    source: Any,
    name: str,
    entry: dict[str, Any],
    ctx: dict[str, Any],
    result: dict[str, Any],
) -> None:
    """One bounded page so a dry run can show output keys before backfill."""
    output_keys: set[str] = set()
    try:
        page = dry_run_sample_page(source.collection(name))
    except Exception:
        print(f"page_failed collection={name}", flush=True)
        result["page_failed"] = True
        return
    result["sampled"] = True
    for snap in page:
        data = snap.to_dict() or {}
        result["read"] += 1
        projected, skipped = _prepare_write(entry, name, snap.id, data, ctx, output_keys)
        result["skipped_pii"] += skipped
        if projected is not None:
            result["written"] += 1
    result["output_keys"] = sorted(output_keys)
    result["pii_output_keys"] = _pii_output_keys(output_keys)
    result["written"] = 0


def copy_by_id(
    source: Any,
    analyst: Any,
    name: str,
    entry: dict[str, Any],
    state: dict[str, Any],
    ctx: dict[str, Any],
    options: RunOptions,
    past: Callable[[], bool],
    *,
    resume: bool,
) -> dict[str, Any]:
    """Id-ordered copy. ``resume`` stores ``backfill_cursor`` (full=1)."""
    result = _empty_result(entry)
    watermark = entry.get("watermark")
    if watermark:
        seen = _sample_type(source.collection(name), watermark[0])
        _note_types(result, seen, watermark[1])
    cursor = state.get("backfill_cursor") if resume else None
    if resume and not cursor and not options.dry_run:
        state["backfill_started_at"] = datetime.now(timezone.utc).isoformat()
    # backfill_max survives a resume. watermark stays unset until the id walk finishes,
    # so an incremental run cannot skip docs that this backfill has not copied yet.
    max_seen = state.get("backfill_max") if resume else state.get("watermark")
    pages_ok = True
    finished = False
    output_keys: set[str] = set()
    while not past():
        try:
            page = full_backfill_page(source.collection(name), cursor)
        except Exception:
            print(f"page_failed collection={name}", flush=True)
            pages_ok = False
            break
        if not page:
            finished = True
            break
        batch: list[tuple[str, dict[str, Any]]] = []
        for snap in page:
            data = snap.to_dict() or {}
            result["read"] += 1
            if watermark:
                if len(watermark) > 2:
                    max_seen = _wm_pick(max_seen, data.get(watermark[0]))
                else:
                    max_seen = pick_newer(max_seen, data.get(watermark[0]), watermark[1])
            projected, skipped = _prepare_write(entry, name, snap.id, data, ctx, output_keys)
            result["skipped_pii"] += skipped
            if projected is not None:
                batch.append((snap.id, projected))
        if batch and not options.dry_run:
            try:
                commit_analyst_writes(analyst, name, batch)
            except Exception:
                print(f"page_failed collection={name}", flush=True)
                pages_ok = False
                break
        result["written"] += len(batch)
        cursor = page[-1].id
        if resume and not options.dry_run:
            state["backfill_cursor"] = cursor
            state["backfill_done"] = False
            if watermark and max_seen is not None:
                state["backfill_max"] = max_seen
            try:
                save_state(analyst, name, state)
            except Exception:
                print(f"page_failed collection={name}", flush=True)
                pages_ok = False
                break
        if len(page) < PAGE_SIZE:
            finished = True
            break
    if resume and finished and pages_ok and not options.dry_run:
        state.pop("backfill_cursor", None)
        state.pop("backfill_max", None)
        state["backfill_done"] = True
        if watermark and max_seen is not None:
            if len(watermark) > 2:
                state["watermark"] = _handoff_watermark(state.get("backfill_started_at"), _iso(max_seen), "iso_string")
            else:
                state["watermark"] = _handoff_watermark(state.get("backfill_started_at"), max_seen, watermark[1])
        state.pop("backfill_started_at", None)
        state["last_run_at"] = _mirrored_stamp()
        save_state(analyst, name, state)
    if not pages_ok:
        result["page_failed"] = True
    if resume and not finished:
        result["backfill_cursor"] = cursor
    if options.dry_run:
        result["output_keys"] = sorted(output_keys)
        result["pii_output_keys"] = _pii_output_keys(output_keys)
        result["source_count"] = _count_value(source.collection(name))
        result["written"] = 0
    return result


def _handoff_watermark(started: Any, max_seen: Any, kind: str) -> Any:
    """Incremental runs resume from the backfill start (minus a margin), not
    the newest value seen, so docs edited after an early backfill page are recopied."""
    if not started:
        return max_seen
    try:
        moment = mirror_spec.parse_iso(started) - BACKFILL_HANDOFF
        if kind == "iso_string":
            candidate = mirror_spec.format_iso_like(max_seen, moment)
        elif kind == "timestamp":
            candidate = moment
        elif kind == "epoch_ms":
            candidate = int(moment.timestamp() * 1000)
        else:
            return max_seen
        if _comparable(candidate, kind) < _comparable(max_seen, kind):
            return candidate
    except (TypeError, ValueError):
        return max_seen
    return max_seen


def _backfill_pending(names: list[str], states: dict[str, dict[str, Any]]) -> list[str]:
    def rank(name: str) -> tuple[int, str]:
        state = states.get(name) or {}
        if state.get("backfill_cursor"):
            return (0, name)
        return (1, name)

    pending = []
    for name in names:
        state = states.get(name) or {}
        if state.get("backfill_done") and not state.get("backfill_cursor"):
            continue
        pending.append(name)
    return sorted(pending, key=rank)


def collect_ids(col: Any, past: Callable[[], bool] | None = None) -> list[str]:
    """Key-only id listing. Raises ListingFailed if any page fails or time runs out."""
    found: list[str] = []
    cursor: str | None = None
    while True:
        if past is not None and past():
            raise ListingFailed("deadline")
        try:
            page = reconcile_id_page(col, cursor)
        except Exception as exc:
            raise ListingFailed(type(exc).__name__) from exc
        if not page:
            break
        found.extend(str(snap.id) for snap in page)
        if len(page) < ID_PAGE_SIZE:
            break
        cursor = str(page[-1].id)
    return found


def reconcile_collection(
    source: Any,
    analyst: Any,
    name: str,
    *,
    dry_run: bool,
    past: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    try:
        source_ids = [i for i in collect_ids(source.collection(name), past) if not mirror_spec.doc_id_has_pii(name, i)]
        analyst_ids = collect_ids(analyst.collection(name), past)
    except ListingFailed:
        print(f"reconcile_skipped collection={name}", flush=True)
        return {"deleted": 0, "skipped": "partial_listing"}
    if not source_ids:
        counted = _count_value(source.collection(name))
        if counted is None or counted > 0:
            print(f"reconcile_skipped collection={name}", flush=True)
            return {"deleted": 0, "skipped": "empty_listing"}
    orphans = sorted(set(analyst_ids) - set(source_ids))
    if dry_run:
        return {"deleted": 0, "would_delete": len(orphans)}
    try:
        delete_analyst_docs(analyst, name, orphans)
    except Exception:
        print(f"reconcile_skipped collection={name}", flush=True)
        return {"deleted": 0, "skipped": "delete_failed"}
    return {"deleted": len(orphans)}


def resolve_names(source: Any, options: RunOptions) -> tuple[list[str], list[str]]:
    unclassified: list[str] = []
    if options.collections:
        names: list[str] = []
        for name in options.collections:
            entry = mirror_spec.spec_for(name)
            if entry.get("unclassified"):
                unclassified.append(name)
                print(f"unclassified: {name}", flush=True)
                continue
            if entry.get("class") == mirror_spec.CLASS_BLOCK:
                continue
            names.append(name)
        return names, unclassified
    try:
        live = [col.id for col in source.collections()]
    except Exception:
        print("list_collections_failed", flush=True)
        live = []
    for name in live:
        if name not in mirror_spec.COLLECTIONS:
            unclassified.append(name)
            print(f"unclassified: {name}", flush=True)
    names = [
        name
        for name, entry in mirror_spec.COLLECTIONS.items()
        if entry.get("class") != mirror_spec.CLASS_BLOCK
    ]
    return names, unclassified


def run_mirror(
    source: Any,
    analyst: Any,
    options: RunOptions,
    *,
    now: datetime | None = None,
    clock: Any = None,
) -> dict[str, Any]:
    mono = time.monotonic if clock is None else clock.monotonic
    started = mono()
    moment = now or datetime.now(timezone.utc)

    def past() -> bool:
        return (mono() - started) >= options.deadline_s

    names, unclassified = resolve_names(source, options)
    states = {name: load_state(analyst, name) for name in names}
    ctx: dict[str, Any] = {}
    if "monday_projects_v1" in names:
        ctx["monday_column_types"] = _monday_column_types(source)
    results: dict[str, Any] = {}
    page_failed = False
    violations = 0
    if options.full:
        order = _backfill_pending(names, states)
        for name in order:
            if past():
                break
            entry = mirror_spec.spec_for(name)
            outcome = copy_by_id(
                source,
                analyst,
                name,
                entry,
                states[name],
                ctx,
                options,
                past,
                resume=True,
            )
            results[name] = outcome
            violations += int(outcome.get("skipped_pii") or 0)
            if outcome.get("page_failed"):
                page_failed = True
    else:
        for name in names:
            if past():
                break
            entry = mirror_spec.spec_for(name)
            if entry.get("watermark"):
                outcome = copy_incremental(
                    source, analyst, name, entry, states[name], ctx, options, past
                )
            else:
                outcome = copy_by_id(
                    source,
                    analyst,
                    name,
                    entry,
                    states[name],
                    ctx,
                    options,
                    past,
                    resume=False,
                )
            results[name] = outcome
            violations += int(outcome.get("skipped_pii") or 0)
            if outcome.get("page_failed"):
                page_failed = True
    reconcile_results: dict[str, Any] = {}
    do_reconcile = _reconcile_requested(options)
    if do_reconcile and page_failed:
        reconcile_results["_skipped"] = "page_failure"
    elif do_reconcile and not past():
        forced = bool(options.reconcile)
        for name in names:
            if past():
                break
            entry = mirror_spec.spec_for(name)
            if not reconcile_is_due(str(entry.get("reconcile") or ""), moment, forced=forced):
                continue
            outcome = reconcile_collection(source, analyst, name, dry_run=options.dry_run, past=past)
            reconcile_results[name] = outcome
            if outcome.get("skipped"):
                continue
            if not options.dry_run and "deleted" in outcome:
                states[name]["last_reconcile_at"] = _mirrored_stamp()
                save_state(analyst, name, states[name])
    status = "degraded" if violations or page_failed else "ok"
    if not options.dry_run:
        try:
            commit_analyst_writes(
                analyst,
                STATE_COLLECTION,
                [
                    (
                        RUN_DOC_ID,
                        {
                            "status": status,
                            "violations": violations,
                            "page_failed": page_failed,
                            "finished_at": _mirrored_stamp(),
                        },
                    )
                ],
            )
        except Exception:
            print("state_write_failed collection=_mirror_state", flush=True)
            status = "degraded"
    elapsed_ms = int((mono() - started) * 1000)
    for name, outcome in results.items():
        print(
            f"collection={name} read={outcome.get('read', 0)} "
            f"written={outcome.get('written', 0)} skipped={outcome.get('skipped_pii', 0)}",
            flush=True,
        )
    return {
        "ok": not page_failed,
        "status": status,
        "dry_run": options.dry_run,
        "full": options.full,
        "elapsed_ms": elapsed_ms,
        "violations": violations,
        "unclassified": unclassified,
        "collections": results,
        "reconcile": reconcile_results,
    }


def execute(options: RunOptions, *, now: datetime | None = None, clock: Any = None) -> dict[str, Any]:
    source, analyst = open_clients()
    return run_mirror(source, analyst, options, now=now, clock=clock)
