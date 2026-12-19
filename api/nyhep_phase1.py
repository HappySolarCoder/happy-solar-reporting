"""Reporting contract and atomic Firestore writes for the isolated Phase 1 candidate."""
import datetime as dt
import hashlib
import json
import re
from collections import Counter

QUEUE = 'nyhep_empower_post_commit'
FLAGS = ('missing_program','unrecognized_program','outside_program_active','outside_program_inactive',
         'missing_todo_step','step_todo_conflict','disappeared_enrollment')
OUTSIDE = ('comfort home','gjgny loan workflow')
FIELDS = 'id customer city county enrolled status step stepStatus onTodo due initialProcess tier installer program projectType todoStep'.split()
HIDDEN = 'lastSeenSnapshot firstMissingSnapshot lastSeenStep'.split()
SNAPSHOT = re.compile(r'\d{4}-\d{2}-\d{2}_(?:am|pm|eod)(?:_r(?:[2-9]|[1-9][0-9]+))?')
def norm(v):
    return ' '.join((v or '').lower().split())

def encode(v):
    return json.dumps(v, sort_keys=True, separators=(',',':'), ensure_ascii=False, allow_nan=False)

class Guard(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code

def valid_id(row):
    if not isinstance(row,dict): raise Guard(400,'malformed_row')
    k = row.get('id')
    if k is None or (isinstance(k,str) and not k.strip()): raise Guard(400,'missing_id')
    if not isinstance(k,str): raise Guard(400,'non_string_id')
    if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9._/-]{0,79}', k): raise Guard(400,'invalid_id')
    return k

def flags(row):
    p = norm(row.get('program'))
    if not p: out=['missing_program']
    elif p in OUTSIDE:
        out=['outside_program_inactive' if norm(row.get('status')) in ('closed','cancelled') else 'outside_program_active']
    elif p!='empower+': out=['unrecognized_program']
    else: out=[]
    if row.get('onTodo'):
        step=norm(row.get('todoStep'))
        if not step: out.append('missing_todo_step')
        elif step!=norm(row.get('step')): out.append('step_todo_conflict')
    return out

def clean(row,hidden):
    data={k:row[k] for k in FIELDS + (HIDDEN if hidden else []) if k in row}
    if any(v is not None and not isinstance(v,str) for k,v in data.items() if k!='onTodo'):
        raise Guard(400,'malformed_field')
    if not hidden and (row.get('hidden') or row.get('isVisibleInExport') is False):
        raise Guard(400,'hidden_in_visible_rows')
    if not hidden and (type(row.get('onTodo')) is not bool or not norm(row.get('status')) or not norm(row.get('step'))):
        raise Guard(400,'incomplete_row')
    if hidden:
        data.update(hidden=True,isVisibleInExport=False,hiddenNextUnknown=True)
        data['step']=data.get('lastSeenStep') or ''
        data['validationFlags']=['disappeared_enrollment']
    else:
        data['validationFlags']=flags(data)
    return data

def counts(visible,hidden):
    buckets=Counter(x for r in visible+hidden for x in r['validationFlags'])
    review=sum(any(f!='outside_program_inactive' for f in r['validationFlags']) for r in visible)
    n=len(visible)
    h=len(hidden)
    clean_count=sum(not r['validationFlags'] for r in visible)
    summary=dict(totalVisibleRows=n,visibleReviewFlaggedRows=review,visibleInfoFlaggedRows=n-review-clean_count,
                 visibleCleanRows=clean_count,carriedForwardHiddenRows=h,hiddenReviewFlaggedRows=h,
                 totalReviewFlaggedRows=review+h,byFlag={x:buckets[x] for x in FLAGS})
    status=Counter(norm(r['status']) for r in visible)
    reconciliation=dict(visibleTotal=n,open=status['open'],closed=status['closed'],cancelled=status['cancelled'],
        onTodo=sum(r['onTodo'] for r in visible),empowerPlus=sum(norm(r.get('program'))=='empower+' for r in visible),
        outsidePrograms=sum(norm(r.get('program')) in OUTSIDE for r in visible),carriedForwardHidden=h,storedTotalIncludingHidden=n+h)
    return summary,reconciliation

def stamp(s):
    if not isinstance(s,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z',s):
        raise Guard(400,'invalid_captured_at_utc')
    try: return dt.datetime.fromisoformat(s[:-1]+'+00:00')
    except ValueError: raise Guard(400,'invalid_captured_at_utc')
def fingerprint(payload):
    # Six-field transport agreement with the isolated collector. Validation remains server-side.
    canonical={k:payload[k] for k in ('snapshot','projects','completeExport')}
    for k,default in [('hiddenProjects',[]),('changes',[]),('validationSummary',{})]:
        canonical[k]=payload.get(k,default)
    return hashlib.sha256(encode(canonical).encode()).hexdigest()

from metrics import nyhep_stage_events as timeline, nyhep_rejected as rejected
from metrics.empower_portal_metrics import contains_forbidden_keys

def check(d,h):
    def private(x):
        if isinstance(x,dict):
            return any(re.sub('[^a-z]','',k.lower()) in {
                'address','street','unit','state','zip','zipcode','utility','installationstreet','installationstreetaddress',
                'serviceprovider','workbookpairsha','privatefieldsha'} or private(v) for k,v in x.items())
        return isinstance(x,list) and any(private(v) for v in x)
    if private(d) or contains_forbidden_keys(d):raise Guard(422,'private_fields')
    if any(k in d for k in ('dropOverride','dropOverrideToken','workspace')):raise Guard(403,'override_disabled')
    sid=d.get('snapshot')
    if not isinstance(sid,str) or not SNAPSHOT.fullmatch(sid):raise Guard(400,'snapshot')
    capture=stamp(d.get('capturedAtUtc'))
    if capture>dt.datetime.now(dt.timezone.utc)+dt.timedelta(minutes=1):raise Guard(400,'future_capture')
    if not isinstance(d.get('checkedAt'),str) or not d['checkedAt'].strip():raise Guard(400,'checked_at')
    visible,hidden=d.get('projects'),d.get('hiddenProjects')
    if d.get('completeExport') is not True or not isinstance(visible,list) or not visible or not isinstance(hidden,list):
        raise Guard(422,'incomplete_export')
    if not isinstance(d.get('changes'),list) or not isinstance(d.get('validationSummary'),dict):raise Guard(400,'format')
    allowed=set(FIELDS)|{'validationFlags'}
    carried_allowed=allowed|set(HIDDEN)|{'hidden','isVisibleInExport','hiddenNextUnknown','note'}
    for rows,fields in [(visible,allowed),(hidden,carried_allowed)]:
        for row in rows:
            valid_id(row)
            if set(row)-fields:raise Guard(422,'unexpected_project_field')
            fl=row.get('validationFlags',[])
            if not isinstance(fl,list) or any(k not in FLAGS for k in fl):raise Guard(400,'invalid_flags')
            if any(isinstance(v,(dict,list)) for k,v in row.items() if k!='validationFlags'):
                raise Guard(422,'unexpected_nested_field')
    if any(not isinstance(x,dict) or set(x)-{'id','customer','change'} or
           any(not isinstance(v,str) for v in x.values()) for x in d['changes']):
        raise Guard(422,'invalid_changes')
    vs=d['validationSummary']
    if (set(vs)-{'totalVisibleRows','visibleReviewFlaggedRows','visibleInfoFlaggedRows','visibleCleanRows',
            'carriedForwardHiddenRows','hiddenReviewFlaggedRows','totalReviewFlaggedRows','byFlag'}
        or any(type(v) is not int for k,v in vs.items() if k!='byFlag')
        or not isinstance(vs.get('byFlag',{}),dict)
        or any(k not in FLAGS or type(v) is not int for k,v in vs.get('byFlag',{}).items())):
        raise Guard(422,'invalid_summary')
    seen=set()
    for raw in visible+hidden:
        eid=valid_id(raw).upper()
        if eid in seen:raise Guard(400,'duplicate_id')
        seen.add(eid)
    projects=[clean(p,False) for p in visible]
    carried=[clean(p,True) for p in hidden]
    try:sha=fingerprint(d)
    except (TypeError,ValueError):raise Guard(400,'canonical_json')
    if d.get('payloadSha256')!=sha or h.get('X-Payload-Sha256')!=sha or h.get('Idempotency-Key')!=sid+':'+sha:
        raise Guard(400,'identity_mismatch')
    return sid,capture,sha,projects,carried

def submit(db,d,identity,api):
    sid,capture,sha,projects,hidden=identity
    def answer(fresh):
        return dict(ok=True,snapshot=sid,payloadSha256=sha,written=fresh,deduplicated=not fresh,noOp=not fresh)
    def read(s):
        return (s.to_dict() or {}) if s.exists else {}
    latest=db.collection(api.LATEST_COLLECTION).document(api.LATEST_DOC_ID)
    archive=db.collection(api.SNAPSHOT_COLLECTION).document(sid)
    registry=db.collection(rejected.REGISTRY_COLLECTION).document(rejected.REGISTRY_DOC_ID)
    base=latest.get()
    previous=read(base)
    old=archive.get()
    if old.exists:
        if read(old).get('payloadSha256')!=sha:raise Guard(409,'snapshot_conflict')
        return answer(False)
    if previous:
        prev_stamp=previous.get('capturedAtUtc') or previous.get('updatedAt')
        if not prev_stamp:raise Guard(409,'uncertified_prior')
        if capture<=stamp(prev_stamp):raise Guard(409,'stale')
        if previous.get('snapshot')==sid:raise Guard(409,'latest_conflict')
    oldrows=previous.get('projects',[])
    if len(projects)*10<7*sum(not p.get('hidden') for p in oldrows):raise Guard(422,'row_drop')
    # Preserve earlier hidden rows without inferring another stage or closing a milestone.
    known={p['id'].upper() for p in projects+hidden}
    for p in oldrows+previous.get('hiddenProjects',[]):
        if p['id'].upper() not in known:
            hidden.append(clean(dict(p,lastSeenSnapshot=p.get('lastSeenSnapshot') or previous['snapshot'],
                lastSeenStep=p.get('lastSeenStep') or p['step'],firstMissingSnapshot=p.get('firstMissingSnapshot') or sid),True))
            known.add(p['id'].upper())
    summary,totals=counts(projects,hidden)
    cleaned=api.validate_payload(d)
    if not cleaned:raise Guard(400,'invalid_body')
    current=api._computed_history_entry(cleaned)
    now=dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00','Z')
    core=dict(current,projects=projects,hiddenProjects=hidden,updatedAt=now,completeExport=True,
              capturedAtUtc=d['capturedAtUtc'],payloadSha256=sha,validationSummary=summary,reconciliation=totals)
    history=api.merge_history(previous.get('history',[]),[],current)
    doc=dict(core,history=history)
    # Keep original six fields as a separate, immutable observation. No PM edits here.
    raw={k:d[k] for k in ('snapshot','completeExport','projects','hiddenProjects','changes','validationSummary')}
    rawref=db.collection('nyhep_empower_portal_raw').document(sid)
    reg=registry.get()
    entries=rejected.update_registry(read(reg).get('entries',{}),projects+hidden,sid)
    regdoc=rejected.registry_for_storage(entries,sid,now)
    # Reuse the reporting service's genuine event schema. Skip absent enrollments entirely.
    active=timeline.load_open_events(db)
    visible_ids={p['id'] for p in projects}
    before={k:v for k,v in active.items() if k in visible_ids}
    _,changed=timeline.apply_snapshot(before,projects,sid,d['checkedAt'])
    if len(changed)>490:raise Guard(422,'oversize_batch')
    batch=db.batch()
    batch.create(archive,core)
    # A committed export always has exactly one durable follow-up, even after a lost HTTP reply.
    ticket = db.collection(QUEUE).document(sid + '_' + sha)
    batch.create(ticket, dict(snapshot=sid, payloadSha256=sha, capturedAtUtc=d['capturedAtUtc'],
                              pending=True, state='queued'))
    batch.create(rawref,dict(raw,capturedAtUtc=d['capturedAtUtc'],payloadSha256=sha))
    def guarded(ref,snap,value):
        if snap.exists:batch.update(ref,value,option=db.write_option(last_update_time=snap.update_time))
        else:batch.create(ref,value)
    guarded(latest,base,doc)
    guarded(registry,reg,regdoc)
    for key,body in changed:batch.set(db.collection(timeline.COLLECTION).document(key),body)
    try:batch.commit()
    except Exception:
        saved=archive.get()
        if saved.exists:
            if read(saved).get('payloadSha256')==sha:return answer(False)
            raise Guard(409,'snapshot_conflict')
        if latest.get().update_time!=base.update_time:raise Guard(409,'concurrent_snapshot')
        raise
    return dict(answer(True),updatedAt=now,historyCount=len(history),hiddenSteps=len(hidden),eventWrites=len(changed))
