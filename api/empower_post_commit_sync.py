"""Authenticated, scheduled Track A worker. No calls from the ingestion request."""
from collections import Counter
import hmac
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import empower_portal_ingest as api
import empower_ghl_sync as sync
from metrics.empower_ghl_events import open_map_from_docs
from metrics.empower_ids import EMPOWER_PIPELINE_ID, LINKS_COLLECTION, GHL_STAGE_EVENTS
from metrics.empower_linker import enrollment_id_on_opp, link_doc_id
from nyhep_phase1 import QUEUE, norm, stamp

OPPS = "ghl_opportunities_v2"


def enabled(name):
    return os.getenv(name, "").strip().lower() in ("true", "1")


def allowed(row):
    step = norm(row.get("step"))
    status = norm(row.get("stepStatus"))
    return (row.get("hidden") is not True and row.get("isVisibleInExport") is not False
            and norm(row.get("program")) == "empower+" and norm(row.get("status")) == "open"
            and not row.get("validationFlags") and step != "contractor assignment"
            and not any(x in status for x in ("on hold", "awaiting assignment", "unassigned"))
            and not (step in {"workscope submission", "assessment submission"}
                     and status in {"new", "open - new"}))


def live():
    return (enabled("NYHEP_POST_COMMIT_LIVE") and sync.shadow_on_ingest()
            and not sync.auto_create_enabled())


def guarded(batch, db, ref, snap, updates):
    batch.update(ref, updates, option=db.write_option(last_update_time=snap.update_time))


def transition(db, ref, snap, **updates):
    batch = db.batch()
    guarded(batch, db, ref, snap, updates)
    batch.commit()


def plan_job(db, ref, snap):
    job = snap.to_dict()
    sid, digest = job["snapshot"], job["payloadSha256"]
    export = db.collection(api.SNAPSHOT_COLLECTION).document(sid).get().to_dict() or {}
    if (ref.id != sid + "_" + digest or export.get("payloadSha256") != digest
            or export.get("snapshot") != sid or export.get("completeExport") is not True
            or export.get("capturedAtUtc") != job["capturedAtUtc"]):
        raise ValueError("archive_mismatch")
    # Propagate failed reads. An interrupted query must never imply a missing opportunity.
    opps, documents = [], {}
    for item in db.collection(OPPS).where("pipelineId", "==", EMPOWER_PIPELINE_ID).stream():
        data = item.to_dict()
        data.setdefault("id", item.id)
        if not data.get("pipelineStageId") and not data.get("stage_id"):
            raise ValueError("incomplete_opportunity")
        if data["id"] in documents:
            raise ValueError("duplicate_opportunity")
        documents[data["id"]] = item.id
        opps.append(data)
    if not opps:
        raise ValueError("empty_warehouse")
    links, versions = {}, {}
    for item in db.collection(LINKS_COLLECTION).where("updated_at", ">=", "0").stream():
        row = item.to_dict()
        links[item.id] = row
        if row.get("enrollment_id"):
            links[row["enrollment_id"]] = row
        versions[LINKS_COLLECTION, item.id] = item
    opened = []
    for item in db.collection(GHL_STAGE_EVENTS).where("ended_at", "==", None).stream():
        opened.append((item.id, item.to_dict()))
        versions[GHL_STAGE_EVENTS, item.id] = item
    events = open_map_from_docs(opened)
    if len(events) != len(opened):
        raise ValueError("conflicting_open_events")
    if sync.auto_create_enabled():
        raise ValueError("unsupported_creation_mode")
    rows = export["projects"]
    plan = sync.run_shadow_sync(rows, opps, existing_links=links, open_ghl_events=events,
                                dry_run=True, log_tier_changes=False,
                                allow_lookups=enabled("NYHEP_POST_COMMIT_LOOKUPS"))
    if len(plan["links"]) + len(plan["stageEvents"]) > 490:
        raise ValueError("oversize_warehouse_batch")
    eligible = {r["id"] for r in rows if allowed(r)}
    linked_ids = Counter(enrollment_id_on_opp(o) for o in opps)
    proposals = [op for op in plan["puts"] if op["enrollmentId"] in eligible
                 and linked_ids[op["enrollmentId"]] <= 1]
    held = sorted({op["enrollmentId"] for op in plan["puts"] if op not in proposals})
    if len({op["oppId"] for op in proposals}) != len(proposals):
        raise ValueError("ambiguous_target")
    stages = {o["id"]: sync._stage_id(o) for o in opps}
    ops = [dict(opp=op["oppId"], document=documents[op["oppId"]], enrollment=op["enrollmentId"], stage=stages[op["oppId"]],
                body=op["body"]) for op in proposals] if live() else []
    batch = db.batch()
    for coll, key in [(LINKS_COLLECTION, "links"), (GHL_STAGE_EVENTS, "stageEvents")]:
        for change in plan[key]:
            doc = db.collection(coll).document(change["id"])
            previous = versions.get((coll, change["id"]))
            if previous:
                guarded(batch, db, doc, previous, change["body"])
            else:
                batch.create(doc, change["body"])
    guarded(batch, db, ref, snap, dict(
        state="ready" if ops else "done", pending=bool(ops), ops=ops, cursor=0,
        proposed=len(proposals), heldForReview=held, suppressed=len(plan["puts"])-len(proposals),
        linkWrites=len(plan["links"]), eventWrites=len(plan["stageEvents"])))
    batch.commit()


def tick(db, send=sync.ghl_http):
    pending = db.collection(QUEUE).where("pending", "==", True).stream()
    head = min(pending, key=lambda s: stamp(s.to_dict()["capturedAtUtc"]), default=None)
    if not head:
        return "idle"
    ref = db.collection(QUEUE).document(head.id)
    if head.to_dict()["state"] == "queued":
        plan_job(db, ref, head)
    snap = ref.get()
    job = snap.to_dict()
    if job["state"] == "sending":
        # Keep the durable marker if a process died after the PUT and before receipt.
        if time.time() - job["started"] < 180:
            return "busy"
        transition(db, ref, snap, state="needs_review", pending=False)
        return "needs_review"
    if job["state"] != "ready":
        return job["state"]
    def stop(state):
        transition(db, ref, snap, state=state, pending=False)
        return state
    if not live() or not os.getenv("GHL_API_KEY"):
        return stop("needs_review")
    op = job["ops"][job["cursor"]]
    link = db.collection(LINKS_COLLECTION).document(link_doc_id(op["enrollment"])).get().to_dict() or {}
    if (link.get("status") != "linked" or link.get("opp_id") != op["opp"]
            or link.get("confidence") not in ("exact", "confirmed")
            or link.get("enrollment_id") != op["enrollment"]
            or link.get("other_pipeline") or not re.fullmatch(r"[a-zA-Z0-9_-]+", op["opp"])):
        return stop("needs_review")
    opp = db.collection(OPPS).document(op["document"]).get().to_dict() or {}
    if (opp.get("pipelineId") != EMPOWER_PIPELINE_ID or sync._stage_id(opp) != op["stage"]
            or opp.get("id", op["document"]) != op["opp"]
            or enrollment_id_on_opp(opp) not in ("", op["enrollment"])
            or norm(opp.get("status")) != "open"):
        return stop("needs_review")
    body = dict(op["body"])
    if (not body or set(body) - sync.PUT_BODY_KEYS
            or any(f.get("id") not in sync.WRITABLE_FIELDS for f in body.get("customFields", []))
            or ("pipelineStageId" in body and (not sync.forward_stage_moves_enabled()
                                             or body["pipelineStageId"] not in sync.GHL_STAGE_INDEX))):
        return stop("needs_review")
    current = db.collection(api.LATEST_COLLECTION).document(api.LATEST_DOC_ID).get().to_dict() or {}
    if current.get("payloadSha256") != job["payloadSha256"] or current.get("snapshot") != job["snapshot"]:
        return stop("superseded")
    transition(db, ref, snap, state="sending", started=time.time())
    sending = ref.get()
    if sending.to_dict()["state"] != "sending":
        return "needs_review"
    try:
        result = send("PUT", "/opportunities/" + op["opp"], body, os.environ["GHL_API_KEY"])
        if (not isinstance(result, dict) or result.get("success") is False
                or (result.get("opportunity") or {}).get("id") != op["opp"]):
            raise ValueError("unconfirmed_receipt")
    except Exception:
        transition(db, ref, sending, state="needs_review", pending=False)
        return "needs_review"
    cursor = job["cursor"] + 1
    more = cursor < len(job["ops"])
    state = "ready" if more else "done"
    transition(db, ref, sending, state=state, pending=more, cursor=cursor, ops=job["ops"] if more else [])
    return state


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        secret = os.getenv("CRON_SECRET", "")
        if not secret or not hmac.compare_digest(self.headers.get("Authorization", "").encode(),
                                               ("Bearer " + secret).encode()):
            return api.write_json(self, 401, {"ok": False})
        if not (enabled("NYHEP_PHASE1_REPORTING") and enabled("NYHEP_POST_COMMIT_ENABLED")):
            return api.write_json(self, 200, {"ok": True, "state": "disabled"})
        try:
            db = api.get_db()
            deadline = time.monotonic() + 40
            state = tick(db)
            while state in ("ready", "done", "superseded") and time.monotonic() < deadline:
                state = tick(db)
        except Exception:
            return api.write_json(self, 503, {"ok": False, "state": "retry"})
        ok = state != "needs_review"
        return api.write_json(self, 200 if ok else 409, {"ok": ok, "state": state})

    def do_POST(self):
        api.write_json(self, 405, {"ok": False})
