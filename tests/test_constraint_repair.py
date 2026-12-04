"""Source support may open a modeling review, but cannot waive admission."""
import copy
import unittest

from ontologyBuild.release_catalog import ReleaseCatalog
from review_agent.constraint_repair import POLICY, plan
from review_agent.contracts import fact_key_for, proposal_digest, sha256_json
from review_agent.llm_clients import MockLLMClient
from review_agent.ontology_guard import OntologyGuard, load_snapshot
from review_agent.orchestrator import ReviewOrchestrator
from review_agent.response_contract_v7 import CHECK_NAMES
from schema.fact_identity import relation_semantic_hash
from tests import test_ontology_extension_agent as fixtures


class ConstraintRepairTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.OntologyExtensionTests(methodName='runTest')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        schema=copy.deepcopy(self.f.base.ontology)
        schema['classes']['D']={'id':'D','label':'system','definition':'A modeled system containing devices.'}
        self.f.base=ReleaseCatalog(self.f.root).publish(self.f.artifact(schema),
            approval={'status':'approved','approved_by':'fixture','reason':'fixture additional class'},
            expected_base_release_id=self.f.base.manifest['release_id'])

    def run_case(self, mode='active', enabled=True, ordinal=0, override=None, spent_extension=False):
        f=self.f
        c=copy.deepcopy(f.candidate)
        c.update(f.base.binding(),candidate_id=c['candidate_id']+'_repair_'+str(ordinal))
        c['triple'].update(relation_id='R_old',head_type='D',tail_type='C',mapping_status='matched',
            relation_semantic_hash=relation_semantic_hash(f.base.ontology,'R_old'))
        c.update(fact_key_state='canonical',fact_key=fact_key_for(c))
        f.repo.add_candidate(c)
        if spent_extension:
            case=f.repo.ensure_case(c['candidate_id'])
            with f.repo.transaction(immediate=True) as conn:
                f.repo._charge_cases(conn,[case],{'extension_requests':1},'fixture_spent_extension',
                                     'triple_review',c['candidate_id'])
        def respond(payload):
            eid=payload['allowed_evidence_ids'][0]
            dims={n:{'status':'pass','evidence_ids':[eid],'note':'MOCK independently checked',
                     'issue_code':None} for n in CHECK_NAMES}
            dims['triple_support']['status']='supported'
            dims['knowledge_scope']['status']='general'
            dims['mapping'].update(status='constraint_conflict',relation_id='R_old',competing_relation_ids=[])
            value={'dimensions':dims,'expression_findings':[],
                'evidence_assessments':[{'evidence_id':eid,'role':'support','note':'MOCK source'}],
                'primary_evidence_ids':[eid],'counterevidence_reviewed_ids':[],
                'requested_context':None,'suggested_revision':None}
            return override(value) if override else value
        voters=[{'id':s,'model_id':s,'model_family':s,'client':MockLLMClient(respond,model_id=s,model_family=s)}
                for s in 'abc']
        config={**f.config,'mode':mode,'validator_contract_version':'validator_response_v8',
            'planner':{'enabled':False,'strategy':'deterministic'},
            'ontology_extension':{'enabled':True,'auto_publish_enabled':False,
                                  'constraint_repair':{'enabled':enabled}},
            'consensus':{**f.config['consensus'],'max_rounds':1}}
        owner=ReviewOrchestrator(f.repo,OntologyGuard(load_snapshot(f.base.ontology)),voters,config=config)
        result=owner.audit_candidate(c['candidate_id'],1,f.index)
        audit=f.repo.get_audit(c['candidate_id'],result['audit_id'])
        return c,result,audit,owner

    def test_current_unanimous_conflict_submits_review_and_preserves_admission_block(self):
        c,result,audit,owner=self.run_case()
        self.assertEqual(result['constraint_repair']['status'],'submitted',result)
        self.assertTrue(result['committed'],result)
        self.assertEqual(result['decision'],'manual_review')
        self.assertEqual(result['workflow_state'],'awaiting_ontology_review')
        self.assertEqual(result['review_axes']['mapping']['status'],'conflict')
        self.assertEqual(result['admission_consensus']['result'],'unresolved')
        task=self.f.repo.extension_status(result['pending_extension_id'])
        self.assertEqual(task['proposed_changes'],{'term_id':'R_old','domain':['C','D']})
        self.assertEqual(task['risk_category'],'high_impact')
        self.assertFalse(task['auto_publish_enabled'])
        self.assertEqual(task['execution_status'],'queued')
        self.assertEqual(task['subscriptions'][0]['expected_row_version'],self.f.repo.get_candidate(c['candidate_id'])['row_version'])
        self.assertEqual(len(audit['votes']),3)
        self.assertEqual(len(ReleaseCatalog(self.f.root).history()),2)
        with self.f.repo.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM import_outbox').fetchone()[0],0)

    def test_shadow_creates_only_a_draft_and_disabled_preserves_old_behavior(self):
        _,result,_,_=self.run_case(mode='shadow')
        self.assertEqual(result['constraint_repair']['status'],'proposed',result)
        self.assertIsNone(result['pending_extension_id'])
        _,result,audit,_=self.run_case(enabled=False,ordinal=1)
        self.assertNotIn('constraint_repair',result)
        self.assertNotIn('constraint_repair_policy',audit['rounds'][0])

    def test_same_relation_and_endpoint_types_share_one_review_task(self):
        _,first,_,_=self.run_case()
        _,second,_,_=self.run_case(ordinal=1)
        self.assertEqual(first['pending_extension_id'],second['pending_extension_id'])
        task=self.f.repo.extension_status(first['pending_extension_id'])
        self.assertEqual(len(task['subscriptions']),2)
        self.assertEqual(len(task['queue_jobs']),1)

    def test_extension_budget_exhaustion_preserves_completed_review(self):
        _,result,audit,_=self.run_case(spent_extension=True)
        self.assertTrue(result['committed'],result)
        self.assertEqual(result['constraint_repair']['reason'],'extension_case_budget_exhausted')
        self.assertEqual(result['constraint_repair']['status'],'blocked')
        self.assertIsNone(result['pending_extension_id'])
        self.assertEqual(result['workflow_state'],'mapping_review')
        self.assertEqual(audit['status'],'completed')

    def test_counterevidence_and_binding_or_semantic_errors_cannot_request_widening(self):
        c,result,audit,owner=self.run_case(mode='shadow')
        proposal=audit['rounds'][0]
        votes=audit['votes']
        candidate=proposal['candidate']
        consensus=result['consensus']
        for mutation,reason in (
                (lambda p,v,s,g:v[0].update(counter_evidence_ids=['counter']), 'unanimous_bound_relation_diagnosis_required'),
                (lambda p,v,s,g:v[0]['mapping'].update(relation_id='other'), 'unanimous_bound_relation_diagnosis_required'),
                (lambda p,v,s,g:v.pop(), 'complete_independent_committee_required'),
                (lambda p,v,s,g:s['review_axes']['source'].update(status='unresolved'), 'four_axis_preconditions_not_met'),
                (lambda p,v,s,g:g.update(unreviewed_discovered_evidence=True), 'unresolved_review_obligation'),
                (lambda p,v,s,g:p['constraint_repair_policy'].update(publication='automatic'), 'frozen_policy_mismatch')):
            with self.subTest(reason=reason):
                p,v,s,g=copy.deepcopy((proposal,votes,consensus,{}))
                mutation(p,v,s,g)
                self.assertEqual(plan(owner.ontology_guard,candidate,p,v,s,g)['reason'],reason)

    def test_intersection_constraints_and_missing_definitions_are_not_widened(self):
        _,result,audit,owner=self.run_case(mode='shadow')
        p=audit['rounds'][0]
        guard=owner.ontology_guard
        guard.relations['R_old']['domain_semantics']='all'
        self.assertEqual(plan(guard,p['candidate'],p,audit['votes'],result['consensus'],{})['reason'],
                         'union_constraint_semantics_required')
        guard.relations['R_old'].pop('domain_semantics')
        guard.classes['D']['definition']=''
        self.assertEqual(plan(guard,p['candidate'],p,audit['votes'],result['consensus'],{})['reason'],
                         'defined_existing_endpoint_types_required')

    def test_open_source_issue_and_concurrent_change_cannot_subscribe(self):
        from review_agent.constraint_repair import submit
        from review_agent.repository import ConflictError
        c,result,audit,owner=self.run_case(mode='shadow')
        p=audit['rounds'][0]
        draft=plan(owner.ontology_guard,p['candidate'],p,audit['votes'],result['consensus'],{},
            [{'code':'counterevidence','status':'open'}])
        self.assertEqual(draft['reason'],'unresolved_source_or_candidate_issue')
        draft=plan(owner.ontology_guard,p['candidate'],p,audit['votes'],result['consensus'],{})
        self.assertEqual(draft['status'],'proposed')
        old=self.f.repo.get_candidate(c['candidate_id'])['row_version']
        with self.f.repo.transaction(immediate=True) as conn:
            conn.execute('UPDATE candidates SET row_version=row_version+1 WHERE candidate_id=?',(c['candidate_id'],))
        with self.assertRaises(ConflictError):
            submit(self.f.repo,p['candidate'],p,draft,old)
        self.assertIsNone(self.f.repo.get_candidate(c['candidate_id'])['pending_extension_id'])

    def test_policy_is_frozen_in_proposal_digest(self):
        _,_,audit,_=self.run_case(mode='shadow')
        p=audit['rounds'][0]
        self.assertEqual(p['constraint_repair_policy'],POLICY)
        self.assertEqual(p['constraint_repair_policy_hash'],sha256_json(POLICY))
        changed=copy.deepcopy(p)
        changed['constraint_repair_policy']['admission']='reuse_old_votes'
        self.assertNotEqual(proposal_digest(changed),p['proposal_digest'])

    def test_reviewed_publication_rebinds_and_requires_fresh_votes(self):
        from ontology_review.publisher import OntologyPublisher
        from ontologyBuild.release_service import load_release
        c,result,original,owner=self.run_case()
        f=self.f
        f.extension_id=result['pending_extension_id']
        f.config['mode']='active'
        f.config['ontology_extension']['budget']['per_call_timeout_seconds']=10
        def planner(payload):
            action=f.plan(payload)
            if action['action']=='search_existing_schema':
                action['arguments']['query']='connects'
            if action['action']=='propose_schema_delta':
                action['arguments']['operations']=[{'kind':'revise_constraint','target':'R_old',
                    'changes':{'domain':['C','D']},
                    'evidence_ids':[e['evidence_id'] for e in payload['evidence_catalog']]}]
            return action
        reviewed=f.review(planner)
        self.assertEqual(reviewed['recommendation'],'approve',
            {'critical_issues':f.runtime.state['critical_issues'],'validation':f.runtime.state.get('validation'),
             'checks':f.runtime.state.get('check_records')})
        publisher=OntologyPublisher(f.repo,f.root)
        request=f.publication_request()
        with self.assertRaisesRegex(ValueError,'high-impact'):
            publisher.publish(f.extension_id,request)
        published=publisher.publish(f.extension_id,{**request,'confirm_high_impact':True})
        self.assertFalse(published['old_votes_reused'])
        self.assertEqual(len(published['reaudit_jobs']),1)
        current=f.repo.get_candidate(c['candidate_id'])
        self.assertEqual(current['revision'],2)
        self.assertEqual(current['workflow_state'],'reaudit_required')
        self.assertIsNone(f.repo.latest_decision(c['candidate_id']))
        self.assertNotEqual(current['triple']['relation_semantic_hash'],c['triple']['relation_semantic_hash'])
        release=load_release(current['ontology_release_path'])
        guard=OntologyGuard(load_snapshot(release.ontology))
        self.assertEqual(guard.check(current)['status'],'pass')
        def after_rebind(payload):
            eid=payload['allowed_evidence_ids'][0]
            dims={n:{'status':'pass','evidence_ids':[eid],'note':'MOCK fresh release review',
                     'issue_code':None} for n in CHECK_NAMES}
            dims['triple_support']['status']='supported'
            dims['knowledge_scope']['status']='general'
            dims['mapping'].update(status='matched',relation_id='R_old',competing_relation_ids=[])
            return {'dimensions':dims,'expression_findings':[],
                'evidence_assessments':[{'evidence_id':eid,'role':'support','note':'MOCK source'}],
                'primary_evidence_ids':[eid],'counterevidence_reviewed_ids':[],
                'requested_context':None,'suggested_revision':None}
        voters=[{'id':s,'model_id':s,'model_family':s,
                 'client':MockLLMClient(after_rebind,model_id=s,model_family=s)} for s in 'abc']
        from types import SimpleNamespace
        from confidence.risk_policy import RiskPolicy
        policy=RiskPolicy({'enabled':True,'validated':True,'auto_accept_enabled':True,
            'accept_threshold':.9,'policy_version':'fixture_validated_policy'})
        calibrator=SimpleNamespace(ready=True,predict_if_compatible=lambda *_:SimpleNamespace(
            probability=.99,status='ok',model_version='mock_fixture_calibrator',compatibility=True))
        again=ReviewOrchestrator(f.repo,guard,voters,config={**owner.config,
            'routing':{'auto_accept_enabled':True}},risk_policy=policy,calibrator=calibrator
            ).audit_candidate(c['candidate_id'],2,f.index)
        self.assertEqual(again['review_axes']['mapping']['status'],'valid')
        self.assertEqual(again['admission_consensus']['result'],'accept_consensus')
        self.assertEqual(again['decision'],'auto_accept',again)
        self.assertTrue(f.repo.current_admitted_contributions(c['candidate_id'])['desired'])
        self.assertEqual([len(v['client'].calls) for v in voters],[1,1,1])
        new=f.repo.get_audit(c['candidate_id'],again['audit_id'])
        self.assertTrue(all(v['proposal_digest']!=original['rounds'][0]['proposal_digest'] for v in new['votes']))


if __name__=='__main__':
    unittest.main()
