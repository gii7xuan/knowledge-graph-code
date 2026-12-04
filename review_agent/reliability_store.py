"""Human packet-bound reliability events; immutable snapshots for new batches."""
from copy import deepcopy
import logging
import time

from .contracts import sha256_json
from .experience import vote_label
from .scope_policy import classification_decision

AXES={'source':'source_support','expression':'expression_status','mapping':'mapping_status','scope':'knowledge_scope'}
DECISIVE={'source':{'supported','contradicted'},'expression':{'faithful','needs_revision'},
          'mapping':{'correct','incorrect'},'scope':{'include','exclude'}}


def initialize_reliability_tables(c):
    statements='''CREATE TABLE IF NOT EXISTS reliability_teachers(
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, teacher_id TEXT NOT NULL UNIQUE,
        candidate_id TEXT NOT NULL, revision INTEGER NOT NULL, audit_id TEXT NOT NULL,
        kind TEXT NOT NULL, partition TEXT NOT NULL, content_hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS model_reliability_events(
        event_key TEXT PRIMARY KEY, feedback_event_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL, revision INTEGER NOT NULL, audit_id TEXT NOT NULL,
        voter_id TEXT NOT NULL, model_identity TEXT NOT NULL, model_family TEXT NOT NULL,
        axis TEXT NOT NULL, model_label TEXT NOT NULL, human_label TEXT NOT NULL,
        outcome_kind TEXT NOT NULL, correct_delta INTEGER NOT NULL, evaluated_delta INTEGER NOT NULL,
        sample_source TEXT NOT NULL, created_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_reliability_lookup ON model_reliability_events
        (voter_id,model_identity,model_family,axis);'''
    for statement in statements.split(';'):
        if statement.strip():c.execute(statement)


def scope_action(label,policy):
    if not label or label=='unresolved':return None
    result=classification_decision(label,True,policy).get('status')
    return result if result in DECISIVE['scope'] else None


def derive_human_axis_truth(event,*,scope_policy=None,guard_passed=False):
    labels=event.get('labels') or {}
    if labels.get('adjudication_status')=='pending':return {}
    truth={a:labels.get(f) for a,f in AXES.items() if a!='scope' and labels.get(f) in DECISIVE[a]}
    for axis,field,positive,negative in (
        ('expression','triple_correct','faithful','needs_revision'),
        ('mapping','relation_mapping_correct','correct','incorrect')):
        if axis not in truth and type(labels.get(field)) is int and labels[field] in (0,1):
            truth[axis]=positive if labels[field] else negative
    # Administrative actions and ontology guard results cannot manufacture semantic truth.
    if 'source' not in truth and event.get('reason_code')=='SOURCE_CONTRADICTS':truth['source']='contradicted'
    scope=scope_action(labels.get('knowledge_scope'),scope_policy)
    if scope:truth['scope']=scope
    return truth


def score_pair(axis,model,human):
    if model==human:return 'match',1,1
    positive={'source':'supported','expression':'faithful','mapping':'correct','scope':'include'}
    return ('false_positive',0,3 if axis=='source' else 2) if model==positive[axis] else ('false_negative',0,1)


def record_reliability_from_feedback(repository,event,*,partition='development',sample_source='human_feedback',proposal_digest=None):
    if event.get('label_source')!='human_confirmed':return {'status':'skipped','reason':'non_human_label'}
    if partition not in {'train','development'}:return {'status':'skipped','reason':'ineligible_partition'}
    from .repository import NotFoundError
    try:
        audit=(repository.get_audit(event['candidate_id'],event['audit_id']) if event.get('audit_id') else
               repository.get_audit(event['candidate_id'],revision=event['revision']))
    except NotFoundError:return {'status':'skipped','reason':'audit_not_found'}
    context=audit.get('context') or {}
    partitions=[context.get('partition'),context.get('dataset_split'),context.get('reliability_partition'),
                (context.get('experiment_profile') or {}).get('partition')]
    if any(p and p not in {'train','development','learning','production'} for p in partitions):
        return {'status':'skipped','reason':'ineligible_partition'}
    candidate=repository.get_revision(event['candidate_id'],event['revision'])
    proposals=[p for p in audit.get('rounds',[]) if sha256_json(p.get('candidate'))==sha256_json(candidate)
               and (not proposal_digest or p.get('proposal_digest')==proposal_digest)]
    if not proposals:return {'status':'skipped','reason':'matching_round_not_found'}
    proposal=proposals[-1];policy=proposal.get('review_scope_policy')
    truth=derive_human_axis_truth(event,scope_policy=policy)
    votes=[v for v in audit.get('votes',[]) if v.get('response_status')=='ok'
           and v.get('proposal_digest')==proposal.get('proposal_digest') and v.get('round_id')==proposal.get('round_id')]
    members={m['id']:m for m in proposal.get('committee_members',[])}
    rows=[]
    for vote in votes:
        voter=vote.get('voter_id');member=members.get(voter)
        if not member:continue
        identity=str(member.get('model_identity') or member.get('model_id') or '').strip().casefold()
        family=member.get('model_family')
        actual=str(vote.get('model_identity') or vote.get('model_id') or '').strip().casefold()
        if not identity or not family or actual!=identity or vote.get('model_family')!=family:continue
        for axis,human in truth.items():
            model=vote_label(vote,AXES[axis])
            if axis=='scope':model=scope_action(model,policy)
            if model not in DECISIVE[axis]:continue
            outcome,correct,evaluated=score_pair(axis,model,human)
            rows.append((voter,identity,family,axis,model,human,outcome,correct,evaluated))
    teacher=str(event['event_id']);kind='annotation' if sample_source=='structured_annotation' else 'feedback'
    content_hash=sha256_json([event,proposal['proposal_digest'],partition])
    with repository.transaction(immediate=True) as c:
        initialize_reliability_tables(c)
        prior=c.execute('SELECT content_hash FROM reliability_teachers WHERE teacher_id=?',(teacher,)).fetchone()
        if prior and prior[0]!=content_hash:raise ValueError('reliability teacher content changed')
        c.execute('INSERT OR IGNORE INTO reliability_teachers(teacher_id,candidate_id,revision,audit_id,kind,partition,content_hash) VALUES(?,?,?,?,?,?,?)',
                  (teacher,event['candidate_id'],event['revision'],audit['audit_id'],kind,partition,content_hash))
        inserted=0
        for row in rows:
            key=sha256_json([teacher,audit['audit_id'],row[0],row[3]])
            cur=c.execute('INSERT OR IGNORE INTO model_reliability_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (key,teacher,event['candidate_id'],event['revision'],audit['audit_id'],*row,sample_source,time.time()))
            inserted+=max(0,cur.rowcount)
    return {'status':'recorded','inserted':inserted,'axes':sorted(truth),'scored_opinions':len(rows)}


def build_reliability_snapshot(repository,validators,*,window_size=200,partition='development'):
    if type(window_size) is not int or not 10<=window_size<=10000:raise ValueError('invalid reliability window')
    if partition not in {'train','development'}:raise ValueError('invalid reliability partition')
    models={};selected=[]
    with repository.transaction(immediate=True) as c:
        initialize_reliability_tables(c)
        # A later annotation/active feedback replaces the entire earlier packet label.
        teachers=c.execute('''SELECT t.* FROM reliability_teachers t WHERE partition=? AND
            (kind='annotation' OR EXISTS(SELECT 1 FROM review_events e WHERE e.event_id=t.teacher_id AND e.active=1))
            ORDER BY sequence DESC''',(partition,)).fetchall()
        latest={}
        for t in teachers:latest.setdefault((t['candidate_id'],t['revision'],t['audit_id']),t['teacher_id'])
        active=set(latest.values())
        for member in validators:
            voter=member['id'];identity=str(member.get('model_identity') or member.get('model_id') or '').strip().casefold()
            family=member.get('model_family')
            if not identity or not family:continue
            stats={}
            for axis in AXES:
                rows=c.execute('''SELECT e.*,t.sequence FROM model_reliability_events e
                    JOIN reliability_teachers t ON t.teacher_id=e.feedback_event_id
                    WHERE e.voter_id=? AND e.model_identity=? AND e.model_family=? AND e.axis=? AND t.partition=?
                    ORDER BY t.sequence DESC,e.event_key''',(voter,identity,family,axis,partition)).fetchall()
                rows=[r for r in rows if r['feedback_event_id'] in active][:window_size]
                if rows:
                    stats[axis]={'correct':sum(r['correct_delta'] for r in rows),'evaluated':sum(r['evaluated_delta'] for r in rows)}
                    selected.extend(r['event_key'] for r in rows)
            if stats:models[voter]={'model_identity':identity,'model_family':family,'axes':stats}
    version='rel_'+sha256_json([partition,window_size,sorted(selected),models])[:24] if selected else 'cold_start'
    return {'data_version':version,'partition':partition,'models':models}


def feedback_partition(config):
    value=(config.get('experiment_profile') or {}).get('partition','development')
    return 'development' if value=='learning' else value


def update_from_feedback(config,repository,event,**kwargs):
    try:return record_reliability_from_feedback(repository,event,partition=feedback_partition(config),**kwargs)
    except Exception as exc:
        logging.getLogger(__name__).warning('Reliability write failed for event %s',event.get('event_id'),exc_info=True)
        return {'status':'reliability_write_failed','error':str(exc),'feedback_committed':True}


def freeze_batch_reliability(repository,config,validators):
    result=deepcopy(config);p=result.get('vote_weighting') or {}
    if p.get('mode') in {'static','dynamic'} and p.get('auto_load_reliability',False):
        partition=feedback_partition(config)
        if partition not in {'train','development'}:raise ValueError('automatic reliability requires train/development partition')
        p['reliability']=build_reliability_snapshot(repository,validators,
            window_size=p.get('reliability_window_size',200),partition=partition)
    return result
