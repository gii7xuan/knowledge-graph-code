"""Activation regressions: shared budgets, bound ballots and a real planner loop."""
from copy import deepcopy
from unittest.mock import patch
import unittest
from evidence.verification import make_evidence_bundle
from review_agent.orchestrator import Budget,ReviewOrchestrator
from review_agent.ontology_guard import OntologyGuard,load_snapshot
from review_agent.llm_clients import MockLLMClient
from review_agent.input_delivery import LEAN_VERSION,unpack
from review_agent.response_contract_v7 import CHECK_NAMES
from tests import test_lean_review as lean_fixtures


class ActivationTests(unittest.TestCase):
    def owner(self,*,insufficient=False,case_calls=96):
        f,c=lean_fixtures.LeanEvidenceTests.fixture(self)
        def respond(wire):
            p=unpack(wire);eid=p['allowed_evidence_ids'][0]
            dims={n:{'status':'pass','evidence_ids':[eid],'note':'MOCK source checked','issue_code':None} for n in CHECK_NAMES}
            dims['triple_support']['status']='supported';dims['knowledge_scope']['status']='general'
            dims['mapping'].update(status='unassigned',relation_id=None,competing_relation_ids=[])
            if insufficient:dims['evidence_sufficiency']['status']='unknown'
            return {'dimensions':dims,'expression_findings':[],
                'evidence_assessments':[{'evidence_id':e,'role':'support' if e==eid else 'context','note':'MOCK role'} for e in p['allowed_evidence_ids']],
                'primary_evidence_ids':[eid],'counterevidence_reviewed_ids':[],
                'requested_context':None,'suggested_revision':None}
        voters=[{'id':s,'model_id':s,'model_family':s,'client':MockLLMClient(respond,model_id=s,model_family=s)} for s in 'abc']
        config={'mode':'shadow','validator_contract_version':'validator_response_v8',
            'validator_prompt_version':'triple_validator_v8_compact_v7','review_input_delivery':LEAN_VERSION,
            'ontology_context_version':'review_ontology_context_v3','mapping_preflight':{'enabled':True},
            'planner':{'enabled':False},'case_budget':{'llm_calls':case_calls},
            'consensus':{'committee_size':3,'required_votes':3,'minimum_distinct_families':3,'max_rounds':2},
            'budget':{'max_llm_calls_per_candidate':12,'max_retries_per_request':1,'total_timeout_seconds':60}}
        return f,c,ReviewOrchestrator(f.repo,OntologyGuard(load_snapshot(f.release.ontology)),voters,config=config)

    def test_shared_three_calls_fund_the_initial_committee_without_reserving_retries(self):
        f,c,owner=self.owner(case_calls=3)
        result=owner.audit_candidate(c['candidate_id'],1,f.index)
        audit=f.repo.get_audit(c['candidate_id'],result['audit_id'])
        self.assertEqual(len(audit['votes']),3)
        self.assertTrue(all(v['response_status']=='ok' for v in audit['votes']))
        self.assertEqual(result['budget']['llm_calls'],3)
        case=f.repo.ensure_case(c['candidate_id'])
        self.assertEqual(f.repo.case_status(case)['usage']['llm_calls'],3)

    def test_unresolved_focused_result_does_not_invalidate_the_original_ballot(self):
        from review_agent.evidence_selection import initial
        f,c,owner=self.owner(insufficient=True)
        source=initial(c,f.index)
        self.assertGreaterEqual(len(source['items']),2)
        seed=make_evidence_bundle(source['items'][:1],[])
        more=make_evidence_bundle(source['items'][1:2],['same_section'])
        with patch('review_agent.orchestrator.retrieve_initial',return_value=seed), \
             patch('review_agent.orchestrator.retrieve_more',return_value=more), \
             patch('review_agent.failed_check_followup.run',return_value=[{'status':'review_incomplete'}]) as followup:
            result=owner.audit_candidate(c['candidate_id'],1,f.index)
        self.assertEqual(followup.call_count,1)
        audit=f.repo.get_audit(c['candidate_id'],result['audit_id'])
        self.assertEqual(result['selected_proposal_digest'],audit['rounds'][0]['proposal_digest'])
        self.assertEqual(result['selected_evidence_hash'],audit['rounds'][0]['evidence_bundle']['evidence_hash'])
        self.assertEqual(len(audit['votes']),3)
        self.assertNotEqual(result['decision'],'auto_accept')

    def test_explicit_missing_source_referent_can_request_one_bounded_supplement(self):
        from review_agent.evidence_selection import needs_more_source
        self.assertTrue(needs_more_source([],preflight={'blocking_information':[{'fields':['referent_source_context_unavailable']}]}))
        self.assertFalse(needs_more_source([],preflight={'blocking_information':[{'fields':['definition_missing_in_bound_release']}]}))

    def test_field_patch_limit_is_explicitly_frozen_and_legacy_default_is_preserved(self):
        from review_agent.response_corrections import policy_for
        self.assertEqual(policy_for({})['limits']['max_output_tokens'],1536)
        self.assertEqual(policy_for({'response_correction':{'max_output_tokens':3072}})['limits']['max_output_tokens'],3072)
        with self.assertRaises(ValueError):policy_for({'response_correction':{'max_output_tokens':3073}})

    def test_exhausted_historical_case_is_reported_without_resetting_cost_or_calling_models(self):
        from review_agent.agent_state import AgentStopped
        f,c,owner=self.owner()
        case=f.repo.ensure_case(c['candidate_id'])
        with self.assertRaises(AgentStopped):
            f.repo.charge_cases([case],{'tokens':240001},'historical_cost','test','history')
        result=owner.audit_candidate(c['candidate_id'],1,f.index)
        self.assertEqual(result['stop_reason'],'case_token_budget_exhausted')
        self.assertEqual(result['budget']['llm_calls'],0)
        self.assertTrue(all(not v['client'].calls for v in owner.validators))
        self.assertEqual(f.repo.case_status(case)['usage']['tokens'],240001)

    def test_local_planner_contract_failure_refunds_the_unsent_reservation(self):
        from review_agent.runtime import AgentRuntime
        from review_agent.planner import LLMPlanner
        f,c,owner=self.owner()
        runtime=AgentRuntime(owner);runtime.initialize(c['candidate_id'],1,f.index,{})
        client=MockLLMClient({},model_id='planner',model_family='planner')
        planner=LLMPlanner(client,repository=f.repo)
        before=runtime.budget.remaining_calls()
        with patch('review_agent.planner_requests.proposal_for',side_effect=ValueError('local contract failure')):
            with self.assertRaisesRegex(ValueError,'local contract failure'):
                planner.next_action(runtime.state,runtime.budget,runtime.policy.definitions())
        self.assertEqual(runtime.budget.remaining_calls(),before)
        self.assertEqual(runtime.budget.usage['llm_calls'],0)
        self.assertEqual(client.calls,[])

    def test_two_low_weight_receipts_do_not_count_as_completed_tiered_review(self):
        f,c,old=self.owner()
        config=deepcopy(old.config)
        config['consensus'].update(required_votes=2,minimum_distinct_families=2,weighted_quorum_enabled=True)
        config['vote_weighting']={'mode':'static','seat_weights':{'a':.4,'b':.45,'c':.15}}
        config['routing']={'auto_routing_enabled':True}
        config['budget']['max_retries_per_request']=0
        old.validators[1]['client']=MockLLMClient({},model_id='b',model_family='b')
        owner=ReviewOrchestrator(f.repo,old.ontology_guard,old.validators,config=config)
        result=owner.audit_candidate(c['candidate_id'],1,f.index)
        self.assertFalse(result['independent_review_completed'])
        self.assertEqual(result['review_completion_status'],'independent_review_incomplete')
        self.assertIn('INSUFFICIENT_RESPONSE_WEIGHT',result['reason_codes'])
        self.assertEqual(result['decision'],'manual_review')

    def test_agent_dispute_receipts_enable_resolution_without_shadow_revision_permissions(self):
        from review_agent.runtime import AgentRuntime
        f,c,owner=self.owner()
        owner.config['dispute_review']={'enabled':True,'resolution_snapshots':True}
        runtime=AgentRuntime(owner);runtime.initialize(c['candidate_id'],1,f.index,{})
        self.assertTrue(runtime.state.context['resolution_snapshots_enabled'])
        self.assertIn('review_dispute',runtime.policy.allowed)
        self.assertNotIn('shadow_application_available',runtime.state.context)

    def test_compact_planner_handles_initial_tool_names_and_scoped_obligation_records(self):
        from review_agent.runtime import AgentRuntime
        from review_agent.planner_requests import proposal_for
        f,c,owner=self.owner()
        owner.config['planner'].update(delivery_version='planner_choice_v2')
        owner.config['planner']['compact_view']=True
        owner.config['dispute_review']={'enabled':True,'resolution_snapshots':True}
        runtime=AgentRuntime(owner);runtime.initialize(c['candidate_id'],1,f.index,{})
        tools=runtime.policy.definitions()
        payload=runtime.state.planner_input(runtime.budget,tools)
        self.assertIn('inspect_ontology',payload['required_obligations'])
        proposal=proposal_for(runtime.state,payload,tools)
        choices=proposal['payload']['legal_choices']
        self.assertTrue(any(r['tool']=='inspect_ontology' for r in choices))
        self.assertFalse(any(r['tool']=='finish_review' for r in choices))
        self.assertEqual(proposal['payload']['planner_view_version'],'planner_compact_v2')


if __name__=='__main__':unittest.main()
