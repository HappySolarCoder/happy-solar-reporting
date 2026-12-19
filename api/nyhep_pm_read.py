"""Private, read-only EmPower+ snapshot feed for the Happy Home PM service."""
from __future__ import annotations

import hmac
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

_API = str(Path(__file__).resolve().parent)
if _API not in sys.path:
    sys.path.insert(0, _API)

# Keep the projection explicit. No Firestore paths or queries from the caller.
FIELDS = ("id", "customer", "city", "county", "enrolled", "status", "step",
          "stepStatus", "onTodo", "due", "initialProcess", "tier", "installer",
          "program", "projectType", "todoStep", "hidden", "lastSeenStep",
          "lastSeenSnapshot", "hiddenNextUnknown")


def allowed(value):
    token = os.environ.get("NYHEP_PM_READ_TOKEN", "")
    return len(token) >= 48 and hmac.compare_digest(
        ("Bearer " + token).encode(), (value or "").encode())


def snapshot(db, key):
    if key == "latest":
        ref = db.collection("nyhep_empower_portal").document("latest")
    else:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", key):
            raise ValueError("invalid snapshot")
        ref = db.collection("nyhep_empower_portal_snapshots").document(key)
    doc = ref.get()
    if not doc.exists:
        return None
    record = doc.to_dict() or {}
    result = {k: record.get(k) for k in ("snapshot", "checkedAt", "updatedAt")}
    result["projects"] = [{k: row[k] for k in FIELDS if k in row and
        isinstance(row[k], (str, int, float, bool, type(None)))} for row in
        record.get("projects", []) if isinstance(row, dict)]
    if key == "latest":
        result["history"] = [{k: h.get(k) for k in ("snapshot", "checkedAt", "total")}
                             for h in record.get("history", []) if isinstance(h, dict)]
    return result



def link_hints(db, projects):
    """Join verified open opportunity evidence only. Never expose contact fields or stored hashes."""
    import hashlib
    import secrets
    from collections import Counter
    from datetime import datetime, timezone
    from metrics.empower_ids import EMPOWER_PIPELINE_ID, GHL_STAGE_EVENTS, LINKS_COLLECTION, GHL_STAGE_NAME
    ids = {str(p['id']) for p in projects if p.get('id') and not p.get('hidden')
           and str(p.get('status')).strip().lower() == 'open'
           and str(p.get('program') or '').strip().lower() in ('', 'empower+')}
    events = {}
    for item in db.collection(GHL_STAGE_EVENTS).where('ended_at', '==', None).stream():
        ev = item.to_dict()
        events.setdefault(ev.get('opp_id'), []).append(ev)
    by_id = {}
    counts = Counter()
    for item in db.collection(LINKS_COLLECTION).where('status', '==', 'linked').stream():
        row = item.to_dict()
        eid, opp = row.get('enrollment_id'), row.get('opp_id')
        counts[opp] += 1
        if (eid in ids and item.id == eid and row.get('confidence') in ('confirmed', 'exact')
                and row.get('pipeline_id') == EMPOWER_PIPELINE_ID and not row.get('other_pipeline')
                and isinstance(opp, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', opp)):
            by_id[eid] = row
    # Legacy NYHEP exports can omit program. Only the verified pipeline establishes scope.
    print("Homebase observations eligible=%d eventGroups=%d linked=%d verified=%d" %
          (len(ids), len(events), sum(counts.values()), len(by_id)), file=sys.stderr)
    nonce = secrets.token_hex(16)
    secret = os.environ['NYHEP_PM_READ_TOKEN'].encode()
    result, versions = {}, []
    for eid, row in sorted(by_id.items()):
        opp = row['opp_id']
        if counts[opp] != 1 or len(events.get(opp, ())) != 1:
            continue
        ev = events[opp][0]
        if ev.get('status') != 'open' or ev.get('enrollment_id') != eid:
            continue
        stage = GHL_STAGE_NAME.get(ev.get('stage_id'))
        try:
            stamp = datetime.fromisoformat(str(ev.get('last_seen_at')).replace('Z', '+00:00'))
            if not stamp.tzinfo or not stage:
                continue
        except ValueError:
            continue
        data = dict(opp=opp, stage=stage, at=stamp.astimezone(timezone.utc).isoformat())
        versions.append([eid, opp, stage, data['at'], str(row.get('updated_at'))])
        for field in ('email', 'phone'):
            hashed = row.get(field + '_sha256')
            if isinstance(hashed, str) and re.fullmatch('[a-f0-9]{64}', hashed):
                message = '|'.join(('hb-link-v1', nonce, field, hashed))
                data[field] = hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()
        result[eid.upper()] = data
    print("Homebase matched observations=%d" % len(result), file=sys.stderr)
    return dict(nonce=nonce, links=result, revision=hashlib.sha256(json.dumps(versions).encode()).hexdigest()[:20])


# GHL is the source of new projects. This projection is private and separate from
# NYHEP rows. Never move data from a sales contact into the portal archive.
APPLICATION_FIELD = "9d5EctdbDRPqbrPS7qTh"
INTAKE_START = "2026-12-19T06:47:00+00:00"

def intake_feed(db):
    from collections import Counter
    from datetime import datetime, timezone
    from metrics.empower_ids import EMPOWER_PIPELINE_ID, GHL_STAGE_NAME
    from metrics.empower_linker import custom_field_map, enrollment_id_on_opp

    def iso(raw):
        try:
            d = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return d.astimezone(timezone.utc).isoformat() if d.tzinfo else ""
        except (TypeError, ValueError):
            return ""

    def clean(v):
        return str(v or "").strip()

    rows = []
    for snap in db.collection("ghl_opportunities_v2").where("pipelineId", "==", EMPOWER_PIPELINE_ID).stream():
        o = snap.to_dict()
        opp, cid = clean(o.get("id") or snap.id), clean(o.get("contactId"))
        if not all(re.fullmatch("[A-Za-z0-9_-]{1,80}", x) for x in (opp, cid)):
            continue
        rows.append((opp, cid, o))
    counts = Counter(cid for _, cid, _ in rows)
    ids = sorted(counts)
    contacts = {}
    for i in range(0, len(ids), 100):
        refs = [db.collection("ghl_contacts_v2").document(cid) for cid in ids[i:i+100]]
        for doc in db.get_all(refs, field_paths=["id", "firstName", "lastName", "name", "customFields", "dateUpdated", "updatedAt"]):
            if doc.exists:
                c = doc.to_dict()
                if not c.get("id") or c["id"] == doc.id:
                    contacts[doc.id] = c
    out = []
    for opp, cid, o in rows:
        contact = contacts.get(cid)
        created = iso(o.get("createdAt"))
        state = clean(o.get("status")).lower()
        if not contact or state not in ("open", "lost"):
            continue
        data = custom_field_map(contact.get("customFields"))
        status = data.get(APPLICATION_FIELD) or data.get("contact.application_status") or ""
        if status not in ("Interested-No Application", "Applied", "Not Interested"):
            status = ""
        if state == "lost" and status != "Not Interested":
            continue
        name = " ".join(filter(None, (clean(contact.get("firstName")), clean(contact.get("lastName"))))) or clean(contact.get("name"))
        if not name:
            name = clean(o.get("name"))
        updated = iso(contact.get("dateUpdated") or contact.get("updatedAt"))
        multiple = counts[cid] != 1
        fresh = bool(created and datetime.fromisoformat(created) >= datetime.fromisoformat(INTAKE_START))
        out.append(dict(opp=opp, name=name[:200] if fresh else "", created=created, fresh=fresh,
                        enrollment=enrollment_id_on_opp(o).upper(), stage=GHL_STAGE_NAME.get(o.get("pipelineStageId"), ""),
                        state=state, multiple=multiple, application=status, updated=updated))
    print("Homebase intake opportunities=%d contacts=%d eligible=%d new=%d formValues=%d" %
          (len(rows), len(contacts), len(out), sum(x['fresh'] for x in out), sum(bool(x['application']) for x in out)), file=sys.stderr)
    return sorted(out, key=lambda x: x['opp'])


class handler(BaseHTTPRequestHandler):
    def reply(self, status, data):
        raw = json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Vary", "Authorization")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if not allowed(self.headers.get("Authorization")):
            return self.reply(401, {"error": "unauthorized"})
        key = parse_qs(urlparse(self.path).query).get("snapshot", ["latest"])[0]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", key):
            return self.reply(400, {"error": "invalid_snapshot"})
        try:
            from empower_portal_ingest import get_db
            db = get_db()
            data = snapshot(db, key)
        except Exception:
            return self.reply(503, {"error": "source_unavailable"})
        if data is None:
            return self.reply(404, {"error": "no_snapshot"})
        if key == "latest" and self.headers.get("X-Homebase-Link") == "v1":
            try:
                data["linkHints"] = link_hints(db, data["projects"])
            except Exception:
                # A missing enrichment cannot block a reporting snapshot or authorize a link.
                print("Homebase link hints unavailable", file=sys.stderr)
        if key == "latest" and self.headers.get("X-Homebase-Intake") == "v1":
            try:
                data["intakeFeed"] = intake_feed(db)
            except Exception as exc:
                print("Homebase intake unavailable", type(exc).__name__, file=sys.stderr)
        return self.reply(200, data)

    def do_POST(self):
        return self.reply(405, {"error": "read_only"})

Handler = handler
