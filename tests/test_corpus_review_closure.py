"""Regression checks for the actual isolation, action and definition boundaries."""
from copy import deepcopy
from contextlib import nullcontext
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock
from unittest.mock import patch

from evaluation.corpus_review_workspace import activate,current_review_complete,file_hash
from review_agent.action_policy import ActionPolicy
from review_agent.agent_state import AgentState,AgentBudget
from review_agent.contracts import sha256_json
from review_agent.repository import ReviewRepository
from review_agent.planner_contracts import ActionError,TOOL_SCHEMAS,RESOLUTION_TOOLS

ROOT=Path(__file__).resolve().parents[1]


def state_for_actions():
    qualifiers={'polarity':'positive','modality':'asserted','condition':None,'time_scope':None,'applicability':None,'quantifier':None}
    candidate={'candidate_id':'c','revision':1,'document_version':'doc-v','contract_version':'extraction_candidate_v4',
        'ontology_release_id':'rel','ontology_version':'ov','profile_hash':'pv',
        'triple':{'head':'Device A','tail':'Device B','surface_relation':'connects','relation_id':'R','head_type':'C','tail_type':'C',
                  'qualifiers':qualifiers,'qualifier_status':{k:'unknown' for k in qualifiers},'tail_kind':'entity'}}
    state=AgentState(candidate,{'resolution_snapshots_enabled':True,'agent_resolution_policy':{'ontology_pipeline_enabled':True},
        'resolution_allowed_tools':[*TOOL_SCHEMAS,*RESOLUTION_TOOLS,'review_dispute']},'audit')
    state.ontology_checked=True
    item={'evidence_id':'e','quote':'Device A connects Device B.','anchor_valid':True}
    state.archive=[item];state.bundle={'items':[item],'evidence_hash':'eh'}
    state.ontology_lookup={'scope':'full_frozen_ontology','candidate_revision':1,'matched_ids':['R'],
        'matched_definitions':[],'mapping_preflight':{'relation_candidates':[{'id':'R','missing_information':['definition_missing_in_bound_release']}],
            'entities':{},'proposal_ready':False}}
    validation={'round_id':1,'votes':[],'consensus':{'source_support_consensus':{'result':'supported'},'eligible_voter_ids':[],
        'expression_status':'unresolved','knowledge_scope':'general','scope_confirmed':True,
        'review_axes':{'mapping':{'status':'context_incomplete'},'source':{'status':'supported'},'expression':{'status':'unresolved'}}}}
    state.current_validation=lambda:validation
    state.consensus=validation['consensus']
    return state,validation


class WorkspaceTests(unittest.TestCase):
    def test_empty_initial_catalogue_can_start_a_streaming_review_session(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'outputs') as temp:
            root=Path(temp);repo=ReviewRepository(root/'review.sqlite3');repo.initialize()
            engine=SimpleNamespace(directory=root,repository=repo,release_root=root/'releases',config={},state={})
            activate(engine)
            self.assertTrue(engine.release_root.is_dir())
            self.assertFalse((root/'releases').exists())
            self.assertEqual(engine.config['database_path'],str(engine.repository.database_path))

    def test_persistent_real_clone_preserves_intake_and_shares_billing(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'outputs') as temp:
            root=Path(temp);repo=ReviewRepository(root/'review.sqlite3');repo.initialize()
            with repo.transaction() as c:
                c.execute('CREATE TABLE sentinel(value TEXT)');c.execute("INSERT INTO sentinel VALUES('raw')")
            releases=root/'releases';releases.mkdir();(releases/'immutable.json').write_text('{}',encoding='utf-8')
            account=object()
            def engine():return SimpleNamespace(directory=root,repository=repo,release_root=releases,config={'mode':'shadow'},state={},budget=account)
            before=file_hash(repo.database_path);first=engine();record=activate(first)
            from review_agent.shadow_revision import verify_isolation
            manifest=verify_isolation(first.repository)
            self.assertEqual(manifest['revision_scope'],'per_candidate')
            with first.repository.transaction() as c:c.execute("UPDATE sentinel SET value='reviewed'")
            with repo.connect() as c:self.assertEqual(c.execute('SELECT value FROM sentinel').fetchone()[0],'raw')
            c.close()
            self.assertEqual(before,file_hash(repo.database_path));self.assertIs(first.budget,account)
            second=engine();self.assertEqual(activate(second),record)
            with second.repository.connect() as c:self.assertEqual(c.execute('SELECT value FROM sentinel').fetchone()[0],'reviewed')
            c.close()
            self.assertFalse((Path(record['session'])/'working'/'provider_account.sqlite3').exists())
            with sqlite3.connect(Path(manifest['source'])) as c:c.execute("UPDATE sentinel SET value='tampered'")
            c.close()
            with self.assertRaisesRegex(ValueError,'baseline/settings/isolation changed'):activate(engine())

    def test_old_or_incomplete_decisions_cannot_suppress_fresh_review(self):
        from review_agent.batch import versions_for
        with sqlite3.connect(':memory:') as c:
            c.execute('CREATE TABLE decisions(candidate_id,revision,active,audit_id)')
            c.execute('CREATE TABLE audit_runs(audit_id,status,context_json)')
            c.execute("INSERT INTO decisions VALUES('c',1,1,'a')")
            c.execute("INSERT INTO audit_runs VALUES('a','completed','{}')")
            repo=SimpleNamespace(connect=lambda:c);config={}
            self.assertFalse(current_review_complete(repo,'c',1,config))
            context={**versions_for(config),'independent_review_completed':False}
            c.execute('UPDATE audit_runs SET context_json=?',(json.dumps(context),))
            self.assertFalse(current_review_complete(repo,'c',1,config))
            context['independent_review_completed']=True
            c.execute('UPDATE audit_runs SET context_json=?',(json.dumps(context),))
            self.assertTrue(current_review_complete(repo,'c',1,config))
            context['review_closure_version']='old'
            c.execute('UPDATE audit_runs SET context_json=?',(json.dumps(context),))
            # Basic profiles have no closure contract; resolution profiles do.
            config={'agent_resolution':{'enabled':True}}
            self.assertFalse(current_review_complete(repo,'c',1,config))


class ActionClosureTests(unittest.TestCase):
    def policy(self):return ActionPolicy({'allowed_tools':[*TOOL_SCHEMAS,*RESOLUTION_TOOLS,'review_dispute'],
                                         'enable_resolution':True,'enable_dispute_review':True})

    def test_coverage_planning_and_execution_reject_the_same_missing_source(self):
        from review_agent.ontology_coverage import review,unavailable_reason
        state,validation=state_for_actions();validation['consensus']['source_support_consensus']['result']='insufficient'
        reason=unavailable_reason(state)
        self.assertEqual(self.policy().blocked_tools(state)['assess_ontology_coverage'],reason)
        runtime=SimpleNamespace(state=state)
        with self.assertRaisesRegex(ActionError,'current independent source support'):review(runtime,[],[])

    def test_fallback_drains_a_funded_source_step_before_finish(self):
        from review_agent.runtime import AgentRuntime
        state,_=state_for_actions()
        budget=AgentBudget({'max_tool_calls':30,'max_llm_calls_per_candidate':60,'total_timeout_seconds':60})
        runtime=SimpleNamespace(state=state,budget=budget,policy=self.policy())
        action=AgentRuntime.deterministic_action(runtime)
        self.assertIn(action['action'],{'inspect_context','search_evidence'})
        self.policy().validate_request(action,state,budget)

    def test_definition_completion_breaks_mapping_cycle_but_never_approves_candidate(self):
        from review_agent.extension_eligibility import extension_eligibility
        state,validation=state_for_actions()
        state.candidate['triple']['tail_kind']='proposition'
        state.issues=[{'code':'QUALIFIER_MISMATCH','status':'open'}]
        eligibility=extension_eligibility(state)
        self.assertIn('revise_definition',eligibility['allowed_change_kinds'])
        self.assertNotIn('add_object_property',eligibility['allowed_change_kinds'])
        self.assertEqual(state.consensus['expression_status'],'unresolved')
        validation['consensus']['source_support_consensus']['result']='insufficient'
        self.assertNotIn('revise_definition',extension_eligibility(state)['allowed_change_kinds'])

    def test_bad_revision_fails_in_preflight_before_allocating_any_calls(self):
        state,_=state_for_actions()
        action={'action':'prepare_revision','arguments':{'changes':{'head':'Device A'}},'target_issue':'expression','rationale_summary':'check'}
        with self.assertRaisesRegex(ActionError,'substantive changed field'):self.policy().validate_request(action,state)
        self.assertEqual(state.revision_drafts,[])

    def test_definition_choice_schema_checks_its_exact_change_kind(self):
        from review_agent.schema_validation import schema_errors
        from review_agent.extension_eligibility import proposed_change_schemas
        schema={'type':'object','required':['change_kind','proposed_changes'],
            'allOf':[{'if':{'properties':{'change_kind':{'const':'revise_definition'}}},
                      'then':{'properties':{'proposed_changes':proposed_change_schemas()['revise_definition']}}}]}
        self.assertEqual(schema_errors({'change_kind':'revise_definition','proposed_changes':{'term_id':'R','definition':'Source definition'}},schema),[])
        self.assertTrue(schema_errors({'change_kind':'revise_definition','proposed_changes':{'term_id':'R','definition':42}},schema))
        self.assertTrue(schema_errors({'change_kind':'revise_definition','proposed_changes':{'label':'Invent new term'}},schema))

    def test_agent_view_sends_only_retrieved_ontology_and_related_parameter_ids(self):
        from review_agent.planner_view import planner_view
        state,_=state_for_actions()
        state.context['full_coverage_catalogue']={'properties':[{'id':'UNRELATED_GLOBAL_PROPERTY','definition':'global-only-marker'}]}
        state.ontology_lookup['retrieved_context']={'properties':[{'id':'R','label':'connects'}],'classes':[{'id':'C','label':'Device'}]}
        state.ontology_lookup['full_reference_catalog']={'properties':[{'id':'UNRELATED_LEGACY_PROPERTY'}]}
        budget=AgentBudget({'max_tool_calls':30,'max_llm_calls_per_candidate':60,'total_timeout_seconds':60})
        with patch('ontologyBuild.release_service.load_release',side_effect=AssertionError('planner must not load the full release')):
            payload=planner_view(state,budget,self.policy().definitions())
        encoded=json.dumps(payload,ensure_ascii=False)
        self.assertNotIn('full_coverage_catalogue',payload)
        self.assertNotIn('UNRELATED_GLOBAL_PROPERTY',encoded)
        self.assertNotIn('UNRELATED_LEGACY_PROPERTY',encoded)
        self.assertEqual(payload['ontology_view']['returned_scope'],'candidate_relevant_subgraph')
        contract=payload['action_parameter_schemas']['assess_ontology_coverage']['properties']['exclusions']
        self.assertEqual(contract['minItems'],0)
        self.assertEqual(contract['items']['properties']['relation_id']['enum'],['R'])

    def test_partial_planner_hypotheses_do_not_weaken_independent_gap_verification(self):
        from review_agent.ontology_coverage import validate_exclusions,errors
        state,_=state_for_actions();properties=[{'id':'R'},{'id':'OTHER'}]
        validate_exclusions([{'relation_id':'R','evidence_ids':['e'],'note':'Source-grounded hypothesis'}],properties,state.bundle)
        validate_exclusions([],properties,state.bundle)
        result={'assessment':'gap_confirmed','reviewed_relation_ids':['R'],'source_evidence_ids':['e'],'note':'partial review'}
        self.assertTrue(errors(result,{'properties':properties,'evidence_bundle':state.bundle}))
        result['reviewed_relation_ids']=['R','OTHER']
        self.assertEqual(errors(result,{'properties':properties,'evidence_bundle':state.bundle}),[])


class CorpusDriverTests(unittest.TestCase):
    def test_driver_applies_reviewed_mapping_then_runs_a_fresh_committee(self):
        from tests.test_ontology_extension_agent import OntologyExtensionTests,action
        from evaluation.full_corpus_experiment import Experiment
        from document.hierarchy_index import build_document_index,split_markdown_text,persist_document_index
        from extract_triplets.candidate_contract import normalize_candidate
        from extract_triplets.pipeline_v4 import source_scope
        from review_agent.experiment_profiles import build_config
        from review_agent.llm_clients import MockLLMClient
        from review_agent.response_contract_v8 import CHECK_NAMES
        from ontologyBuild.release_catalog import ReleaseCatalog
        f=OntologyExtensionTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        quote='Device A connects Device B.'
        index=build_document_index(split_markdown_text(quote,'mapping-loop',600,0))
        path=persist_document_index(index,f.folder/'mapping-source.json')
        f.repo.create_run({'run_id':'mapping-loop','mode':'shadow','document_path':str(path),'source_index_hash':index['index_content_hash'],
            'ontology_path':str(f.base.snapshot_path),'ontology_hash':f.base.manifest['ontology_version'],'candidate_contract_version':'extraction_candidate_v4'})
        raw={**deepcopy(f.candidate['triple']),'head':'Device A','tail':'Device B','surface_relation':'links',
             'head_type_candidate':'C','tail_type_candidate':'C','evidence_quotes':[quote]}
        candidate=normalize_candidate(raw,index=index,scope=source_scope(index,index['chunks'][0]),ontology=f.base.ontology,
            release_binding=f.base.binding(),run_id='mapping-loop',ordinal=0,prompt_hash='mock-mapping-loop')
        f.repo.add_candidate(candidate)
        # Force the first ontology rebind to create the root account before the
        # audit starts; it must use the frozen experiment limits, not defaults.
        newer=deepcopy(f.schema)
        newer['classes']['C_unused']={'id':'C_unused','label':'spare component','definition':'An unrelated fixture class.'}
        ReleaseCatalog(f.root).publish(f.artifact(newer),expected_base_release_id=f.base.manifest['release_id'],
            approval={'status':'approved','approved_by':'fixture','reason':'test budget initialization before ontology rebind'})
        with f.repo.transaction() as c:c.execute("UPDATE jobs SET status='cancelled'")
        def vote(p):
            if p.get('task_type')=='candidate_revision_review' or p.get('contract_version')=='candidate_revision_v1':
                eid=p['evidence_ids'][0]
                return {'decision':'approve','field_reviews':[{'field':field,'status':'supported','evidence_ids':[eid],'note':'MOCK checked mapping'} for field in p['changed_fields']],
                    'supporting_evidence_ids':[eid],'counter_evidence_ids':[],'counterevidence_reviewed_ids':p['protected_evidence_ids'],'rationale_summary':'MOCK source bound revision'}
            eid=p['allowed_evidence_ids'][0];relation=p['candidate']['triple'].get('relation_id')
            dims={n:{'status':'pass','evidence_ids':[eid],'note':'MOCK source and mapping check','issue_code':None} for n in CHECK_NAMES}
            dims['triple_support']['status']='supported';dims['knowledge_scope']['status']='general'
            dims['mapping'].update(status='matched' if relation else 'unassigned',relation_id=relation,competing_relation_ids=[])
            return {'dimensions':dims,'expression_findings':[],'evidence_assessments':[{'evidence_id':eid,'role':'support','note':'MOCK source'}],
                'primary_evidence_ids':[eid],'counterevidence_reviewed_ids':p['allowed_evidence_ids'],'requested_context':None,'suggested_revision':None}
        def plan(p):
            ids=p['valid_evidence_ids']
            return action('propose_mapping',relation_id='R_old',head_type='C',tail_type='C',identity_evidence={'head':ids,'tail':ids},
                type_evidence={s:{'basis':'source','evidence_ids':ids,'note':'MOCK source identifies devices'} for s in ('head','tail')},
                competing_relations=[],evidence_ids=ids,reason='Source-grounded existing mapping')
        config=build_config(f.config,profile='agent_resolution',directory=f.folder)
        config['planner'].update(model='fixture_planner',family='fixture_planner')
        voters=[{**v,'client':MockLLMClient(vote,model_id=v['model_id'],model_family=v['model_family'])} for v in f.voters]
        engine=SimpleNamespace(directory=f.folder,repository=f.repo,release_root=f.root,config=config,state={'stage_status':{}},
            budget=SimpleNamespace(check=lambda:None,snapshot=lambda:{'quarantined_owners':[]},request_scope=lambda stage,owner:nullcontext()),index=index,voters=voters,
            planner=MockLLMClient(plan,model_id='fixture_planner',model_family='fixture_planner'),ontology_planner=None,
            check_code=lambda:None,event=Mock(),progress=Mock())
        Experiment.review_candidates(engine,[candidate])
        current=engine.repository.get_candidate(candidate['candidate_id'])
        self.assertEqual(current['revision'],3)
        decision=engine.repository.latest_decision(candidate['candidate_id'])
        self.assertEqual(decision['review_outcome']['recommendation'],'admit')
        audit=engine.repository.get_audit(candidate['candidate_id'],decision['audit_id'])
        self.assertTrue(audit['context']['agent_resolution_policy']['final_review_only'])
        self.assertEqual({v['object_revision'] for v in audit['votes']},{3})
        with engine.repository.connect() as c:
            limits=json.loads(c.execute('SELECT limits_json FROM review_cases WHERE candidate_id=?',(candidate['candidate_id'],)).fetchone()[0])
        self.assertEqual(limits['tokens'],config['case_budget']['tokens'])
        self.assertEqual(limits['llm_calls'],config['case_budget']['llm_calls'])
        self.assertEqual(f.repo.get_candidate(candidate['candidate_id'])['revision'],1)
        self.assertIsNone(f.repo.latest_decision(candidate['candidate_id']))

    def test_missing_definition_is_reviewed_published_and_candidate_rechecked(self):
        from tests.test_ontology_extension_agent import OntologyExtensionTests,ontology_vote,action
        from evaluation.full_corpus_experiment import Experiment
        from document.hierarchy_index import build_document_index,split_markdown_text,persist_document_index
        from extract_triplets.candidate_contract import normalize_candidate
        from extract_triplets.pipeline_v4 import source_scope
        from ontologyBuild.release_catalog import ReleaseCatalog
        from review_agent.admission import canonicalize_revision
        from review_agent.experiment_profiles import build_config
        from review_agent.llm_clients import MockLLMClient
        from review_agent.response_contract_v8 import CHECK_NAMES
        f=OntologyExtensionTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        schema=deepcopy(f.schema);schema['object_properties']['R_old'].pop('definition')
        base=ReleaseCatalog(f.root).publish(f.artifact(schema),expected_base_release_id=f.base.manifest['release_id'],
            approval={'status':'approved','approved_by':'fixture','reason':'test missing definition'})
        quote='Device A connects Device B. Connection between devices means a link joining the two devices.'
        index=build_document_index(split_markdown_text(quote,'definition-loop',600,0))
        path=persist_document_index(index,f.folder/'definition-source.json')
        f.repo.create_run({'run_id':'definition-loop','mode':'shadow','document_path':str(path),'source_index_hash':index['index_content_hash'],
            'ontology_path':str(base.snapshot_path),'ontology_hash':base.manifest['ontology_version'],'candidate_contract_version':'extraction_candidate_v4'})
        raw={**deepcopy(f.candidate['triple']),'head':'Device A','tail':'Device B','surface_relation':'connects',
             'head_type_candidate':'C','tail_type_candidate':'C','evidence_quotes':[quote]}
        candidate=normalize_candidate(raw,index=index,scope=source_scope(index,index['chunks'][0]),ontology=base.ontology,
            release_binding=base.binding(),run_id='definition-loop',ordinal=0,prompt_hash='mock-definition-loop')
        candidate['triple'].update(relation_id='R_old',head_type='C',tail_type='C')
        candidate=canonicalize_revision(f.repo,candidate);f.repo.add_candidate(candidate)
        with f.repo.transaction() as c:c.execute("UPDATE jobs SET status='cancelled'")
        def vote(p):
            if 'ontology_check' not in p:return ontology_vote(p)
            eid=p['allowed_evidence_ids'][0]
            dims={n:{'status':'pass','evidence_ids':[eid],'note':'MOCK independently checked source','issue_code':None} for n in CHECK_NAMES}
            dims['triple_support']['status']='supported';dims['knowledge_scope']['status']='general'
            dims['mapping'].update(status='matched',relation_id='R_old',competing_relation_ids=[])
            return {'dimensions':dims,'expression_findings':[],
                'evidence_assessments':[{'evidence_id':eid,'role':'support','note':'MOCK source'}],
                'primary_evidence_ids':[eid],'counterevidence_reviewed_ids':p['allowed_evidence_ids'],'requested_context':None,'suggested_revision':None}
        voters=[{**v,'client':MockLLMClient(vote,model_id=v['model_id'],model_family=v['model_family'])} for v in f.voters]
        def plan(p):
            choice=next(c for c in p['legal_choices'] if c['tool']=='request_ontology_extension')
            parameters={'change_kind':'revise_definition','description':'Complete existing missing definition',
                'proposed_changes':{'term_id':'R_old','definition':'Connection between devices means a link joining the two devices.'},
                'evidence_ids':p['source_supported_evidence_ids'][:1]}
            return {'choice_id':choice['choice_id'],'parameters':{k:v for k,v in parameters.items() if k not in choice['fixed_arguments']}}
        def ontology_plan(p):
            history=p['history']
            if not history:return action('search_existing_schema',query='connects connection')
            if len(history)==1:return action('retrieve_definition_evidence',query='connection between devices',scope='current_chunk',limit=3)
            if not p['delta']:return action('propose_schema_delta',operations=[{'kind':'revise_definition','target':'R_old',
                'changes':{'definition':'Connection between devices means a link joining the two devices.'},
                'evidence_ids':[e['evidence_id'] for e in p['evidence_catalog']]}])
            for key,tool in (('structure','validate_schema_structure'),('impact','analyze_schema_impact'),('competency','run_competency_checks'),('reasoner','run_reasoner_checks')):
                if key not in p['check_records']:return action(tool)
            if not p['current_validation']:return action('run_ontology_validation')
            return action('finish_extension_review',stop_reason='independent definition review complete')
        config=build_config(f.config,profile='ontology_resolution_learning',directory=f.folder)
        config['planner'].update(model='fixture_planner',family='fixture_planner')
        config['memory']['experience']['enabled']=False
        config['ontology_extension']['durable_requests']=False  # Local mocks have no provider transport.
        engine=SimpleNamespace(directory=f.folder,repository=f.repo,release_root=f.root,config=config,state={'stage_status':{}},
            budget=SimpleNamespace(check=lambda:None,snapshot=lambda:{'quarantined_owners':[]},request_scope=lambda stage,owner:nullcontext()),index=index,voters=voters,
            planner=MockLLMClient(plan,model_id='fixture_planner',model_family='fixture_planner'),ontology_planner=MockLLMClient(ontology_plan),
            check_code=lambda:None,event=Mock(),progress=Mock())
        Experiment.review_candidates(engine,[candidate])
        with engine.repository.connect() as c:
            tasks=[json.loads(r[0]) for r in c.execute("SELECT task_json FROM shared_definition_tasks WHERE term_id='R_old'")]
        diagnosis=engine.repository.get_audit(candidate['candidate_id'])
        self.assertTrue(any(t['status']=='published' for t in tasks),{
            'events':[(x.args[0],x.args[2].get('error_type'),x.args[2].get('reason'),x.args[2].get('recommendation')) for x in engine.event.call_args_list],
            'issues':[i['description'] for i in diagnosis['context'].get('issue_history',[])]})
        current=engine.repository.get_candidate(candidate['candidate_id'])
        self.assertEqual(current['revision'],2)
        decision=engine.repository.latest_decision(candidate['candidate_id'])
        self.assertIsNotNone(decision,engine.event.call_args_list)
        self.assertEqual(decision['review_outcome']['recommendation'],'admit',decision['review_outcome'])
        audit=engine.repository.get_audit(current['candidate_id'],decision['audit_id'])
        self.assertEqual({v['object_revision'] for v in audit['votes']},{2})
        self.assertEqual(f.repo.get_candidate(candidate['candidate_id'])['revision'],1)

    def test_driver_reviews_publishes_and_reaudits_in_the_clone(self):
        from tests.test_ontology_extension_agent import OntologyExtensionTests,ontology_vote,action
        from evaluation.full_corpus_experiment import Experiment
        from ontology_review.publisher import current_release_id
        from review_agent.llm_clients import MockLLMClient
        f=OntologyExtensionTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        original_hash=file_hash(f.repo.database_path)
        original_votes=sha256_json(f.repo.get_audit(f.candidate['candidate_id'],f.source_result['audit_id'])['votes'])
        # A single local mock roster serves the two independent task contracts.
        source_vote=f.source_voters[0]['client']._callable
        voters=[{**v,'client':MockLLMClient(lambda p:source_vote(p) if 'ontology_check' in p else ontology_vote(p),
                    model_id=v['model_id'],model_family=v['model_family'])} for v in f.voters]
        def plan(p):
            if not p['ontology_checked']:return action('inspect_ontology',relation_id=p['candidate'].get('relation_id'),issue='check published schema')
            if not p['current_validation']:return action('run_validation')
            return action('finish_review',stop_reason='all frozen checks complete',unresolved_issues=[],evidence_ids=[])
        budget=SimpleNamespace(check=lambda:None,snapshot=lambda:{'quarantined_owners':[]},request_scope=lambda stage,owner:nullcontext())
        engine=SimpleNamespace(directory=f.folder,repository=f.repo,release_root=f.root,
            config={**deepcopy(f.config),'agent_resolution':{'enabled':False},'case_budget':{}},state={'stage_status':{}},budget=budget,
            index=f.index,voters=voters,planner=MockLLMClient(plan),ontology_planner=MockLLMClient(f.plan),
            check_code=lambda:None,event=Mock(),progress=Mock())
        Experiment.review_candidates(engine,[f.candidate])
        task=engine.repository.extension_status(f.extension_id)
        self.assertEqual(task['status'],'published',task)
        current=engine.repository.get_candidate(f.candidate['candidate_id'])
        self.assertEqual(current['revision'],2)
        self.assertEqual(current['ontology_release_id'],task['published_release_id'])
        decision=engine.repository.latest_decision(current['candidate_id'])
        self.assertIsNotNone(decision,engine.event.call_args_list)
        audit=engine.repository.get_audit(current['candidate_id'],decision['audit_id'])
        self.assertTrue(audit['context']['independent_review_completed'],{
            'votes':[(v.get('response_status'),v.get('error')) for v in audit['votes']],
            'stop':audit['context'].get('agent_stop_reason'),'issues':audit['context'].get('issue_history')})
        self.assertEqual(len(audit['votes']),3)
        self.assertEqual({v['object_revision'] for v in audit['votes']},{2})
        self.assertEqual(current_release_id(f.root),f.base.manifest['release_id'])
        self.assertEqual(f.repo.get_candidate(current['candidate_id'])['revision'],1)
        self.assertEqual(file_hash(f.repo.database_path),original_hash)
        self.assertEqual(sha256_json(f.repo.get_audit(current['candidate_id'],f.source_result['audit_id'])['votes']),original_votes)
        # Resume does not repeat the completed extension or triple committee.
        before=sum(len(v['client'].calls) for v in voters)
        Experiment.review_candidates(engine,[f.candidate])
        self.assertEqual(sum(len(v['client'].calls) for v in voters),before)


if __name__=='__main__':unittest.main()
