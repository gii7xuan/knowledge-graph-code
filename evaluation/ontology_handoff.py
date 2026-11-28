"""Continue ontology-blocked candidates in an isolated, budgeted ontology workflow.

Reviewed definitions are reused before new modeling. Publication changes only the
job's release catalogue; original candidates, releases and decisions stay intact.
"""
import argparse
from collections import Counter
from copy import deepcopy
from pathlib import Path
import json
import sqlite3
import threading
import time
from zipfile import ZipFile, ZIP_DEFLATED

from document.hierarchy_index import load_document_index
from evaluation.experiment import seed_catalog
from evaluation.frozen_regression import read, save
from evaluation.gpt_five_group import Fence, configure_clients
from evaluation.review_samples import ReadOnlyRepository
from ontologyBuild.release_service import load_release
from ontology_review.publisher import OntologyPublisher, current_release_id
from ontology_review.runtime import OntologyReviewRuntime
from ontology_review.tools import remap
from review_agent.admission import canonicalize_revision
from review_agent.contracts import canonical_json, fact_key_for, sha256_json
from review_agent.ontology_guard import OntologyGuard, load_snapshot
from review_agent.orchestrator import ReviewOrchestrator
from review_agent.repository import ReviewRepository, utc_now
from review_agent.shadow_revision import copy_revision_ancestry
from runs.regress_v8 import ROOT, configuration, fingerprints, public_settings
from runs.revalidate_v8 import digest

VERSION='ontology_handoff_continuation_v1'
PROFILE='ontology_resolution_learning'
LIMITS={'llm_calls':2560,'known_tokens':50000000,'seconds':172800}


def owner(proposal):
    return proposal.get('candidate_id') or (proposal.get('candidate') or {}).get('candidate_id') or proposal.get('task_id')


class WorkflowFence(Fence):
    """One account for prior calls, triple planning and ontology workers."""
    def __init__(self,limits):
        super().__init__(limits)
        self._last={};self._pending={}
        self.initial_remaining=set();self.advanced_actions_suppressed=0

    def refresh(self):
        if self.stop_file and self.stop_file.exists():self.stop=self.stop or 'operator_stop_file'
        for path in self.paths:
            key=str(path.resolve());pending=self._pending.setdefault(key,set())
            with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10) as c:
                for rowid,attempt,state,raw,metadata in c.execute(
                    'SELECT rowid,attempt_id,state,result_json,metadata_json FROM request_attempts WHERE rowid>? ORDER BY rowid',
                    (self._last.get(key,0),)):
                    m=json.loads(metadata or '{}');p=m.get('proposal') or {};r=json.loads(raw or '{}')
                    self.records[attempt]={'attempt_id':attempt,'state':state,'arm':'common','candidate_id':owner(p),
                        'task_type':m.get('task_type'),**{k:r.get(k) for k in ('input_tokens','output_tokens','not_sent','response_status')}}
                    if r.get('pause_job') or r.get('http_status') in {401,402,403}:self.stop=self.stop or 'model_account_unavailable'
                    if state in {'unknown','running'}:pending.add(attempt)
                    self._last[key]=rowid
                for attempt in list(pending):
                    row=c.execute('SELECT state,result_json FROM request_attempts WHERE attempt_id=?',(attempt,)).fetchone()
                    state,raw=row;r=json.loads(raw or '{}');self.records[attempt].update(state=state,
                        **{k:r.get(k) for k in ('input_tokens','output_tokens','not_sent','response_status')})
                    if state not in {'running','unknown'}:pending.discard(attempt)
        self.quarantined_candidates.update(r['candidate_id'] for r in self.records.values() if r['state']=='unknown' and r.get('candidate_id'))
        self.handoff_targets.update((cid,'common') for cid in self.quarantined_candidates)
        if any(r['state']=='unknown' and not r.get('candidate_id') for r in self.records.values()):self.stop=self.stop or 'unscoped_unknown_request'
        used=sum((r.get('input_tokens') or 0)+(r.get('output_tokens') or 0) for r in self.records.values())
        if used>=self.limits['known_tokens']:self.stop=self.stop or 'known_token_stop'
        if time.monotonic()-self.started>=self.limits['seconds']:self.stop=self.stop or 'study_timeout'

    def start_account(self):
        with self.lock:
            self.refresh()
            self.reservations=sum(not r.get('not_sent') for r in self.records.values())
            self.prior_requests=self.reservations

    def allow_request(self,voter,proposal,task_type,arm='common'):
        with self.lock:
            self.refresh();cid=owner(proposal);slot=(cid,voter['id'])
            initial=task_type=='triple_review' and slot in self.initial_remaining
            if not initial:
                remaining=len(self.initial_remaining)
                used=sum((r.get('input_tokens') or 0)+(r.get('output_tokens') or 0) for r in self.records.values())
                if self.reservations+remaining>=self.limits['llm_calls'] or used+remaining*30000>=self.limits['known_tokens']:
                    self.advanced_actions_suppressed+=1;return False
            allowed=self.allow(cid,arm)
            if allowed and initial:self.initial_remaining.discard(slot)
            return allowed


def config_for(output):
    config=configuration(profile=PROFILE,directory=output)
    config['ontology_release_root']=str(output/'releases')
    return config


def rebound(candidate,release,repository):
    updated=remap(candidate,release.ontology)
    updated.update(release.binding(),ontology_path=str(release.snapshot_path),revision=candidate['revision']+1,
        supersedes_revision=candidate['revision'],revision_reason='ontology_rebind',
        ontology_rebind_origin={'candidate_hash':sha256_json(candidate),'release_id':candidate['ontology_release_id'],
                                'old_votes_reusable':False})
    if updated.get('contract_version')=='extraction_candidate_v4':
        from extract_triplets.candidate_contract import refresh_revision
        refresh_revision(updated)
        updated=canonicalize_revision(repository,updated)
    updated['fact_key']=fact_key_for(updated)
    return updated


def rebind_current(repository,cid,release,*,case_limits=None):
    candidate=repository.get_revision(cid)
    if candidate['ontology_release_id']==release.manifest['release_id']:return candidate
    updated=rebound(candidate,release,repository)
    with repository.transaction(immediate=True) as c:
        row=c.execute('SELECT current_revision FROM candidates WHERE candidate_id=?',(cid,)).fetchone()
        if row[0]!=candidate['revision']:raise ValueError('candidate changed during ontology rebinding')
        case=repository._ensure_case(c,cid,case_limits)
        repository._charge_cases(c,[case],{'rebinds':1},'workflow_rebind:'+cid+':'+str(updated['revision']),'ontology_workflow',cid)
        c.execute('INSERT INTO candidate_revisions VALUES(?,?,?,?,?,?,?,?,?,?)',
            (cid,updated['revision'],updated['document_id'],updated['document_version'],updated['ontology_version'],
             updated.get('source_chunk_id'),updated.get('section_id'),updated['fact_key'],canonical_json(updated),utc_now()))
        c.execute("UPDATE candidates SET current_revision=?,row_version=row_version+1,latest_decision_id=NULL,human_status='pending',workflow_state='reaudit_required',pending_extension_id=NULL WHERE candidate_id=?",(updated['revision'],cid))
        c.execute('UPDATE decisions SET active=0 WHERE candidate_id=?',(cid,))
        c.execute("UPDATE ontology_extension_subscriptions SET status='revoked' WHERE candidate_id=? AND status='active'",(cid,))
    return updated


def prepare(output,source,definition_release):
    output=Path(output).resolve();source=Path(source).resolve();definition_release=Path(definition_release).resolve()
    if output.exists() or not output.is_relative_to(ROOT/'outputs'):raise ValueError('new output folder required')
    report=read(source/'resolution_report.json')
    selected={r['candidate_id'] for r in report['cases'] if r.get('required_human_action')=='shared_definition_or_mapping_review'}
    src=ReadOnlyRepository(source/'review.sqlite3');release=load_release(definition_release)
    # Reuse only the exact three-family research freeze with intact provenance.
    method=read(release.path/'method_manifest.json')
    if method.get('method')!='source_bound_definition_audit_subset_v1' or method.get('human_confirmed') is not False:
        raise ValueError('explicit source-bound machine-reviewed definition release required')
    audit=read(release.path/'validation_report.json')['domain_semantic_review']['audit']
    from ontologyBuild.ontology_adapter import iter_object_properties
    props=list(iter_object_properties(release.ontology))
    approved={r['relation_id'] for r in audit['rows'] if r['status']=='machine_approved'}
    if {p['id'] for p in props}!=approved:raise ValueError('definition approval membership mismatch')
    from review_agent.mapping_preflight import definitions
    if any(not definitions(p) for p in props):raise ValueError('reviewed definition text missing')
    output.mkdir();seed_catalog(release,output/'releases');isolated=load_release(output/'releases'/release.manifest['release_id'])
    repo=ReviewRepository(output/'review.sqlite3');repo.initialize();config=config_for(output)
    originals=[];inputs=[];runs=set()
    for original in read(source/'model_inputs.json'):
        cid=original['candidate']['candidate_id']
        if cid not in selected:continue
        candidate=src.get_revision(cid)
        if candidate['ontology_release_id']!=method['base_release_id']:raise ValueError('definition release is not a descendant of candidate ontology')
        if candidate['run_id'] not in runs:
            run=src.get_run(candidate['run_id']);repo.create_run({**run,'mode':'shadow'});runs.add(candidate['run_id'])
        updated=rebound(candidate,isolated,repo);repo.add_candidate(updated);originals.append(updated)
        repo.ensure_case(cid,config['case_budget'])
        inputs.append({'sample_id':original['sample_id'],'candidate':updated,'original_candidate':candidate,
            'document_index_path':original['document_index_path']})
    if len(inputs)!=len(selected):raise ValueError('affected population mismatch')
    copy_revision_ancestry(src,repo,originals)
    source_hash=digest(source/'review.sqlite3')
    save(output,'shadow_manifest.json',{'source':str(source/'review.sqlite3'),'source_sha256':source_hash,
        'database':str(repo.database_path),'allowed_root':str(ROOT/'outputs'),'mode':'isolated_shadow',
        'revision_scope':'per_candidate','max_semantic_revision_rounds':1,'production_written':False})
    protocol={'version':VERSION,'source':str(source),'population':len(inputs),'limits':LIMITS,
        'profile':PROFILE,'publication_scope':'isolated_job_catalogue_only','human_confirmation':False,
        'definition_release':release.binding(),'reused_reviewed_definitions':len(props),
        'previously_quarantined_properties':len(audit['rows'])-len(approved),
        'unknown_policy':'retain unknown candidates for manual review; never resend; continue others',
        'source_database_sha256':source_hash,'production_written':False}
    save(output,'model_inputs.json',inputs);save(output,'protocol.json',protocol)
    save(output,'settings.json',public_settings(config));save(output,'code_fingerprints.json',fingerprints())
    binding={name:digest(output/name) for name in ('model_inputs.json','protocol.json','settings.json','code_fingerprints.json','shadow_manifest.json')}
    save(output,'freeze.json',binding)
    save(output,'status.json',{'status':'prepared','population':len(inputs),'model_calls':0,'reused_reviewed_definitions':len(props)})
    return protocol


def publish_reviewed(repository,root,config,extension_id):
    publisher=OntologyPublisher(repository,root,config)
    task,proposal,base=publisher.reviewed(extension_id)
    permitted={'revise_definition','add_class','add_object_property','add_data_property','add_alias'}
    from ontology_review.delta import catalog
    existing=catalog(base.ontology)
    from review_agent.mapping_preflight import definitions
    for op in proposal['operations']:
        if op['kind'] not in permitted:raise ValueError('change requires separate operator modeling decision')
        if op['kind']=='revise_definition' and definitions(existing[op['target']]):
            raise ValueError('definition completion cannot replace an existing definition')
    return publisher.publish(extension_id,{'expected_row_version':task['row_version'],
        'proposal_digest':proposal['proposal_digest'],'expected_base_release_id':task['base_release_id'],
        'approved_by':'user_authorized_isolated_ontology_workflow',
        'reason':'User requested definition completion/confirmed-gap extension and re-audit; exact diff independently approved. Machine review only, no human gold claim.',
        'confirm_high_impact':True,'confirm_profile_differences':True})


def prepare_continuation(output,prior,*,preserve_completed=False):
    """Fork a settled interface failure without repeating its valid first ballot."""
    from review_agent.shadow_revision import clone
    output=Path(output).resolve();prior=Path(prior).resolve()
    protocol=read(prior/'protocol.json');status=read(prior/'status.json')
    if status['status']!='budget_stopped' or status['usage']['stop_reason']!='operator_stop_file':
        raise ValueError('only an explicitly stopped, settled interface cutover can continue')
    source=ReadOnlyRepository(prior/'review.sqlite3')
    with source.connect() as c:
        if c.execute("SELECT 1 FROM request_attempts WHERE state='running' LIMIT 1").fetchone():
            raise ValueError('running requests must settle before an interface cutover')
        if not preserve_completed and c.execute("SELECT 1 FROM request_attempts WHERE state='unknown' LIMIT 1").fetchone():
            raise ValueError('unknown requests remain manual; use preserve-completed continuation')
        rows=c.execute('SELECT audit_id,candidate_id FROM audit_runs').fetchall()
    repository=clone(source.database_path,output,allowed_root=ROOT/'outputs')
    seed_catalog(load_release(prior/'releases'/current_release_id(prior/'releases')),output/'releases')
    resumed={};ballots=[]
    for row in ([] if preserve_completed else rows):
        aid,cid=row[0],row[1];audit=repository.get_audit(cid,aid)
        if len(audit['rounds'])!=1 or len(audit['votes'])!=3 or any(v.get('response_status')!='ok' for v in audit['votes']):
            raise ValueError('continuation requires exactly three valid settled original votes')
        saved=repository.get_agent_checkpoint(aid);state=saved['state'];budget=saved['budget']
        if state.get('revision_drafts') or state.get('pending_extension_id'):
            raise ValueError('cannot reset an applied semantic or ontology action')
        technical=[i for i in state['issues'] if i['code']=='repeated_action' and i.get('status')!='resolved']
        if not technical:raise ValueError('expected catalogue interface failure not present')
        for issue in technical:issue.update(status='resolved',resolution='catalogue interface fixed; no semantic judgment changed')
        state['stop_reason']='';state['workflow_state']='reviewing'
        state['context']['interface_continuation']={'prior_directory':str(prior),'original_votes_hash':sha256_json(audit['votes'])}
        # Offline engineering repair time is not model execution time. Preserve
        # every spent call/token and only restore the frozen remaining wall time.
        budget['deadline_epoch']=time.time()+max(0,budget['remaining_seconds'])
        state['context']['execution_deadline_epoch']=budget['deadline_epoch']
        with repository.transaction(immediate=True) as c:
            c.execute("UPDATE audit_runs SET status='interrupted',completed_at=NULL WHERE audit_id=?",(aid,))
            c.execute('UPDATE decisions SET active=0 WHERE audit_id=?',(aid,))
            c.execute("UPDATE candidates SET latest_decision_id=NULL,workflow_state='ready_for_review' WHERE candidate_id=?",(cid,))
        repository.save_agent_checkpoint(aid,state,budget,'ready')
        resumed[cid]=aid;ballots.append({'candidate_id':cid,'audit_id':aid,'votes_hash':sha256_json(audit['votes']),
            'original_result':audit.get('result'),'spent_usage':budget['usage']})
    inputs=read(prior/'model_inputs.json');config=config_for(output)
    manifest=read(output/'shadow_manifest.json');manifest['revision_scope']='per_candidate';save(output,'shadow_manifest.json',manifest)
    protocol={**protocol,'continuation':{'prior_directory':str(prior),'prior_database_sha256':digest(prior/'review.sqlite3'),
        'resumed_audits':resumed,'preserve_completed':preserve_completed,'original_ballots_repeated':0,
        'reason':'complete catalogue and dynamic parameter constraints reach the compact planner; completed cases are preserved'}}
    save(output,'protocol.json',protocol);save(output,'model_inputs.json',inputs)
    save(output,'continuation_receipt.json',{'preserved_ballots':ballots,'original_source_unchanged':True,'model_calls':0})
    save(output,'settings.json',public_settings(config));save(output,'code_fingerprints.json',fingerprints())
    save(output,'freeze.json',{name:digest(output/name) for name in ('model_inputs.json','protocol.json','settings.json',
        'code_fingerprints.json','shadow_manifest.json','continuation_receipt.json')})
    save(output,'status.json',{'status':'prepared','population':len(inputs),'reused_first_ballots':len(ballots),'model_calls':0})
    return {'population':len(inputs),'reused_first_ballots':len(ballots),'first_ballot_requests_repeated':0,'model_calls':0}


def run(output):
    output=Path(output).resolve();protocol=read(output/'protocol.json');inputs=read(output/'model_inputs.json')
    if protocol['version']!=VERSION:raise ValueError('unsupported workflow')
    for name,expected in read(output/'freeze.json').items():
        if digest(output/name)!=expected:raise ValueError('frozen input changed: '+name)
    if fingerprints()!=read(output/'code_fingerprints.json'):raise ValueError('execution code changed')
    if digest(Path(protocol['source'])/'review.sqlite3')!=protocol['source_database_sha256']:raise ValueError('source changed')
    continuation=protocol.get('continuation') or {}
    if continuation and digest(Path(continuation['prior_directory'])/'review.sqlite3')!=continuation['prior_database_sha256']:
        raise ValueError('settled continuation source changed')
    with (output/'started.json').open('x',encoding='utf-8') as f:json.dump({'started_at_epoch':time.time()},f)
    with ZipFile(output/'execution_code.zip','x',ZIP_DEFLATED) as archive:
        for name in read(output/'code_fingerprints.json'):archive.write(ROOT/name,name)
    config=config_for(output);repository=ReviewRepository(output/'review.sqlite3')
    fence=WorkflowFence(protocol['limits']);fence.register(Path(protocol['source'])/'review.sqlite3');fence.register(output/'review.sqlite3')
    fence.stop_file=output/'STOP';fence.start_account()
    fence.initial_remaining={(s['candidate']['candidate_id'],v['id']) for s in inputs for v in config['validators']
                             if s['candidate']['candidate_id'] not in fence.quarantined_candidates}
    with repository.connect() as c:
        for raw in c.execute("SELECT metadata_json FROM request_attempts WHERE state='completed'"):
            m=json.loads(raw[0]);p=m.get('proposal') or {}
            if m.get('task_type')=='triple_review':
                fence.initial_remaining.discard((owner(p),(m.get('binding') or {}).get('voter_id')))
    selected={s['candidate']['candidate_id']:s for s in inputs};events=[];done=threading.Event();current={};audited=set()
    if continuation.get('preserve_completed'):
        with repository.connect() as c:
            audited={(r[0],r[1]) for r in c.execute("SELECT candidate_id,revision FROM audit_runs WHERE status='completed'")}
    def flush(status='running'):
        usage=fence.snapshot();usage.pop('requests',None)
        save(output,'status.json',{'status':status,'population':len(inputs),'initial_processed':len(initial_done),
            'active':dict(current),'events':len(events),'usage':usage,
            'reserved_initial_seats':len(fence.initial_remaining),'advanced_actions_suppressed':fence.advanced_actions_suppressed,
            'updated_at_epoch':time.time(),'production_written':False})
    initial_done={cid for cid,s in selected.items() if (cid,s['candidate']['revision']) in audited}
    fence.initial_remaining={slot for slot in fence.initial_remaining if slot[0] not in initial_done}
    def heartbeat():
        while not done.wait(15):flush()
    beat=threading.Thread(target=heartbeat,daemon=True);beat.start()
    def record(kind,identity,result):
        events.append({'kind':kind,'identity':identity,'result':result});save(output,'events.json',events)
        print(json.dumps({'kind':kind,'identity':identity,'events':len(events),'provider_requests':fence.snapshot()['unique_provider_attempts']},ensure_ascii=False),flush=True)
        flush()
    def audit(cid):
        current.clear();current.update(task='candidate_review',candidate_id=cid)
        c=repository.get_revision(cid)
        if (cid,c['revision']) in audited:return
        index=load_document_index(selected[cid]['document_index_path'],c['source_index_hash'],require_verified=True)
        cfg=deepcopy(config)
        if (output/'revision_claims'/(sha256_json(cid)+'.json')).exists():cfg['agent_resolution']['final_review_only']=True
        voters,planner=configure_clients(cfg,fence)
        guard=OntologyGuard(load_snapshot(load_release(c['ontology_release_path']).snapshot_path))
        context={}
        resume_id=continuation.get('resumed_audits',{}).get(cid)
        if resume_id and (repository.get_agent_checkpoint(resume_id) or {}).get('phase')!='finished':context['audit_id']=resume_id
        result=ReviewOrchestrator(repository,guard,voters,config=cfg,planner_client=planner).audit_candidate(cid,c['revision'],index,context=context)
        audited.add((cid,c['revision']))
        record('candidate_review',cid,result)
    def drain():
        # Queue ownership is exact. No unrelated jobs or previously unknown task
        # is restarted. All child versions keep their original case account.
        while not fence.snapshot()['stop_reason']:
            if fingerprints()!=read(output/'code_fingerprints.json'):fence.stop='execution_code_changed';break
            with repository.connect() as c:
                jobs=[{'job_id':r[0],'job_type':r[1],'payload':json.loads(r[2])} for r in c.execute(
                    "SELECT job_id,job_type,payload_json FROM jobs WHERE status='queued' AND cancel_requested=0 ORDER BY created_at,rowid")]
            jobs=[j for j in jobs if (j['job_type']=='ontology_extension' or
                j['job_type']=='audit' and set(j['payload'].get('candidate_ids',[]))<=set(selected))]
            if not jobs:break
            job=repository.claim_job('ontology-workflow',lease_seconds=1800,job_types=[jobs[0]['job_type']],job_id=jobs[0]['job_id'])
            if not job:continue
            payload=job['payload'];result={}
            repository.job_lease_binding={'job_id':job['job_id'],'owner':'ontology-workflow','lease_token':job['lease_token']}
            try:
                if job['job_type']=='audit':
                    for cid in payload.get('candidate_ids',[]):
                        if cid in fence.snapshot()['quarantined_candidate_ids']:
                            result={'handoff':'prior_or_current_unknown_request','candidate_id':cid};continue
                        audit(cid)
                    result=result or {'status':'processed'}
                else:
                    eid=payload['extension_id'];task=repository.extension_status(eid)
                    current.clear();current.update(task='ontology_review',extension_id=eid)
                    if eid in fence.snapshot()['quarantined_candidate_ids']:raise ValueError('unknown extension request requires manual review')
                    if task['base_release_id']!=current_release_id(output/'releases'):
                        task=OntologyPublisher(repository,output/'releases',config).rebase(eid,task['row_version'],current_release_id(output/'releases'))
                    voters,planner=configure_clients(config,fence)
                    result=OntologyReviewRuntime(repository,output/'releases',voters,planner,config).run(eid,payload['audit_id'])
                    if result.get('recommendation')=='approve':
                        result['publication']=publish_reviewed(repository,output/'releases',config,eid)
                    record('ontology_review',eid,result)
            except Exception as exc:
                result={'status':'human_handoff','error':type(exc).__name__+': '+str(exc)}
                record('job_handoff',job['job_id'],result)
            finally:repository.job_lease_binding=None
            repository.complete_job(job['job_id'],result,failed=False,owner='ontology-workflow',lease_token=job['lease_token'])
    try:
        for s in inputs:
            cid=s['candidate']['candidate_id']
            if cid in initial_done:continue
            if fence.snapshot()['stop_reason']:break
            if fingerprints()!=read(output/'code_fingerprints.json'):fence.stop='execution_code_changed';break
            try:
                if cid in fence.snapshot()['quarantined_candidate_ids']:
                    record('candidate_handoff',cid,{'reason':'prior_unknown_request_preserved','automatic_resend':False})
                else:
                    rebind_current(repository,cid,load_release(output/'releases'/current_release_id(output/'releases')))
                    audit(cid);drain()
            except Exception as exc:record('candidate_handoff',cid,{'error':type(exc).__name__+': '+str(exc)})
            initial_done.add(cid);flush()
            with fence.lock:fence.initial_remaining={slot for slot in fence.initial_remaining if slot[0]!=cid}
        drain()
        rows=[]
        for cid,s in selected.items():
            c=repository.get_candidate(cid);decision=repository.latest_decision(cid) or {}
            outcome=decision.get('review_outcome') or {}
            rows.append({'sample_id':s['sample_id'],'candidate_id':cid,'revision':c['revision'],
                'workflow_state':c['workflow_state'],'recommendation':outcome.get('recommendation'),
                'audit_id':decision.get('audit_id'),'required_human_action':decision.get('required_human_action'),
                'blocking_reasons':outcome.get('blocking_reasons',[]),
                'dimensions':{k:{f:v.get(f) for f in ('status','judgment_complete')} for k,v in outcome.get('dimension_results',{}).items()},
                'pending_extension_id':c.get('pending_extension_id'),'unknown_handoff':cid in fence.snapshot()['quarantined_candidate_ids']})
        save(output,'candidate_results.json',rows)
        save(output,'summary.json',{'population':len(inputs),'initial_processed':len(initial_done),
            'recommendations':dict(Counter(r['recommendation'] or 'unresolved' for r in rows)),
            'workflow_states':dict(Counter(r['workflow_state'] for r in rows)),'events':len(events),
            'source_database_unchanged':digest(Path(protocol['source'])/'review.sqlite3')==protocol['source_database_sha256'],
            'production_written':False,'human_confirmed':False})
        flush('processing_completed' if len(initial_done)==len(inputs) else 'budget_stopped')
    finally:done.set();beat.join(timeout=2)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=['prepare','continue-prepare','run'])
    parser.add_argument('--output',type=Path,required=True);parser.add_argument('--source',type=Path);parser.add_argument('--definition-release',type=Path)
    parser.add_argument('--preserve-completed',action='store_true')
    args=parser.parse_args()
    if args.action=='prepare':print(json.dumps(prepare(args.output,args.source,args.definition_release),ensure_ascii=False))
    elif args.action=='continue-prepare':print(json.dumps(prepare_continuation(args.output,args.source,preserve_completed=args.preserve_completed),ensure_ascii=False))
    else:run(args.output)


if __name__=='__main__':main()
