"""One budgeted chapter review with annotation experience and per-candidate handoff."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor,wait,FIRST_COMPLETED
from copy import deepcopy
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import threading
import time
from zipfile import ZipFile,ZIP_DEFLATED

from .agent_resolution import prepare as prepare_resolution,verify as verify_resolution,seal
from .frozen_regression import read,save
from .gpt_five_group import Fence,configure_clients
from .review_samples import ReadOnlyRepository
from document.hierarchy_index import load_document_index
from evidence.hierarchical_retriever import retrieve_initial
from evidence.verification import verify_evidence_bundle
from ontologyBuild.release_service import load_release
from review_agent.contracts import sha256_json
from review_agent.experience import retrieve,store_for
from review_agent.ontology_guard import OntologyGuard,load_snapshot
from review_agent.orchestrator import ReviewOrchestrator,bounded_evidence_bundle
from review_agent.repository import ReviewRepository
from runs.regress_v8 import ROOT,configuration,fingerprints
from runs.revalidate_v8 import digest

RUN_ID='run_chapter1_20261028_resume1'
VERSION='chapter_experience_review_v1'
DEFAULT_LIMITS={'llm_calls':2560,'known_tokens':50000000,'seconds':172800}


class ChapterFence(Fence):
    """Reserve later first ballots, and read only new/unsettled request receipts."""
    def __init__(self,limits,initial_revisions,seats,*,tokens_per_initial_seat=30000):
        super().__init__(limits)
        self.initial_revisions=dict(initial_revisions)
        self.baseline_remaining={(cid,seat) for cid in initial_revisions for seat in seats}
        self.baseline_seen=set();self.tokens_per_initial_seat=tokens_per_initial_seat
        self.reserved_actions_suppressed=0;self.reserved_candidates=set();self._last_row={};self._pending={}

    def refresh(self):
        if self.stop_file and self.stop_file.exists():self.stop=self.stop or 'operator_stop_file'
        for path in self.paths:
            key=str(path.resolve());last=self._last_row.get(key,0);pending=self._pending.setdefault(key,set())
            with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10) as c:
                for rowid,attempt,state,raw,metadata in c.execute(
                        'SELECT rowid,attempt_id,state,result_json,metadata_json FROM request_attempts WHERE rowid>? ORDER BY rowid',(last,)):
                    m=json.loads(metadata or '{}');p=m.get('proposal') or {};r=json.loads(raw or '{}')
                    cid=p.get('candidate_id') or (p.get('candidate') or {}).get('candidate_id')
                    self.records[attempt]={'attempt_id':attempt,'state':state,'arm':'common','candidate_id':cid,
                        'task_type':m.get('task_type'),'voter_id':(m.get('binding') or {}).get('voter_id'),
                        **{k:r.get(k) for k in ('input_tokens','output_tokens','model_id','response_status','not_sent','latency_ms')}}
                    if r.get('pause_job') or r.get('http_status') in {401,402,403}:self.stop=self.stop or 'model_account_unavailable'
                    if state in {'running','unknown'}:pending.add(attempt)
                    self._last_row[key]=rowid
                if pending:
                    marks=','.join('?' for _ in pending)
                    rows=c.execute('SELECT attempt_id,state,result_json FROM request_attempts WHERE attempt_id IN ('+marks+')',tuple(pending)).fetchall()
                    for attempt,state,raw in rows:
                        r=json.loads(raw or '{}');self.records[attempt].update(state=state,
                            **{k:r.get(k) for k in ('input_tokens','output_tokens','model_id','response_status','not_sent','latency_ms')})
                        if r.get('pause_job') or r.get('http_status') in {401,402,403}:self.stop=self.stop or 'model_account_unavailable'
                        if state not in {'running','unknown'}:pending.discard(attempt)
        unknown=[r for r in self.records.values() if r['state']=='unknown']
        if any(not r.get('candidate_id') for r in unknown):self.stop=self.stop or 'unscoped_unknown_request'
        self.quarantined_candidates.update(r['candidate_id'] for r in unknown if r.get('candidate_id'))
        self.handoff_targets.update((r['candidate_id'],'common') for r in unknown if r.get('candidate_id'))
        tokens=sum((r.get('input_tokens') or 0)+(r.get('output_tokens') or 0) for r in self.records.values())
        if tokens>=self.limits['known_tokens']:self.stop=self.stop or 'known_token_stop'
        if time.monotonic()-self.started>=self.limits['seconds']:self.stop=self.stop or 'study_timeout'

    def allow_request(self,voter,proposal,task_type,arm='common'):
        with self.lock:
            self.refresh()
            cid=proposal.get('candidate_id') or (proposal.get('candidate') or {}).get('candidate_id')
            identity=(cid,voter['id'])
            initial=(task_type=='triple_review' and (proposal.get('candidate') or {}).get('revision')==self.initial_revisions.get(cid)
                and identity not in self.baseline_seen)
            if not initial:
                remaining=len(self.baseline_remaining)
                used=sum((r.get('input_tokens') or 0)+(r.get('output_tokens') or 0) for r in self.records.values())
                if (self.limits['llm_calls']-self.reservations<=remaining or
                        used+remaining*self.tokens_per_initial_seat>=self.limits['known_tokens']):
                    self.reserved_actions_suppressed+=1;self.reserved_candidates.add(cid);return False
            allowed=super().allow_request(voter,proposal,task_type,arm)
            if allowed and initial:self.baseline_seen.add(identity);self.baseline_remaining.discard(identity)
            return allowed

    def root_finished(self,cid):
        with self.lock:self.baseline_remaining={x for x in self.baseline_remaining if x[0]!=cid}

    def snapshot(self):
        with self.lock:
            result=super().snapshot()
            result.update(reserved_initial_slots=len(self.baseline_remaining),
                reserved_initial_tokens=len(self.baseline_remaining)*self.tokens_per_initial_seat,
                advanced_actions_suppressed_for_remaining_first_ballots=self.reserved_actions_suppressed,
                candidates_handed_off_to_preserve_initial_budget=sorted(self.reserved_candidates))
            return result


def prepare(output,source_database,*,run_id=RUN_ID,limits=None,parallel=2):
    output=Path(output).resolve();source_database=Path(source_database).resolve()
    staging=output.with_name(output.name+'_inputs')
    if not output.is_relative_to(ROOT/'outputs') or output.exists() or staging.exists():raise ValueError('use a new job under outputs')
    if parallel not in {1,2}:raise ValueError('chapter concurrency is bounded to one or two candidates')
    staging.mkdir();snapshot=staging/'source.sqlite3'
    with closing(sqlite3.connect(source_database.as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(snapshot)) as dst:src.backup(dst)
    source=ReadOnlyRepository(snapshot)
    candidates=[source.get_revision(c['candidate_id'],c['revision']) for c in source.list_candidates(run_id,limit=100000)]
    if not candidates:raise ValueError('source run has no candidates')
    candidates.sort(key=lambda c:(c.get('source_ordinal',0),c['candidate_id']))
    config=configuration(profile='experience_learning',directory=output)
    bindings=[];inputs=[];indexes={};statistics=Counter()
    for number,candidate in enumerate(candidates,1):
        sample_id='CH1-'+str(number).zfill(4);run=source.get_run(candidate['run_id']);path=run['document_path']
        if path not in indexes:indexes[path]=load_document_index(path,candidate['source_index_hash'],require_verified=True)
        index=indexes[path]
        bundle=bounded_evidence_bundle(verify_evidence_bundle(retrieve_initial(candidate,index,max_items=12),index,candidate),max_items=12,max_chars=12000)
        binding={'sample_id':sample_id,'candidate_id':candidate['candidate_id'],'revision':candidate['revision'],
            'candidate_content_hash':sha256_json(candidate)}
        bindings.append(binding);inputs.append({'sample_id':sample_id,'candidate':candidate,
            'document_index_path':path,'preflight_evidence_count':len(bundle['items']),
            'preflight_evidence_hash':bundle['evidence_hash']})
        statistics['with_verified_source' if bundle['items'] else 'without_verified_source']+=1
        examples=retrieve(config,candidate,quotes=candidate.get('evidence_quotes') or [])
        statistics['with_retrieved_experience' if examples.get('cases') else 'without_retrieved_experience']+=1
    population=staging/'population.json'
    save(staging,population.name,{'source_database':str(snapshot),'bindings':bindings,'selected_raw_candidates':candidates})
    frozen=prepare_resolution(output,limit=len(bindings),data_path=population,profile='experience_learning')
    save(output,'model_inputs.json',inputs)
    limits={**DEFAULT_LIMITS,**(limits or {})}
    if any(type(limits[k]) is not int or limits[k]<1 for k in DEFAULT_LIMITS):raise ValueError('positive integer study limits required')
    protocol={'version':VERSION,'run_id':run_id,'population':len(inputs),'source_database':str(source_database),
        'source_snapshot_database':str(snapshot),'parallel_candidates':parallel,'limits':limits,
        'initial_requests_upper_bound':len(inputs)*3,'selection':'current immutable revisions in extraction order',
        'historical_results_overwritten':False,'profile':'experience_learning','partition':'learning',
        'memory_snapshot_policy':'freeze retrieved annotation experience for each audit',
        'starting_experience_snapshot':store_for(config).snapshot(),
        'global_budget_policy':'reserve remaining initial seats and 30000 known tokens per initial seat before advanced actions',
        'unknown_policy':'handoff the affected candidate; continue others; never resend an unknown request',
        'automatic_transport_retries':0,'semantic_revisions_per_root':1,'production_written':False,
        'preflight':dict(statistics)}
    save(output,'chapter_protocol.json',protocol)
    for path in (output/'model_inputs.json',output/'chapter_protocol.json'):frozen['assets'][str(path)]=digest(path)
    frozen['freeze_hash']=sha256_json({k:v for k,v in frozen.items() if k!='freeze_hash'})
    save(output,'experiment.json',frozen)
    return {'prepared':True,'population':len(inputs),'preflight':dict(statistics),'limits':limits,'model_calls':0,'freeze_hash':frozen['freeze_hash']}


def run(output):
    output=Path(output).resolve();frozen,bindings=verify_resolution(output)
    protocol=read(output/'chapter_protocol.json')
    if protocol['version']!=VERSION:raise ValueError('unsupported chapter job')
    with (output/'started.json').open('x',encoding='utf-8') as stream:
        json.dump({'freeze_hash':frozen['freeze_hash'],'started_at_epoch':time.time(),'limits':protocol['limits']},stream)
    with ZipFile(output/'execution_code_snapshot.zip','x',ZIP_DEFLATED) as archive:
        for path in read(output/'code_fingerprints.json'):archive.write(ROOT/path,path)
    inputs=read(output/'model_inputs.json');config=configuration(profile='experience_learning',directory=output)
    config['request_cache_namespace']=output.name
    seats=[s['id'] for s in config['validators']]
    fence=ChapterFence(protocol['limits'],{s['candidate']['candidate_id']:s['candidate']['revision'] for s in inputs},seats)
    fence.register(output/'review.sqlite3');fence.stop_file=output/'STOP'
    completed=[];active={};progress_lock=threading.RLock();done=threading.Event();by_id={s['candidate']['candidate_id']:s for s in inputs}
    def flush(status='running'):
        with progress_lock:
            value={'status':status,'population':len(inputs),'processed':len(completed),'remaining':len(inputs)-len(completed),
                'active':[{'sample_id':s['sample_id'],'candidate_id':s['candidate']['candidate_id']} for s in active.values()],
                'completed':deepcopy(completed),'usage':fence.snapshot(),'updated_at_epoch':time.time()}
            save(output,'progress.json',value);save(output,'status.json',{k:v for k,v in value.items() if k!='completed'})
    def heartbeat():
        while not done.wait(15):
            try:flush()
            except OSError:pass
    def audit_root(sample):
        repository=ReviewRepository(output/'review.sqlite3');cid=sample['candidate']['candidate_id'];results=[]
        def audit_one(candidate,cfg,job_binding=None):
            index=load_document_index(sample['document_index_path'],candidate['source_index_hash'],require_verified=True)
            release=load_release(candidate['ontology_release_path']);voters,planner=configure_clients(cfg,fence)
            repository.job_lease_binding=job_binding
            try:return ReviewOrchestrator(repository,OntologyGuard(load_snapshot(release.snapshot_path)),voters,
                config=cfg,planner_client=planner).audit_candidate(cid,candidate['revision'],index)
            finally:repository.job_lease_binding=None
        try:
            results.append(audit_one(repository.get_revision(cid),config))
            with repository.connect() as connection:
                jobs=[(r[0],json.loads(r[1])) for r in connection.execute("SELECT job_id,payload_json FROM jobs WHERE status='queued' AND job_type='audit'")]
            own=[(identity,payload) for identity,payload in jobs if cid in payload.get('candidate_ids',[])]
            if len(own)>1:raise ValueError('at most one semantic re-audit per root')
            for identity,payload in own:
                if fence.snapshot()['stop_reason']:break
                owner='chapter-experience-review';job=repository.claim_job(owner,lease_seconds=1800,job_types=['audit'],job_id=identity)
                if not job:continue
                cfg=deepcopy(config);cfg['agent_resolution']['final_review_only']=True
                result=audit_one(repository.get_revision(cid),cfg,{'job_id':identity,'owner':owner,'lease_token':job['lease_token']})
                results.append(result);repository.complete_job(identity,result,failed=False,owner=owner,lease_token=job['lease_token'])
            save(output,sample['sample_id']+'_result.json',{'sample_id':sample['sample_id'],'results':results})
            return {'sample_id':sample['sample_id'],'candidate_id':cid,'status':'processed','audits':len(results)}
        except Exception as exc:
            row={'sample_id':sample['sample_id'],'candidate_id':cid,'status':'human_handoff','error':type(exc).__name__+': '+str(exc)}
            save(output,sample['sample_id']+'_result.json',row);return row
        finally:fence.root_finished(cid)
    index=0;thread=threading.Thread(target=heartbeat,daemon=True);thread.start()
    try:
        with ThreadPoolExecutor(max_workers=protocol['parallel_candidates']) as pool:
            while index<len(inputs) or active:
                while index<len(inputs) and len(active)<protocol['parallel_candidates'] and not fence.snapshot()['stop_reason']:
                    if fingerprints()!=read(output/'code_fingerprints.json'):
                        fence.stop='execution_code_changed';break
                    sample=inputs[index];index+=1
                    with progress_lock:active[pool.submit(audit_root,sample)]=sample
                    flush()
                if not active:break
                finished,_=wait(list(active),timeout=1,return_when=FIRST_COMPLETED)
                for future in finished:
                    result=future.result()
                    with progress_lock:completed.append(result);active.pop(future)
                    flush();print(json.dumps({'processed':len(completed),'sample_id':result['sample_id'],
                        'provider_requests':fence.snapshot()['unique_provider_attempts']},ensure_ascii=False),flush=True)
        pending=[{'sample_id':s['sample_id'],'candidate_id':s['candidate']['candidate_id'],'status':'not_started'} for s in inputs[index:]]
        save(output,'pending_queue.json',pending)
        # Report preserves awaiting candidates in the denominator and never fabricates their judgments.
        report=seal(output)
        final={'status':'processing_completed' if not pending else 'budget_stopped' if fence.snapshot()['stop_reason'] else 'stopped',
            'population':len(inputs),'processed':len(completed),'pending':len(pending),'usage':fence.snapshot(),
            'semantic_completed':report['semantic_completed'],'technical_incomplete':report['technical_incomplete'],
            'production_written':False,'completed_at_epoch':time.time()}
        save(output,'chapter_summary.json',final);done.set();thread.join(timeout=2);flush(final['status']);save(output,'status.json',final)
        return final
    except BaseException as exc:
        fence.stop=fence.stop or type(exc).__name__;done.set();thread.join(timeout=2);flush('stopped');raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['prepare','verify','run']);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--source-database',type=Path,default=ROOT/'runs/v3/review.sqlite3')
    parser.add_argument('--calls',type=int,default=2560);parser.add_argument('--tokens',type=int,default=50000000)
    args=parser.parse_args()
    result=prepare(args.output,args.source_database,limits={'llm_calls':args.calls,'known_tokens':args.tokens}) if args.action=='prepare' else run(args.output) if args.action=='run' else {'verified':True,'freeze_hash':verify_resolution(args.output)[0]['freeze_hash']}
    print(json.dumps(result,ensure_ascii=False),flush=True)


if __name__=='__main__':main()
