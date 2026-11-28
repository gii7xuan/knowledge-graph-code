"""Build/retrieve annotation experience and learn handoffs, without model calls."""
import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from review_agent.contracts import sha256_json
from review_agent.experience import ExperienceStore,make_case
from review_agent.repository import ReviewRepository

ROOT=Path(__file__).resolve().parents[1]
DEFAULT_STORE=ROOT/'data/review_experience.sqlite3'
DEFAULT_ANNOTATIONS=ROOT/'outputs/preannotation_followup_20261118/ai_preannotations.json'
DEFAULT_INPUTS=ROOT/'outputs/gpt40_five_group_20261119_frozen/model_inputs.json'
DEFAULT_QUEUE=ROOT/'outputs/gpt40_five_group_20261119_human_handoff_final/agent_human_review_queue.json'


def read(path):return json.loads(Path(path).read_text(encoding='utf-8'))


def historical_database(row):
    """Follow recorded resume provenance, and bind the actual audit, not a guessed file."""
    from .review_samples import ReadOnlyRepository
    from review_agent.repository import NotFoundError
    case='case_'+format(int(row['sample_id'].rsplit('-',1)[1]),'02d')
    pending=[Path(row['request_audit_source'])];seen=set();databases=[]
    while pending:
        folder=pending.pop(0).resolve()
        if folder in seen or not folder.is_relative_to(ROOT/'outputs'):continue
        seen.add(folder)
        databases.extend(folder/case/name for name in ('agent.sqlite3','common.sqlite3'))
        protocol=folder/'protocol.json'
        if protocol.exists():
            material=read(protocol)
            for key in ('resume','continuation'):
                prior=material.get(key) or {}
                if prior.get('prior_directory'):pending.append(Path(prior['prior_directory']))
                for path in prior.get('database_sha256',{}):
                    path=Path(path);path=path if path.is_absolute() else ROOT/path
                    if path.parent.name==case and path.name in {'agent.sqlite3','common.sqlite3'}:databases.append(path)
    for path in dict.fromkeys(databases):
        if not path.exists():continue
        repository=ReadOnlyRepository(path)
        try:audit=repository.get_audit(row['candidate_id'],row['recorded_prediction'].get('audit_id'))
        except NotFoundError:continue
        return repository,audit['audit_id']
    return None


def build(store,annotations=DEFAULT_ANNOTATIONS,inputs=DEFAULT_INPUTS,handoff_queue=DEFAULT_QUEUE):
    annotations=Path(annotations).resolve();inputs=Path(inputs).resolve()
    data=read(annotations);samples={s['sample_id']:s for s in read(inputs)}
    source_hash=hashlib.sha256(annotations.read_bytes()).hexdigest()
    if data.get('label_source')!='ai_preannotation':raise ValueError('this importer expects the user-supplied GPT preannotations')
    cases=[]
    for row in data['annotations']:
        sample=samples.get(row['sample_id'])
        if not sample or row['binding']!=sample['reference_binding']:raise ValueError('annotation is not bound to the original frozen packet')
        candidate=sample['candidate'];bundle=sample['initial_evidence_bundle']
        if (sha256_json(candidate)!=row['binding']['candidate_content_hash'] or bundle['evidence_hash']!=row['binding']['evidence_hash']):
            raise ValueError('annotation candidate or original evidence changed')
        raw=row['raw_annotation']
        case=make_case(candidate,bundle,raw['labels'],label_source='gpt_preannotation',annotation_id=sha256_json(row),
            note=raw.get('note',''),expected_revision=raw.get('expected_revision') or raw.get('expected_revision_text'),
            evidence_ids=[*raw.get('supporting_evidence_ids',[]),*raw.get('counter_evidence_ids',[])],binding=row['binding'],
            provenance={'source_path':str(annotations),'source_sha256':source_hash,'sample_id':row['sample_id'],
                'reviewer':raw.get('reviewer'),'annotated_at':raw.get('annotated_at'),
                'authorization':'user requested annotation-derived experience learning','human_gold':False})
        cases.append((row['sample_id'],case))
    imported=[{'sample_id':sample_id,**store.add(case)} for sample_id,case in cases]
    linked=[]
    if handoff_queue and Path(handoff_queue).exists():
        for row in read(handoff_queue):
            candidate=row['candidate']
            if candidate['candidate_id'] not in {s['candidate']['candidate_id'] for s in samples.values()}:continue
            found=historical_database(row)
            if found is None:continue
            repository,audit_id=found
            linked.append(store.record_handoff(repository,candidate,audit_id,
                {'reason':row.get('reason'),'technical_failure':row.get('technical_failure'),'historical_queue':str(handoff_queue)}))
    result={'version':'annotation_experience_bootstrap_v1','partition':'learning','source_annotations':str(annotations),
        'initial_cases':len(imported),'new_cases':sum(r['inserted'] for r in imported),
        'source_labels':'gpt_preannotation','human_gold_count':0,'historical_handoffs_linked':len(linked),
        'snapshot':store.snapshot(),'cases':imported,'model_calls':0,'candidate_decisions_changed':False}
    return result


def sync_handoffs(store,run):
    run=Path(run).resolve();repository=ReviewRepository(run/'review.sqlite3')
    inputs=read(run/'model_inputs.json');rows=[]
    for sample in inputs:
        candidate=sample['candidate']
        with repository.connect() as c:
            audits=c.execute('SELECT audit_id,status FROM audit_runs WHERE candidate_id=? AND revision=? ORDER BY created_at',
                (candidate['candidate_id'],candidate['revision'])).fetchall()
        for audit_id,status in audits:
            decision=repository.latest_decision(candidate['candidate_id']) or {}
            outcome=decision.get('review_outcome') or {}
            if outcome.get('semantic_status')=='completed' and outcome.get('recommendation') in {'admit','exclude'}:continue
            result=store.record_handoff(repository,candidate,audit_id,{'execution_status':status,
                **{k:outcome.get(k) for k in ('required_human_action','semantic_status','technical_status','recommendation')}})
            rows.append({'sample_id':sample['sample_id'],**result})
    return {'model_calls':0,'audited_handoffs':len(rows),'outcomes':dict(Counter(r['status'] for r in rows)),'records':rows}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['build','sync','lookup','status'])
    parser.add_argument('--store',type=Path,default=DEFAULT_STORE)
    parser.add_argument('--annotations',type=Path,default=DEFAULT_ANNOTATIONS)
    parser.add_argument('--inputs',type=Path,default=DEFAULT_INPUTS)
    parser.add_argument('--handoff-queue',type=Path,default=DEFAULT_QUEUE)
    parser.add_argument('--run',type=Path);parser.add_argument('--sample-id');parser.add_argument('--output',type=Path)
    args=parser.parse_args();store=ExperienceStore(args.store)
    if args.action=='build':result=build(store,args.annotations,args.inputs,args.handoff_queue)
    elif args.action=='sync':
        if not args.run:parser.error('sync requires --run')
        result=sync_handoffs(store,args.run)
    elif args.action=='lookup':
        if not args.sample_id:parser.error('lookup requires --sample-id')
        sample=next(s for s in read(args.inputs) if s['sample_id']==args.sample_id)
        result=store.lookup(sample['candidate'],quotes=sample['candidate'].get('evidence_quotes') or [])
    else:result=store.snapshot()
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        print(json.dumps({'output':str(args.output),**{k:v for k,v in result.items() if k not in {'cases','records'}}},ensure_ascii=False))
    else:print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':main()
