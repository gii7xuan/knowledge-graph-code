"""Isolated, label-blind controlled review experiments on one frozen pool."""
import argparse
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import time
from document.hierarchy_index import persist_document_index
from document.index_integrity import validate_document_index
from review_agent.contracts import sha256_json
from review_agent.memory_scope import scope_from_split,scope_hash
from review_agent.repository import ReviewRepository
from review_agent.ontology_guard import disabled_check
from review_agent.orchestrator import ReviewOrchestrator
from review_agent.batch import versions_for
from .manifest import freeze_manifest,validate_manifest,key
from .request_meter import RequestMeter,StudyBudget
from .adapters.baselines import single_judge,simple_majority
from .metrics import usage_metrics

METHODS={'all_keep','rules','single','majority','fixed_workflow','agent'}
ABLATIONS={'no_targeted_retrieval','no_issue_resolution','no_counterevidence_resolution','no_extension'}


def save(path,value):
    with path.open('x',encoding='utf-8') as stream: json.dump(value,stream,ensure_ascii=False,indent=2)


def default_services(config):
    from review_agent.cli import _configured_validators
    from review_agent.model_settings import create_planner_client
    return {'validators':_configured_validators(config),'planner':create_planner_client(config)}


def configure(config,group,scope,limits):
    result=deepcopy(config)
    if 'weighting_mode' in group:
        mode=group['weighting_mode']
        if mode not in {'legacy','equal','static','dynamic'}:raise ValueError('unknown experiment weighting mode')
        result['vote_weighting']={'mode':'legacy'} if mode=='legacy' else {**(result.get('vote_weighting') or {}),'mode':mode}
        if mode=='legacy':result.setdefault('consensus',{})['weighted_quorum_enabled']=False
    if group['method'] in {'single','majority'}:
        result['vote_weighting']={'mode':'legacy'}
        result.setdefault('consensus',{})['weighted_quorum_enabled']=False
        if group['method']=='single':
            result['consensus'].update(committee_size=1,required_votes=1,minimum_distinct_families=1)
    from review_agent.vote_weighting import configured_policy
    configured_policy(result)
    result.update(mode='shadow',case_budget={k:limits[k] for k in ('llm_calls','tokens','tool_calls','extension_requests','rebinds')})
    result.setdefault('memory',{}).update(scope=scope)
    result['validator_contract_version']='validator_response_v8'
    result['review_evidence_selection']='review_evidence_selection_v1'
    for name in ('ontology_guard','ontology_alignment','mapping_preflight','ontology_extension',
                 'ontology_evolution','constraint_repair','agent_resolution','dispute_review'):
        result.setdefault(name,{})['enabled']=False
    result['ontology_extension']['auto_publish_enabled']=False
    result.setdefault('synonym_normalization',{}).update(allow_open_relations=True,use_book_ontology_aliases=False)
    result['memory'].update(enabled=False,experience={'enabled':False})
    result.setdefault('routing',{}).update(auto_routing_enabled=True,auto_accept_enabled=True,
        semantic_auto_reject_enabled=True,auto_revise_enabled=False,direct_apply_auto_revision=False)
    result.setdefault('neo4j',{})['auto_import_enabled']=False
    planner=result.setdefault('planner',{})
    agent=group['method']=='agent'
    planner.update(enabled=agent,strategy='llm_react' if agent else 'deterministic',
        compact_view=False,state_driven_steps=False,durable_requests=True)
    for option in ('fixed_workflow_policy','delivery_version','fixed_candidate_limits'):
        planner.pop(option,None)
    if group.get('workflow_policy') and (group['method']!='fixed_workflow' or group['workflow_policy']!='fixed_candidate_workflow_v1'):
        raise ValueError('unknown fixed workflow policy')
    if group['method']=='fixed_workflow':
        planner['fixed_workflow_policy']='fixed_candidate_workflow_v1'
    if group.get('planner_voter_id'):
        slots=[v for v in result.get('validators',[]) if v['id']==group['planner_voter_id']]
        if not agent or len(slots)!=1:
            raise ValueError('planner_voter_id requires one configured voter in the agent group')
        # Resolve the complete connection as one unit, without mixing API keys.
        for name in ('model','family','model_identity','connection_config','connection_model_id',
                     'model_env','family_env','api_key_env','base_url_env','verify_ssl','thinking_mode','stream_responses'):
            planner.pop(name,None)
            if name in slots[0]: planner[name]=slots[0][name]
    if group.get('single_voter_id'):
        result['experiment_single_voter_id']=group['single_voter_id']
    allowed={'run_validation','recover_validation','finish_review'}
    if 'no_targeted_retrieval' not in group.get('ablations',[]):
        allowed.update({'search_evidence','inspect_context'})
    planner['allowed_tools']=sorted(allowed)
    result.setdefault('budget',{}).update(max_llm_calls_per_candidate=limits['llm_calls'],max_total_tokens=limits['tokens'],
        max_tool_calls=limits['tool_calls'],total_timeout_seconds=limits['seconds'])
    # Initial ballot plus up to two source supplements and fresh ballots.
    result['budget']['max_validation_rounds']=3
    return result


def review_copy(original):
    # Repository.add_candidate rebinds metadata when given a release path.
    # Keep the frozen original intact. The legacy SQLite column is NOT NULL.
    row=deepcopy(original)
    for field in ('ontology_release_path','ontology_path','ontology_release_root'):
        row.pop(field,None)
    if not row.get('ontology_version'):
        row['ontology_version']='not_applicable'
    return row


def baseline(repository,candidate,document,config,voters,method):
    if method=='all_keep':
        return {'predicted_decision':'accept','baseline':'all_original_candidates_kept',
                'evidence_anchors':candidate.get('evidence_items',[]),'model_calls':0}
    from review_agent.evidence_selection import initial
    from review_agent.validators import judge_independently,model_request_count
    from review_agent.case_budget import CaseBudget
    budget=CaseBudget(config['budget'],repository,[repository.ensure_case(candidate['candidate_id'],config['case_budget'])],task_type='triple_review',task_id=candidate['candidate_id'])
    if not budget.consume_tool(): raise RuntimeError('baseline tool budget exhausted')
    bundle=initial(candidate,document)
    if not bundle.get('items') or bundle.get('selection_error'):
        return {'predicted_decision':'defer','stop_reason':'no_verified_evidence','model_calls':0}
    if method=='rules':
        triple=candidate['triple']; surface=triple.get('surface_relation') or triple.get('relation_label') or ''
        terms=[triple['head'],surface,triple['tail'],*[str(v) for k,v in triple['qualifiers'].items() if k not in {'polarity','modality','quantifier'} and v]]
        positive=triple['qualifiers'].get('polarity')=='positive' and triple['qualifiers'].get('modality')=='asserted'
        supported=positive and all(terms) and any(all(term in ev['quote'] for term in terms) for ev in bundle['items'])
        return {'predicted_decision':'accept' if supported else 'defer','baseline':'literal_cooccurrence',
            'source_support':'rule_supported' if supported else 'unknown','evidence_anchors':bundle['items']}
    if not voters: raise ValueError('baseline model services are not configured')
    if method=='single':
        selected=config.get('experiment_single_voter_id')
        voters=[v for v in voters if v['id']==selected] if selected else voters[:1]
        if len(voters)!=1:raise ValueError('single-model baseline needs one configured frozen voter')
    from review_agent.memory_scope import resolve_scope
    owner=ReviewOrchestrator(repository,None,voters,config=config)
    scope=resolve_scope(config)
    context={**versions_for(config),'mode':'shadow','memory_scope':scope,'memory_scope_hash':scope_hash(scope),
        'admission_policy':owner.admission_policy(),'memory_snapshot_id':0,'memory_bundle_hash':sha256_json({}),'review_memory':{},
        'configured_strategy':method,'executed_strategy':method}
    audit_id=repository.start_audit(candidate['candidate_id'],candidate['revision'],context)
    proposal=owner._proposal(audit_id,candidate,disabled_check(),bundle,1,context)
    retry=min(int(config['budget'].get('max_retries_per_request',0)),max(0,budget.remaining_calls()//len(voters)-1))
    reserved=len(voters)*(1+retry)
    if not budget.reserve_calls(reserved): raise RuntimeError('cannot reserve baseline reviewers within shared budget')
    votes=judge_independently(voters,proposal,repository=repository,max_retries=retry,
        per_call_timeout_seconds=min(config['budget'].get('per_call_timeout_seconds',45),budget.remaining_seconds()))
    budget.refund_calls(reserved-sum(model_request_count(v) for v in votes))
    for vote in votes:
        for attempt in vote.get('attempts') or [vote]: budget.tokens(attempt)
    result=single_judge(votes[0]) if method=='single' else simple_majority(votes)
    repository.append_round(audit_id,proposal,votes,result,{})
    from review_agent.repository import utc_now
    with repository.transaction(immediate=True) as connection:
        connection.execute("UPDATE audit_runs SET status='completed',completed_at=? WHERE audit_id=?",(utc_now(),audit_id))
    prediction='accept' if result['verdict']=='valid' else 'reject' if result['verdict']=='invalid' else 'defer'
    incomplete=result['verdict'] not in {'valid','invalid'} and any(v.get('response_status')!='ok' for v in votes)
    return {'audit_id':audit_id,'predicted_decision':prediction,'baseline_result':result,'evidence_anchors':bundle['items'],
            'status':'failed' if incomplete else 'completed',
            'stop_reason':'baseline_technical_incomplete' if incomplete else None}


def run_experiment(spec,candidates,documents,base_release=None,output=None,config=None,*,services_factory=None,memory_cases=None,manifest=None,development_candidates=None,preflight=False,resume_b1=None):
    """No truth labels are accepted by this execution API. Evaluation is separate."""
    from review_agent.configuration import normalize_config
    if memory_cases: raise ValueError('fixed candidate review does not use training labels')
    config=normalize_config(config or {})
    if set(spec)-{'split','groups','limits','study_limits','prices','experiment_id','evaluation_partition','tencent_fallback_id'}: raise ValueError('unknown experiment spec fields; labels are evaluated separately')
    scope_from_split(spec['split'])
    scope={'mode':'disabled'}
    groups=spec.get('groups') or []
    if not groups or len({g['id'] for g in groups})!=len(groups): raise ValueError('unique experimental groups required')
    limits={'llm_calls':48,'tokens':120000,'tool_calls':48,'extension_requests':1,'rebinds':2,'seconds':240,**spec.get('limits',{})}
    if set(limits)-{'llm_calls','tokens','tool_calls','extension_requests','rebinds','seconds'}: raise ValueError('unknown experiment limit')
    if any(type(v) not in (int,float) or v<=0 for v in limits.values()): raise ValueError('experiment limits must be positive')
    if any(type(limits[k]) is not int for k in limits if k!='seconds'): raise ValueError('count budgets must be integers')
    study_limits=spec.get('study_limits')
    if study_limits is not None:
        if (set(study_limits)!={'llm_calls','known_tokens','seconds'} or
                any(type(v) is not int or v<=0 for v in study_limits.values())):
            raise ValueError('study limits require positive integer llm_calls, known_tokens and seconds')
    study=StudyBudget(study_limits) if study_limits is not None else None
    for group in groups:
        if set(group)-{'id','method','ontology_mode','ablations','weighting_mode','single_voter_id','workflow_policy','planner_voter_id'}: raise ValueError('unknown experiment group field')
        if 'single_voter_id' in group and (group['method']!='single' or not isinstance(group['single_voter_id'],str) or not group['single_voter_id']):
            raise ValueError('single_voter_id applies only to a single-model baseline')
        if 'weighting_mode' in group and group['method'] not in {'agent','fixed_workflow'}:raise ValueError('weighting controls apply to agent/fixed_workflow groups')
        if (not re.fullmatch('[a-z][a-z0-9_-]{0,63}',group['id']) or group.get('method') not in METHODS
                or set(group.get('ablations',[]))-ABLATIONS or group.get('ontology_mode','fixed') not in {'fixed','open'}): raise ValueError('invalid experimental group')
        if group.get('ablations') and group['method']!='agent': raise ValueError('ablations apply to the full agent')
    if any(set(c)&{'label','labels','gold','truth','revision_truth','annotation','direct_admission','gold_action','error_codes'} for c in candidates): raise ValueError('experiment candidates must be label-blind')
    partition=spec.get('evaluation_partition','test')
    if partition not in {'test','calibration','train','development'}: raise ValueError('unknown evaluation partition')
    permitted=set(spec['split'].get(partition+'_document_ids',[]))
    if any(c.get('document_id') not in permitted for c in candidates): raise ValueError('candidate outside the declared evaluation partition')
    from .split_integrity import verify_split
    role={'test':'independent_test','train':'training','calibration':'calibration','development':'development'}[partition]
    assigned={};all_rows=[]
    for rows,assigned_role in ((development_candidates or [],'development'),(candidates,role)):
        for c in rows:
            identity=(c['candidate_id'],c['revision'])
            if identity in assigned and assigned[identity]!=assigned_role: raise ValueError('candidate revision crosses experiment partitions')
            assigned[identity]=assigned_role;all_rows.append(c)
    split_check=verify_split(all_rows,assigned)
    for candidate in candidates:
        if candidate.get('contract_version')!='extraction_candidate_v4': raise ValueError('controlled experiments require v4 source candidates')
    if len({c['candidate_id'] for c in candidates})!=len(candidates):
        raise ValueError('one frozen revision per candidate is required')
    manifest=manifest or freeze_manifest(candidates,run_id=spec.get('experiment_id','controlled_experiment'))
    validate_manifest(manifest)
    if {key(c):sha256_json(c) for c in candidates}!={key(c):c['candidate_content_hash'] for c in manifest['candidates']}: raise ValueError('candidate pool differs from frozen manifest')
    indexes=list(documents.values()) if isinstance(documents,dict) else list(documents)
    for document in indexes: validate_document_index(document)
    def document_for(candidate):
        found=[d for d in indexes if d['document_id']==candidate['document_id'] and d['document_version']==candidate['document_version'] and d['index_content_hash']==candidate['source_index_hash']]
        if len(found)!=1: raise ValueError('missing or ambiguous frozen source index')
        return found[0]
    for candidate in candidates: document_for(candidate)
    # Check the complete roster before the first paid request, including FULL.
    ready={}
    for group in groups:
        effective=configure(config,group,scope,limits)
        if group['method'] in {'all_keep','rules'}: continue
        versions=versions_for(effective)
        raw=(services_factory or default_services)(effective)
        ids=[v['id'] for v in raw.get('validators',[])]
        if not ids or len(set(ids))!=len(ids) or (group['method']!='single' and len(ids)!=3):
            raise ValueError('configure three distinct experiment validators for committee review')
        if group.get('single_voter_id') and group['single_voter_id'] not in ids:
            raise ValueError('selected baseline validator unavailable')
        if group['method']=='agent' and raw.get('planner') is None:
            raise ValueError('FULL requires KG_PLANNER_* settings or explicit planner_voter_id')
        ready[group['id']]={'prompt':versions['prompt_version'],'validators':ids,
            'planner':getattr(raw.get('planner'),'model_id',None)}
    if preflight:
        return {'candidate_count':len(candidates),'document_count':len(indexes),'groups':ready,
                'population_hash':manifest['manifest_hash'],'model_calls':0,'ontology_guard_enabled':False}
    output=Path(output).resolve()
    if resume_b1:
        previous=Path(resume_b1).resolve()
        old=json.loads((previous/'experiment_manifest.json').read_text(encoding='utf8'))
        if old['population_hash']!=manifest['manifest_hash'] or old['spec']!=spec or old['config_hash']!=sha256_json(config) or study:
            raise ValueError('incompatible B1 checkpoint')
    output.mkdir(parents=True,exist_ok=False)
    save(output/'population_manifest.json',manifest)
    root=Path(__file__).resolve().parents[1]
    paths=[p for directory in ('evaluation','review_agent','schema','document','evidence','prompts') for p in (root/directory).rglob('*')
        if p.is_file() and p.suffix in {'.py','.txt','.md'} and '__pycache__' not in p.parts]
    save(output/'experiment_manifest.json',{'version':'controlled_review_experiment_v1','spec':spec,'population_hash':manifest['manifest_hash'],
        'evaluation_partition':partition,'split_integrity':split_check,'development_reference_checked':development_candidates is not None,
        'resolved_services':ready,'base_release_id':None,'review_policy':'open_relations_v1','memory_scope':scope,'config_hash':sha256_json(config),
        'source_sha256':{p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)},
        'model_pool':[{k:s.get(k) for k in ('id','model','family','model_identity')} for s in config.get('validators',[])],
        'production_graph_connected':False,'actual_admission_enabled':False,
        'test_text_policy':'unlabeled test text may be read; no held-out truth is provided to models'})
    summaries=[];reference_pool=None
    fallback_id=spec.get('tencent_fallback_id')
    switched=False
    def switch_provider(group,folder,cid,record):
        nonlocal switched,reference_pool
        slot=next(v for v in config['validators'] if v['id']=='judge_c')
        from review_agent.model_settings import validator_settings
        from urllib.parse import urlsplit
        replacement={'id':'judge_c','model':'deepseek-flash','family':'deepseek',
            'connection_config':'config/workbench_models.json','connection_model_id':fallback_id}
        target=validator_settings(replacement)
        if urlsplit(target['base_url']).hostname!='api.deepseek.com' or not target['api_key']:
            raise ValueError('DeepSeek fallback connection unavailable')
        save(output/'provider_switch.json',{'after_candidate':cid,'group':group['id'],
            'request_id':record['request_id'],'reason':record.get('error_type'),'http_status':record.get('http_status'),
            'from':'tencent_auto','to':target['model'],'effective':'next candidate, including planner'})
        slot.clear()
        slot.update(replacement)
        switched=True
        reference_pool=None
        updated=configure(config,group,scope,limits)
        updated['database_path']=str(folder/'review.sqlite3')
        return updated
    for group in groups:
        folder=output/group['id'];folder.mkdir();started=time.monotonic()
        restoring=resume_b1 and group['id']=='b1' and group['method']=='single'
        if restoring:
            import sqlite3,shutil
            from contextlib import closing
            prior=previous/'b1'
            with closing(sqlite3.connect((prior/'review.sqlite3').as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(folder/'review.sqlite3')) as dst:
                src.backup(dst)
            for name in ('progress.jsonl','request_journal.jsonl'):
                shutil.copyfile(prior/name,folder/name)
        repository=ReviewRepository(folder/'review.sqlite3');repository.initialize()
        effective=configure(config,group,scope,limits)
        effective['database_path']=str(folder/'review.sqlite3')
        save(folder/'review_policy.json',{'ontology_guard_enabled':False,'semantic_revision_enabled':False,
            'allowed_tools':effective['planner']['allowed_tools'],'config_hash':sha256_json(effective)})
        runs={}
        for candidate in candidates:
            if restoring: break
            document=document_for(candidate)
            if candidate['run_id'] in runs and runs[candidate['run_id']]!=document['index_content_hash']: raise ValueError('one run cannot bind multiple documents')
            if candidate['run_id'] not in runs:
                path=persist_document_index(document,folder/('source_'+str(len(runs))+'.json'))
                repository.create_run({'run_id':candidate['run_id'],'mode':'shadow','document_path':str(path),'source_index_hash':document['index_content_hash'],
                    'candidate_contract_version':'extraction_candidate_v4'})
                runs[candidate['run_id']]=document['index_content_hash']
            repository.add_candidate(review_copy(candidate))
        meter=RequestMeter(folder/'request_journal.jsonl',limits,study=study)
        def services(case_ids):
            nonlocal reference_pool
            raw=(services_factory or default_services)(effective)
            pool=[{'id':v['id'],'model_id':v.get('model_id') or v['client'].model_id,
                'family':v.get('model_family') or v['client'].model_family,
                'identity':v.get('model_identity') or v.get('model_id') or v['client'].model_id} for v in raw.get('validators',[])]
            if reference_pool is None: reference_pool=pool
            elif pool!=reference_pool: raise ValueError('model pool changed between controlled groups/tasks')
            if group['method']=='agent' and raw.get('planner') is None:
                raise ValueError('FULL requires a configured planner')
            return {'validators':[{**v,'client':meter.wrap(v['client'],'triple_validator',case_ids)} for v in raw.get('validators',[])],
                'planner':meter.wrap(raw.get('planner'),'triple_planner',case_ids)}
        errors={};results={};extensions=[]
        if restoring:
            for line in (folder/'request_journal.jsonl').read_text(encoding='utf8').splitlines():
                req=json.loads(line)
                meter.records[req['request_id']]=req
            for i,line in enumerate((folder/'progress.jsonl').read_text(encoding='utf8').splitlines(),1):
                row=json.loads(line)
                cid=row['candidate_id']
                if row['index']!=i or cid!=candidates[i-1]['candidate_id']:
                    raise ValueError('B1 candidate order changed')
                result={'predicted_decision':row['decision'],'status':'completed'}
                if row['error']:
                    errors[cid]=row['error']
                elif row['calls']:
                    audit_record=repository.get_audit(cid)
                    result['audit_id']=audit_record['audit_id']
                    if not any(v['response_status']=='ok' for v in audit_record['votes']):
                        result.update(status='failed',stop_reason='baseline_technical_incomplete')
                else:
                    result['stop_reason']='no_verified_evidence'
                results[cid]=result
            if any(set(req['case_ids'])-results.keys() for req in meter.records.values()):
                raise ValueError('unreconciled B1 request beyond checkpoint')
            save(folder/'resume.json',{'previous':str(previous),'restored':len(results)})
        def audit(cid):
            candidate=repository.get_revision(cid);document=document_for(candidate)
            svc=services([cid]) if group['method'] not in {'all_keep','rules'} else {'validators':[]}
            if group['method'] in {'all_keep','rules','single','majority'}:
                result=baseline(repository,candidate,document,effective,svc['validators'],group['method'])
            else:
                from review_agent.runtime import AgentRuntime
                owner=ReviewOrchestrator(repository,None,svc['validators'],config=effective,planner_client=svc['planner'])
                context={'request_cache_namespace':'experiment:'+group['id'],'experimental_policy':{a:True for a in group.get('ablations',[])},
                    'admission_policy':owner.admission_policy(),'open_candidate_experiment':True}
                # The production open orchestrator defaults to deterministic review.
                # Both controlled arms need the same tool runtime and different action policies.
                result=AgentRuntime(owner).run(cid,candidate['revision'],document,context=context)
            results[cid]=result
            errors.pop(cid,None)
        unavailable=Counter()
        for index,candidate in enumerate(candidates,1):
            if restoring and candidate['candidate_id'] in results: continue
            before=len(meter.records)
            try: audit(candidate['candidate_id'])
            except Exception as exc:
                from review_agent.review_observability import redact
                errors[candidate['candidate_id']]=type(exc).__name__+': '+redact(str(exc))
            finally:
                # A returned timeout may leave its transport thread running.
                # Fence other candidates and groups before dispatching again.
                if study:meter.snapshot()
            cid=candidate['candidate_id']
            with (folder/'progress.jsonl').open('a',encoding='utf8') as log:
                log.write(json.dumps({'index':index,'candidate_id':cid,'error':errors.get(cid),
                    'decision':results.get(cid,{}).get('predicted_decision') or results.get(cid,{}).get('decision'),
                    'calls':len(meter.records)-before,'fallback':switched})+'\n')
            with meter.lock:
                recent=list(meter.records.values())[before:]
            for family in {r['model_family'] for r in recent}:
                if family=='tencent_auto' and fallback_id and not switched:
                    continue
                requests_for_model=[r for r in recent if r['model_family']==family]
                if any(r['status']=='completed' for r in requests_for_model):
                    unavailable[family]=0
                    continue
                unavailable[family]+=1
                if unavailable[family]>=5 or any(r.get('http_status') in {401,402,403} for r in requests_for_model):
                    save(folder/'provider_stop.json',{'family':family,'candidate_id':cid,'index':index,
                        'consecutive_failures':unavailable[family]})
                    raise RuntimeError('Provider unavailable: '+family+'; stopping before further charges')
            if fallback_id and not switched and group['method'] not in {'single','all_keep','rules'}:
                failures=[r for r in recent if r['model_family']=='tencent_auto' and
                    r['status'] in {'failed','outcome_unknown'} and
                    (r.get('http_status') in {401,402,403,404,408,429,500,502,503,504}
                     or any(x in str(r.get('error_type','')).lower() for x in ('timeout','connection','connecterror','protocol','readerror')))]
                if failures and not any(r['model_family']=='tencent_auto' and r['status']=='completed' for r in recent):
                    effective=switch_provider(group,folder,cid,failures[-1])
        predictions=[]
        for original in candidates:
            cid=original['candidate_id'];current=repository.get_revision(cid);result=results.get(cid,{})
            audit_record=repository.get_audit(cid,result['audit_id']) if result.get('audit_id') else None
            rounds=(audit_record or {}).get('rounds',[])
            selected=next((r for r in rounds if r['proposal_digest']==result.get('selected_proposal_digest')),None)
            anchors=result.get('evidence_anchors') or (selected or (rounds[-1] if rounds else {})).get('evidence_bundle',{}).get('items',[])
            route=result.get('shadow_decision') or result.get('decision')
            prediction=result.get('predicted_decision') or {'auto_accept':'accept','auto_reject':'reject'}.get(route,'defer')
            if current!=review_copy(original):
                raise RuntimeError('fixed candidate changed during review')
            status=result.get('status','completed')
            if status not in {'timeout','interrupted','paused','failed','cancelled'}: status='completed'
            if cid in errors or status!='completed': prediction='defer'
            predictions.append({'candidate_id':cid,'revision':original['revision'],'candidate_content_hash':sha256_json(original),
                'candidate':original,'final_candidate':original,'final_revision':current['revision'],'decision':result.get('decision','manual_review'),
                'predicted_decision':prediction,'decision_is_official_admission':False,
                **({k:result.get(k) for k in ('research_operation','research_operation_basis','weight_snapshot')} if result.get('research_operation') else {}),
                'status':'failed' if cid in errors else status,'error':errors.get(cid),'audit_id':result.get('audit_id'),
                'stop_reason':result.get('stop_reason'),'budget':result.get('budget'),
                'projection_status':'not_run',
                'selected_round_id':result.get('selected_round_id'),'selected_proposal_digest':result.get('selected_proposal_digest'),
                'evidence_anchors':anchors,'issue_history':result.get('issue_history') or (audit_record or {}).get('context',{}).get('issue_history',[]),
                'configured_strategy':group['method'],'executed_strategy':(audit_record or {}).get('context',{}).get('executed_strategy',group['method'])})
        requests=meter.snapshot()
        save(folder/'predictions.json',predictions);save(folder/'extensions.json',extensions);save(folder/'requests.json',requests)
        summary={'id':group['id'],'method':group['method'],'ontology_mode':'open','ablations':group.get('ablations',[]),
            'population_hash':manifest['manifest_hash'],'initial_release_id':None,'final_release_id':None,
            'memory_scope_hash':scope_hash(scope),'seeded_training_cases':0,'limits':limits,'runtime_seconds':time.monotonic()-started,
            'completed':sum(p['status']=='completed' for p in predictions),'failed':sum(p['status']=='failed' for p in predictions),
            'status_counts':dict(Counter(p['status'] for p in predictions)),'usage':usage_metrics(requests,spec.get('prices')),
            'formal_admission_count':sum(len(repository.current_admitted_contributions(c['candidate_id'])['desired']) for c in candidates)}
        summary['case_accounts']=[repository.case_status(repository.ensure_case(c['candidate_id'],effective['case_budget'])) for c in candidates]
        summary['model_pool']=reference_pool
        with repository.connect() as connection:
            summary['unhandled_jobs']=connection.execute("SELECT count(*) FROM jobs WHERE status='queued'").fetchone()[0]
        summary['artifact_sha256']={name:hashlib.sha256((folder/name).read_bytes()).hexdigest() for name in ('predictions.json','extensions.json','requests.json')}
        save(folder/'summary.json',summary);summaries.append(summary)
    report={'version':'controlled_review_experiment_v1','groups':summaries,'population_hash':manifest['manifest_hash'],
        'evaluation_partition':partition,
        'truth_labels_used_during_execution':False,'quality_evaluated':False}
    if study:report['study_budget']=study.snapshot()
    save(output/'experiment_result.json',report)
    return report


def sample_inputs(directory):
    """Read only frozen originals and source indexes. Never open the label CSV."""
    from document.hierarchy_index import load_document_index
    directory=Path(directory)
    meta=json.loads((directory/'清单.json').read_text(encoding='utf-8-sig'))
    source=directory/'候选原始版本.jsonl'
    if hashlib.sha256(source.read_bytes()).hexdigest()!=meta['files_sha256'][source.name]:
        raise ValueError('original candidate file changed')
    rows=[json.loads(line) for line in source.read_text(encoding='utf-8-sig').splitlines() if line.strip()]
    if not rows or len(rows)!=meta['sample_count'] or len({r['sample_id'] for r in rows})!=len(rows):
        raise ValueError('sample count or identity mismatch')
    originals=[]
    for row in rows:
        candidate=row['original_candidate']
        if sha256_json(candidate)!=row['input_hash'] or candidate['revision']!=1:
            raise ValueError('changed original candidate '+row['sample_id'])
        originals.append(candidate)
    documents=[]
    for book in meta['books']:
        path=Path(book['canonical_index_path'])
        if hashlib.sha256(path.read_bytes()).hexdigest()!=book['canonical_index_sha256']:
            raise ValueError('source index changed for '+book['book'])
        documents.append(load_document_index(path,require_verified=True))
    manifest=freeze_manifest(originals,run_id=meta['dataset_version'],settings={
        'formal_freeze':meta.get('formal_freeze',False),'originals_sha256':meta['files_sha256'][source.name],
        'development_exclusions_complete':meta.get('development_exclusions_complete',False)})
    return originals,documents,manifest


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spec',required=True)
    parser.add_argument('--sample-dir',help='Experiment A directory with original JSONL and source index manifest')
    parser.add_argument('--candidates')
    parser.add_argument('--documents')
    parser.add_argument('--initial-release',help='Deprecated and ignored in open review')
    parser.add_argument('--config',default='config/review_agent.json')
    parser.add_argument('--output')
    parser.add_argument('--resume-b1',help='Completed B1 prefix from a stopped experiment directory')
    parser.add_argument('--preflight',action='store_true',help='Verify inputs and model settings without calling providers')
    parser.add_argument('--manifest')
    parser.add_argument('--development-candidates',help='Frozen development candidates used to detect test leakage')
    args=parser.parse_args()
    if not args.preflight and not args.output: parser.error('--output required for execution')
    def read(path): return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if args.sample_dir:
        if args.candidates or args.documents or args.manifest:
            parser.error('sample directory already supplies candidates, documents and manifest')
        candidates,documents,manifest=sample_inputs(args.sample_dir)
    else:
        if not args.candidates or not args.documents:
            parser.error('supply --sample-dir or both --candidates and --documents')
        from document.hierarchy_index import load_document_index
        documents=[load_document_index(p,require_verified=True) for p in read(args.documents)]
        candidates=read(args.candidates)
        manifest=read(args.manifest) if args.manifest else None
    result=run_experiment(read(args.spec),candidates,documents,output=args.output,config=read(args.config),
        manifest=manifest,preflight=args.preflight,resume_b1=args.resume_b1,
        development_candidates=read(args.development_candidates) if args.development_candidates else None)
    print(json.dumps(result if args.preflight else {'output':args.output,'groups':len(result['groups']),'quality_evaluated':False}))


if __name__=='__main__': main()
