"""Persistent annotation-derived demonstrations, separate from source evidence and votes."""
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import re
import sqlite3
import time

from .annotation_contract import DIMENSIONS
from .contracts import canonical_json,sha256_json
from .memory_scope import normalize_scope,scope_allows

ROOT=Path(__file__).resolve().parents[1]
VERSION='annotated_review_experience_v1'
INSTRUCTION='''Use relevant annotated cases as demonstrations of how the annotator chose labels
and corrections. Apply that reasoning to the CURRENT statement and its source; do not copy an
answer by candidate ID or mistake surface similarity for the same meaning. Examine differences
in negation, conditions, referents and relation direction. Decide each axis separately: missing
formal mapping is not a false source claim. An include preference does not supply missing formal
IDs. Cite only CURRENT evidence IDs in the review. Previous case IDs and quotes are examples,
not current evidence or additional committee votes. Human-confirmed labels outrank GPT reference
labels. Genuine uncertainty in an annotation is an abstention, never a negative example.'''


def settings(config):
    memory=config.get('memory') or {};value=deepcopy(memory.get('experience') or {})
    value['enabled']=bool(memory.get('enabled',True) and value.get('enabled',False))
    return value


def store_for(config):
    value=settings(config)
    if not value['enabled']:return None
    path=Path(value.get('store_path','data/review_experience.sqlite3'))
    return ExperienceStore(path if path.is_absolute() else ROOT/path)


def tokens(text):
    text=str(text or '').lower()
    words=set(re.findall(r'[a-z]+(?:[._-][a-z]+)*|\d+(?:\.\d+)?',text))
    for run in re.findall(r'[\u4e00-\u9fff]+',text):words.update(run[i:i+2] for i in range(len(run)-1))
    return words


def features(candidate,quotes=()):
    triple=candidate.get('triple') or candidate
    expression=' '.join(str(triple.get(k) or '') for k in ('head','surface_relation','tail'))
    source=' '.join(str(q) for q in quotes)[:1600]
    relation=str(triple.get('surface_relation') or '').lower();qualifiers=triple.get('qualifiers') or {}
    tags=[]
    if qualifiers.get('polarity')=='negative' or re.search(r'不|非|无|未|\b(?:not|never|no)\b',relation):tags.append('negation')
    if qualifiers.get('condition') or re.search(r'若|如果|当.+时|\b(?:if|unless|provided that)\b',source,re.I):tags.append('condition')
    if re.search(r'式\s*[（(]?\d|\b(?:equation|formula|eq\.)\b',expression,re.I):tags.append('formula_reference')
    if re.search(r'定义|称为|\b(?:defined|called|denotes|refers to)\b',relation,re.I):tags.append('definition')
    if re.search(r'得到|推导|积分|\b(?:derive\w*|integrat\w*|obtained)\b',expression,re.I):tags.append('derivation_operation')
    if re.search(r'\b(?:can|may|might|usually|often)\b|可能|通常|往往',expression+' '+str(qualifiers.get('modality') or ''),re.I):tags.append('modality_or_frequency')
    if re.search(r'\b(?:and|or)\b|以及|及|和',str(triple.get('head',''))+' '+str(triple.get('tail','')),re.I):tags.append('compound_entity')
    if any(v=='unknown' for v in (triple.get('qualifier_status') or {}).values()):tags.append('unknown_qualifier')
    return {'tokens':sorted(tokens(expression+' '+source)),'tags':sorted(tags),
        'relation_id':triple.get('relation_id'),'negative':'negation' in tags,
        'condition':str(qualifiers.get('condition') or ''),'ontology_release_id':candidate.get('ontology_release_id')}


def make_case(candidate,bundle,labels,*,label_source,annotation_id,note='',expected_revision=None,
              evidence_ids=(),provenance=None,binding=None,check_labels=None):
    if label_source not in {'human_confirmed','gpt_preannotation'}:raise ValueError('only supplied annotations or confirmed feedback can teach experience')
    if not annotation_id:raise ValueError('annotation provenance ID required')
    if set(labels)-DIMENSIONS.keys():raise ValueError('unknown experience label dimension')
    labels={k:labels.get(k,'unresolved') for k in DIMENSIONS}
    if any(labels[k] not in DIMENSIONS[k] for k in DIMENSIONS):raise ValueError('invalid experience annotation label')
    items={e['evidence_id']:e for e in bundle.get('items',[]) if e.get('anchor_valid') is True}
    selected=list(dict.fromkeys(evidence_ids))
    if set(selected)-items.keys():raise ValueError('teacher evidence must belong to its own verified annotation packet')
    if not selected:
        from evidence.units import can_support
        selected=[eid for eid,e in items.items() if can_support(e)][:2]
    if not selected:raise ValueError('experience needs verified source context')
    record={'version':VERSION,'candidate':deepcopy(candidate),'evidence_bundle_hash':bundle.get('evidence_hash'),
        'evidence':[deepcopy(items[eid]) for eid in selected],'labels':labels,'label_source':label_source,
        'human_confirmed':label_source=='human_confirmed','annotation_id':annotation_id,'note':str(note),
        'expected_revision':deepcopy(expected_revision),'check_labels':deepcopy(check_labels or {}),
        'provenance':deepcopy(provenance or {}),'binding':deepcopy(binding or {}),
        'counts_as_current_source_evidence':False,'counts_as_vote':False}
    record['features']=features(candidate,[items[eid]['quote'] for eid in selected])
    record['case_id']='experience_'+sha256_json(record)[:32]
    return record


class ExperienceStore:
    def __init__(self,path):self.path=Path(path).resolve()

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        connection=sqlite3.connect(self.path,timeout=30);connection.row_factory=sqlite3.Row
        connection.execute('PRAGMA journal_mode=WAL');connection.execute('PRAGMA busy_timeout=30000')
        connection.executescript('''CREATE TABLE IF NOT EXISTS review_experiences(
            version INTEGER PRIMARY KEY AUTOINCREMENT,case_id TEXT NOT NULL UNIQUE,
            candidate_id TEXT NOT NULL,revision INTEGER NOT NULL,label_source TEXT NOT NULL,
            record_json TEXT NOT NULL,created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS experience_handoffs(
            episode_id TEXT PRIMARY KEY,candidate_id TEXT NOT NULL,revision INTEGER NOT NULL,
            audit_id TEXT NOT NULL,record_json TEXT NOT NULL,created_at REAL NOT NULL);''')
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:connection.close()

    def add(self,record):
        material={k:v for k,v in record.items() if k!='case_id'}
        if record.get('case_id')!='experience_'+sha256_json(material)[:32]:raise ValueError('experience content hash changed')
        if record.get('label_source') not in {'human_confirmed','gpt_preannotation'}:raise ValueError('automatic model votes cannot become teacher labels')
        if record.get('human_confirmed')!=(record['label_source']=='human_confirmed'):raise ValueError('teacher provenance flags conflict')
        with self.connect() as c:
            cursor=c.execute('INSERT OR IGNORE INTO review_experiences(case_id,candidate_id,revision,label_source,record_json,created_at) VALUES(?,?,?,?,?,?)',
                (record['case_id'],record['candidate']['candidate_id'],record['candidate']['revision'],record['label_source'],canonical_json(record),time.time()))
            row=c.execute('SELECT version FROM review_experiences WHERE case_id=?',(record['case_id'],)).fetchone()
            return {'case_id':record['case_id'],'version':row[0],'inserted':bool(cursor.rowcount)}

    def snapshot(self):
        with self.connect() as c:
            rows=c.execute('SELECT version,case_id FROM review_experiences ORDER BY version').fetchall()
        return {'version':max((r['version'] for r in rows),default=0),'case_count':len(rows),
            'corpus_hash':sha256_json([list(r) for r in rows])}

    def lookup(self,candidate,*,snapshot=None,scope=None,allow_gpt_reference=True,limit=3,max_bytes=12000,quotes=(),issue_type=None):
        if type(limit) is not int or not 0<=limit<=10:raise ValueError('invalid experience retrieval limit')
        if type(max_bytes) is not int or max_bytes<0:raise ValueError('invalid experience byte budget')
        scope=normalize_scope(scope);snapshot=snapshot or self.snapshot()
        target=features(candidate,quotes);latest={}
        with self.connect() as c:
            rows=c.execute('SELECT version,record_json FROM review_experiences WHERE version<=? ORDER BY version', (snapshot['version'],)).fetchall()
        for row in rows:
            record=json.loads(row['record_json']);teacher=record['candidate']
            if record.get('case_id')!='experience_'+sha256_json({k:v for k,v in record.items() if k!='case_id'})[:32]:
                raise ValueError('stored annotation experience content changed')
            if teacher['candidate_id']==candidate.get('candidate_id') or not scope_allows(scope,teacher):continue
            if record['label_source']=='gpt_preannotation' and not allow_gpt_reference:continue
            key=(teacher['candidate_id'],teacher['revision']);priority=(record['human_confirmed'],row['version'])
            if key not in latest or priority>latest[key][0]:latest[key]=(priority,record,row['version'])
        ranked=[]
        for _,record,version in latest.values():
            f=record['features'];a,b=set(target['tokens']),set(f['tokens']);tags=set(target['tags'])&set(f['tags'])
            lexical=len(a&b)/max(1,len(a|b));tag_score=len(tags)/max(1,len(set(target['tags'])|set(f['tags'])))
            same_relation=bool(target['relation_id'] and target['relation_id']==f['relation_id'])
            score=.55*lexical+.35*tag_score+.10*same_relation
            mismatches=[]
            if target['negative']!=f['negative']:score-=.15;mismatches.append('negation differs; do not transfer the label')
            if target['condition']!=f['condition'] and (target['condition'] or f['condition']):mismatches.append('conditions differ; reassess their scope')
            if not (tags or lexical>=.08 or same_relation) or score<.10:continue
            card=self.card(record,version)
            card.update(similarity=round(score,4),matched_features=sorted(tags),applicability_checks=mismatches,
                same_ontology_release=target['ontology_release_id']==f['ontology_release_id'])
            if issue_type:card['requested_issue']=issue_type
            ranked.append((score,record['human_confirmed'],version,card))
        ranked.sort(key=lambda r:(-r[0],-r[1],-r[2],r[3]['case_id']))
        cases=[]
        for *_,card in ranked:
            if len(cases)>=limit:break
            if len(canonical_json([*cases,card]).encode('utf-8'))<=max_bytes:cases.append(card)
        return {'version':VERSION,'snapshot':snapshot,'instruction':INSTRUCTION,'cases':cases,
            'examples_are_not_current_evidence':True,'candidate_self_label_excluded':True,
            'label_source_counts':dict(Counter(c['label_source'] for c in cases))}

    @staticmethod
    def card(record,version):
        triple=record['candidate']['triple']
        correction=record['expected_revision']
        if isinstance(correction,dict):
            correction={k:deepcopy(correction[k]) for k in
                ('head','surface_relation','tail','qualifiers','qualifier_status') if k in correction}
        else:correction=str(correction or '')[:550]
        return {'case_id':record['case_id'],'memory_version':version,'label_source':record['label_source'],
            'human_confirmed':record['human_confirmed'],'example':{k:deepcopy(triple.get(k)) for k in
                ('head','surface_relation','tail','qualifiers','qualifier_status')},
            'annotator_labels':deepcopy(record['labels']),'check_labels':deepcopy(record['check_labels']),
            'reason':record['note'][:550],'suggested_correction':correction,
            'example_source_quotes':[e['quote'][:300] for e in record['evidence'][:2]],
            'formal_mapping_reusable':False,'complete_case_saved':True}

    def record_handoff(self,repository,candidate,audit_id,outcome):
        from .repository import NotFoundError
        with self.connect() as c:
            teachers=c.execute('SELECT case_id,record_json FROM review_experiences WHERE candidate_id=? AND revision=? ORDER BY version DESC',
                (candidate['candidate_id'],candidate['revision'])).fetchall()
        matches=[r for r in teachers if sha256_json(json.loads(r['record_json'])['candidate'])==sha256_json(candidate)]
        record={'candidate_id':candidate['candidate_id'],'revision':candidate['revision'],'candidate_hash':sha256_json(candidate),
            'audit_id':audit_id,'source_database':str(repository.database_path),'teacher_case_ids':[r['case_id'] for r in matches],
            'status':'annotation_linked' if matches else 'awaiting_annotation','outcome':deepcopy(outcome),
            'new_truth_label_created':False,'reference_scope':'original annotation packet only; not a label for new source or revised versions'}
        record['annotation_comparison']={'status':'awaiting_annotation'}
        if matches:
            teachers=[json.loads(r['record_json']) for r in matches]
            teacher=next((r for r in teachers if r['human_confirmed']),teachers[0])
            try:
                audit=repository.get_audit(candidate['candidate_id'],audit_id)
                proposal=next(p for p in audit['rounds'] if sha256_json(p['candidate'])==sha256_json(candidate) and
                    p['evidence_bundle']['evidence_hash']==teacher['evidence_bundle_hash'])
                votes=[v for v in audit['votes'] if v['proposal_digest']==proposal['proposal_digest']]
                rows={}
                for axis,label in teacher['labels'].items():
                    if label=='unresolved':continue
                    opinions={v['voter_id']:vote_label(v,axis) for v in votes}
                    rows[axis]={'annotator_choice':label,'model_choices':opinions,
                        'different_choices':[k for k,v in opinions.items() if v is not None and v not in {'unresolved',label}],
                        'abstentions':[k for k,v in opinions.items() if v=='unresolved'],
                        'not_judged':[k for k,v in opinions.items() if v is None]}
                record['annotation_comparison']={'status':'compared_original_packet','teacher_case_id':teacher['case_id'],
                    'label_source':teacher['label_source'],'axes':rows,'annotator_reason':teacher['note'],
                    'suggested_correction':teacher['expected_revision'],'original_votes_changed':False}
            except (LookupError,ValueError,AttributeError,StopIteration,NotFoundError):
                record['annotation_comparison']={'status':'annotation_linked_without_matching_original_ballot',
                    'teacher_case_id':teacher['case_id']}
        record['episode_id']='handoff_'+sha256_json([str(repository.database_path),audit_id,candidate['candidate_id'],candidate['revision']])[:32]
        with self.connect() as c:
            c.execute('INSERT INTO experience_handoffs VALUES(?,?,?,?,?,?) ON CONFLICT(episode_id) DO UPDATE SET record_json=excluded.record_json',
                (record['episode_id'],candidate['candidate_id'],candidate['revision'],audit_id,canonical_json(record),time.time()))
        return {k:record[k] for k in ('episode_id','status','teacher_case_ids','new_truth_label_created')}


def retrieve(config,candidate,*,snapshot=None,scope=None,quotes=(),issue_type=None):
    if normalize_scope(scope)['mode']=='disabled':return {}
    store=store_for(config)
    if store is None:return {}
    options=settings(config)
    return store.lookup(candidate,snapshot=snapshot,scope=scope,quotes=quotes,issue_type=issue_type,
        allow_gpt_reference=options.get('allow_gpt_reference',False),limit=int(options.get('max_cases',3)),
        max_bytes=int(options.get('max_input_bytes',12000)))


def vote_label(vote,axis):
    if axis not in {'source_support','expression_status','mapping_status','knowledge_scope'}:return None
    if vote.get('response_status')!='ok':return None
    if axis=='source_support':return vote.get('source_support') or 'unresolved'
    if axis=='expression_status':return {'faithful':'faithful','needs_revision':'needs_revision',
        'normalization_required':'needs_revision'}.get(vote.get('expression_status'),'unresolved')
    if axis=='mapping_status':return {'matched':'correct','unassigned':'unassigned','not_covered':'unassigned',
        'incompatible':'incorrect','candidate_mapping_error':'incorrect'}.get((vote.get('mapping') or {}).get('status'),'unresolved')
    if axis=='knowledge_scope':return vote.get('knowledge_scope') or 'unresolved'
    return None


def learn_handoff(config,repository,candidate,audit_id,outcome):
    store=store_for(config)
    if store is None or not settings(config).get('learn_on_handoff',True):return {'status':'disabled'}
    return store.record_handoff(repository,candidate,audit_id,outcome)


def attach_handoff(config,repository,candidate,audit_id,result):
    try:
        learned=learn_handoff(config,repository,candidate,audit_id,
            {k:(result.get('review_outcome') or {}).get(k) or result.get(k) for k in
                ('required_human_action','semantic_status','technical_status','recommendation','stop_reason','status')})
    except Exception as exc:learned={'status':'experience_write_failed','error':str(exc)}
    if learned['status']!='disabled':
        repository.update_audit_context(audit_id,{'experience_learning':learned})
        result['experience_learning']=learned
    return result


def learn_annotation(config,candidate,proposal,annotation):
    store=store_for(config)
    if store is None:return {'status':'disabled'}
    if annotation.get('adjudication_status')!='resolved':return {'status':'awaiting_confirmed_annotation'}
    detail=annotation['adjudication']
    case=make_case(candidate,proposal['evidence_bundle'],annotation['adjudicated_label'],label_source='human_confirmed',
        annotation_id=annotation['annotation_hash'],note=detail.get('note',''),expected_revision=annotation.get('expected_revision'),
        evidence_ids=[*annotation.get('supporting_evidence_ids',[]),*annotation.get('counter_evidence_ids',[])],
        provenance={'reviewer':detail['reviewer'],'annotated_at':detail['annotated_at']},binding=annotation['binding'])
    return {'status':'learned',**store.add(case)}


def learn_feedback(config,repository,event):
    store=store_for(config)
    if store is None:return {'status':'disabled'}
    if event.get('label_source')!='human_confirmed' or event.get('labels',{}).get('adjudication_status')=='pending':
        return {'status':'awaiting_confirmed_annotation'}
    candidate=repository.get_revision(event['candidate_id'],event['revision']);labels=event.get('labels') or {}
    mapped={k:labels[k] for k in DIMENSIONS if isinstance(labels.get(k),str) and labels[k] in DIMENSIONS[k]}
    if labels.get('triple_correct') in (0,1):mapped.setdefault('expression_status','faithful' if labels['triple_correct']==1 else 'needs_revision')
    if labels.get('relation_mapping_correct') in (0,1):mapped.setdefault('mapping_status','correct' if labels['relation_mapping_correct']==1 else 'incorrect')
    if event['action'] in {'accept','accept_corrected'}:mapped.setdefault('admission_preference','include')
    elif event['action']=='reject':mapped.setdefault('admission_preference','exclude')
    elif event['action']=='modify':mapped.setdefault('admission_preference','revise')
    if not mapped:return {'status':'no_resolved_axis_label'}
    corrected=None
    if event.get('new_revision') is not None:
        corrected=repository.get_revision(event['candidate_id'],event['new_revision'])['triple']
    bundle={'items':candidate.get('evidence_items') or [],'evidence_hash':None}
    from .repository import NotFoundError
    audit=None
    if event.get('audit_id'):
        # An explicit binding must never silently switch to a different audit.
        audit=repository.get_audit(candidate['candidate_id'],event['audit_id'])
    elif hasattr(repository,'get_audit'):
        try:audit=repository.get_audit(candidate['candidate_id'],revision=candidate['revision'])
        except NotFoundError:pass
    if audit:
        proposal=next((p for p in reversed(audit.get('rounds') or [])
            if sha256_json(p.get('candidate'))==sha256_json(candidate) and p.get('evidence_bundle')),None)
        if proposal:bundle=proposal['evidence_bundle']
    case=make_case(candidate,bundle,mapped,label_source='human_confirmed',annotation_id=event['event_id'],
        note=event.get('comment') or event.get('reason_code') or '',expected_revision=corrected,
        evidence_ids=event.get('evidence_ids') or [],
        provenance={'reviewer':event.get('reviewer'),'annotated_at':event.get('created_at')})
    return {'status':'learned',**store.add(case)}
