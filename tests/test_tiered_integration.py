import unittest
import copy
from tests import test_review_four_axes
from review_agent.revision_service import RevisionService


class TieredIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture=test_review_four_axes.FourAxisIntegrationTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def review(self, scope='general', mode='active'):
        c,_,orchestrator=self.fixture.run_case(assigned_mapping=True,model_mapping='matched',scope=scope,
                                              version='validator_response_v8')
        orchestrator.config['mode']=mode
        orchestrator.config['routing']={'auto_routing_enabled':True,'auto_accept_enabled':True,
            'auto_revise_enabled':True,'semantic_auto_reject_enabled':True,'cold_start_fallback_enabled':True,
            'allow_contradicted_reject_without_threshold':True,'max_auto_revisions':1,
            'targeted_revision_before_scope_resolution':True}
        result=orchestrator.audit_candidate(c['candidate_id'],1,self.fixture.fixture.index)
        return c,result,orchestrator

    def test_real_source_and_ontology_rule_fallback_admission(self):
        c,result,orchestrator=self.review()
        self.assertEqual(result['decision'],'auto_accept',result)
        self.assertTrue(result['committed'],result)
        self.assertTrue(result['admission']['allowed'])
        self.assertEqual(result['admission_basis'],'rule_fallback')
        self.assertIsNone(result['calibrated_probability'])

    def test_scope_reject_is_not_overwritten_by_admission_axes(self):
        _,result,_=self.review(scope='local_definition')
        self.assertEqual(result['decision'],'auto_reject',result)
        self.assertIn('EXCLUDED_KNOWLEDGE_SCOPE',result['reason_codes'])

    def test_tiered_planner_cannot_bypass_post_commit_revision_handoff(self):
        from review_agent.runtime import AgentRuntime
        _,_,orchestrator=self.review()
        runtime=AgentRuntime(orchestrator)
        self.assertIn('run_validation',runtime.policy.allowed)
        for name in ('propose_revision','apply_reviewed_revision','request_ontology_extension'):
            self.assertNotIn(name,runtime.policy.allowed)

    def test_feedback_export_preserves_frozen_routing_and_sampling_probability(self):
        from review_agent.feedback import FeedbackService
        c,result,orchestrator=self.review()
        repository=orchestrator.repository
        current=repository.get_candidate(c['candidate_id'])
        FeedbackService(repository).submit({'candidate_id':c['candidate_id'],'revision':1,
            'expected_row_version':current['row_version'],'idempotency_key':'audit-sample',
            'action':'reject','reason_code':'FACT_INCORRECT','labels':{'valid_for_kg':0},
            'audit_id':result['audit_id'],'sampling_probability':.2})
        rows=repository.feedback_rows()
        self.assertEqual(len(rows),1)
        row=rows[0]
        self.assertEqual(row['sampling_probability'],.2)
        self.assertEqual(row['axes_signal'],result['axes_signal'])
        self.assertEqual(row['guard'],result['guard'])
        self.assertEqual(row['consensus'],result['consensus'])
        from review_agent.tiered_routing import VERSION
        self.assertEqual(row['review_versions']['routing_version'], VERSION)
        self.assertEqual(row['audit_snapshot_status'],'bound')

    def test_shadow_on_admitted_candidate_does_not_retract(self):
        c,result,orchestrator=self.review()
        repository=orchestrator.repository
        before=repository.get_candidate(c['candidate_id'])
        with repository.connect() as connection:
            outbox_count=connection.execute('SELECT COUNT(*) FROM import_outbox').fetchone()[0]
        orchestrator.config['mode']='shadow'
        shadow=orchestrator.audit_candidate(c['candidate_id'],1,self.fixture.fixture.index)
        self.assertEqual(shadow['shadow_decision'],'auto_accept',shadow)
        after=repository.get_candidate(c['candidate_id'])
        self.assertEqual(before['row_version'],after['row_version'])
        self.assertEqual(before['latest_decision_id'],after['latest_decision_id'])
        with repository.connect() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM import_outbox').fetchone()[0],outbox_count)

    def test_automatic_draft_approval_apply_and_fresh_admission(self):
        from review_agent.llm_clients import MockLLMClient
        from review_agent.contracts import fact_key_for
        from review_agent.service import ReviewService
        from review_agent.auto_revision import execute_auto_revision
        c,_,orchestrator=self.review()
        repository=orchestrator.repository
        c=copy.deepcopy(c);c['candidate_id']+='_repair'
        c['triple']['qualifiers']['condition']=None
        c['triple']['qualifier_status']['condition']='unknown'
        c['fact_key_state']='provisional';c['fact_key']=fact_key_for(c)
        repository.add_candidate(c)
        def plan(payload):
            if 'output_schema' not in payload:
                return {'score':.9,'raw_label':'high','rationale':'MOCK reusable domain fact'}
            eid=payload['evidence_bundle']['items'][0]['evidence_id']
            return {'action':'propose_revision','target_issue':'QUALIFIER_INCOMPLETE','rationale_summary':'MOCK bounded absence check',
                'arguments':{'changes':{'qualifiers':{'condition':None},'qualifier_status':{'condition':'not_stated'}},
                    'evidence_ids':[eid],'reason':'MOCK no condition stated within the inspected source scope',
                    'field_evidence':{'qualifier_status.condition':[eid]},
                    'field_notes':{'qualifier_status.condition':'MOCK inspect full frozen source scope'},
                    'reviewed_scopes':{'condition':{'scope':'current_chunk','evidence_ids':[eid]}}}}
        orchestrator.planner_client=MockLLMClient(plan,model_id='draft',model_family='draft')
        for voter in orchestrator.validators:
            normal=voter['client']._callable
            def judge(payload, normal=normal):
                if payload.get('task_type')=='candidate_revision_review':
                    eid=payload['evidence_ids'][0]
                    return {'decision':'approve','field_reviews':[{'field':field,'status':'not_stated_in_scope',
                        'evidence_ids':[eid],'note':'MOCK independently checked the exact frozen source scope'} for field in payload['changed_fields']],
                        'supporting_evidence_ids':[eid],'counter_evidence_ids':[],
                        'counterevidence_reviewed_ids':payload['protected_evidence_ids'],'rationale_summary':'MOCK independent approval'}
                answer=normal(payload)
                if payload['candidate']['triple']['qualifier_status']['condition']=='unknown':
                    eid=answer['evidence_assessments'][0]['evidence_id']
                    answer['dimensions']['qualifiers'].update(status='unknown',issue_code='QUALIFIER_INCOMPLETE')
                    answer['primary_evidence_ids']=[]
                    answer['expression_findings']=[{'check':'qualifiers','kind':'unresolved','note':'MOCK qualifier status needs source check',
                        'evidence_ids':[eid],'normalization':None,'rule_id':'MEANING-001','meaning_effect':'unresolved',
                        'suggested_change':'Verify condition within the frozen source scope'}]
                return answer
            voter['client']=MockLLMClient(judge,model_id=voter['model_id'],model_family=voter['model_family'])
        initial=orchestrator.audit_candidate(c['candidate_id'],1,self.fixture.fixture.index)
        self.assertEqual(initial['decision'],'auto_revise',initial)
        with repository.connect() as connection:
            task_id=connection.execute('SELECT task_id FROM auto_revision_tasks WHERE candidate_id=?',(c['candidate_id'],)).fetchone()[0]
        service=ReviewService(repository,config=orchestrator.config,orchestrator=orchestrator)
        applied=execute_auto_revision(service,{'task_id':task_id})
        self.assertEqual(applied['status'],'revision_applied',applied)
        task=repository.auto_revision_task(task_id)
        self.assertEqual(task['applied_revision'],2)
        again=RevisionService(repository).apply(task['draft_id'],task['draft_hash'],parent_task_id=task_id)
        self.assertTrue(again['idempotent'])
        # Simulate an old/incomplete handoff marker after application: the
        # immutable receipt takes precedence over the now-advanced candidate.
        with repository.transaction(immediate=True) as connection:
            connection.execute("UPDATE auto_revision_tasks SET status='auto_revision_ready_to_apply',applied_revision=NULL,recheck_task_id=NULL WHERE task_id=?",(task_id,))
        recovered=execute_auto_revision(service,{'task_id':task_id})
        self.assertTrue(recovered['idempotent'])
        self.assertEqual(repository.auto_revision_task(task_id)['status'],'applied')
        rechecked=orchestrator.audit_candidate(c['candidate_id'],2,self.fixture.fixture.index)
        self.assertEqual(rechecked['decision'],'auto_accept',rechecked)
        self.assertTrue(rechecked['auto_revised'])
        self.assertNotEqual(initial['audit_id'],rechecked['audit_id'])
        self.assertNotEqual(initial['selected_proposal_digest'],rechecked['selected_proposal_digest'])


if __name__=='__main__':unittest.main()
