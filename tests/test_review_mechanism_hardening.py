"""Bounded technical recovery and explicit weighted disagreement policies."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

from review_agent.agent_state import AgentBudget
from review_agent.contracts import sha256_json
from review_agent.dispute_review import review, focused_consensus, SCOPE_VERSION
from review_agent.llm_clients import LLMResponse
from review_agent.scope_policy import DEFAULT_POLICY
from review_agent.vote_weighting import focused_weighting, normalize_policy
from tests import test_claim_disputes as fixtures
from tests import test_review_four_axes as axis_fixtures


class FocusedRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.FocusedReviewTests('runTest')
        self.f.setUp();self.addCleanup(self.f.doCleanups)

    def run_review(self, config=None, bundle=None):
        f=self.f
        budget=AgentBudget({'total_timeout_seconds':30,**(config or {})})
        result=review(f.repo,f.base,f.dispute,bundle or f.bundle,f.voters,f.committee,budget)
        return result,budget

    def test_contract_failure_receives_feedback_and_charges_both_attempts(self):
        f=self.f;client=f.voters[0]['client'];calls=[]
        def respond(p):
            calls.append(deepcopy(p))
            result=f.response(p)
            if len(calls)==1:result['dispute_id']='wrong-dispute'
            return result
        client._callable=respond
        result,budget=self.run_review()
        self.assertEqual(result['status'],'resolved_supports',result)
        self.assertEqual(len(calls),2)
        self.assertIn('dispute ID mismatch',calls[1]['correction_feedback']['error'])
        self.assertEqual(result['model_calls'],len(f.voters)+1)
        self.assertEqual(budget.usage['llm_calls'],result['model_calls'])

    def test_truncation_expands_output_and_records_two_durable_attempts(self):
        f=self.f;client=f.voters[0]['client'];original=client.complete_json;limits=[]
        def complete(p,**kw):
            limits.append(kw['max_tokens'])
            response=original(p,**kw)
            if len(limits)==1:return LLMResponse(response.content,finish_reason='length',input_tokens=7,output_tokens=9)
            return response
        client.complete_json=complete
        result,budget=self.run_review()
        self.assertEqual(result['status'],'resolved_supports',result)
        self.assertEqual(limits,[2048,4096])
        vote=result['votes'][0]
        history=f.repo.request_history(vote['request_key'])
        self.assertEqual([a['metadata']['generation']['max_output_tokens'] for a in history],[2048,4096])
        self.assertEqual(budget.usage['llm_calls'],len(f.voters)+1)

    def test_tight_budget_disables_retry_without_preventing_initial_committee(self):
        f=self.f;f.voters[0]['client']._callable=lambda p:{'bad':'shape'}
        result,budget=self.run_review({'max_llm_calls_per_candidate':len(f.voters)})
        self.assertEqual(result['model_calls'],len(f.voters))
        self.assertEqual(budget.remaining_calls(),0)
        self.assertEqual(len(f.voters[0]['client'].calls),1)

    def test_scope_review_reuses_original_source_under_explicit_frozen_contract(self):
        f=self.f
        f.base['dispute_policy']={'scope_review_contract':SCOPE_VERSION}
        f.base['review_scope_policy']=deepcopy(DEFAULT_POLICY)
        f.dispute.update(check='knowledge_scope')
        for voter in f.voters:
            voter['client']._callable=lambda p:{'dispute_id':p['dispute']['dispute_id'],
                'knowledge_scope':'general','evidence_ids':[p['protected_evidence_ids'][0]],
                'reviewed_evidence_ids':p['protected_evidence_ids'],
                'other_affected_checks':[],'note':'Frozen source supports a reusable definition.'}
        result,_=self.run_review(bundle=f.base['evidence_bundle'])
        self.assertEqual(result['status'],'resolved_scope',result)


class WeightedDisagreementTests(unittest.TestCase):
    def packet(self,check='mapping',margin=True):
        policy={'mode':'equal','thresholds':dict(source=.7,expression=.7,mapping=.65,scope=.65)}
        if margin:policy['disagreement_margin']={'mapping':.45,'scope':.45}
        members=[{'id':str(i),'model_id':str(i),'model_family':str(i)} for i in range(4)]
        return {'committee_members':members,'committee_policy':{'committee_size':4,
            'vote_weighting':normalize_policy(policy,4)},'dispute':{'check':check},'proposal_digest':'frozen'}

    def test_three_to_one_mapping_resolves_only_with_explicit_margin(self):
        votes=[{'voter_id':str(i),'answer':'supports' if i<3 else 'opposes'} for i in range(4)]
        self.assertEqual(focused_weighting(votes,self.packet())['status'],'resolved_supports')
        self.assertEqual(focused_weighting(votes,self.packet(margin=False))['status'],'human_review')

    def test_tie_and_source_opposition_remain_unresolved(self):
        votes=[{'voter_id':str(i),'answer':'supports' if i<2 else 'opposes'} for i in range(4)]
        self.assertEqual(focused_weighting(votes,self.packet())['status'],'human_review')
        votes[2]['answer']='supports'
        self.assertEqual(focused_weighting(votes,self.packet('triple_support'))['status'],'human_review')

    def test_margin_cannot_relax_source_or_expression(self):
        for axis in ('source','expression'):
            with self.assertRaises(ValueError):normalize_policy({'mode':'equal','disagreement_margin':{axis:.45}})

    def test_scope_classification_uses_weighted_quorum_without_changing_original_votes(self):
        from review_agent.dispute_review import binding
        packet=self.packet('knowledge_scope')
        packet.update(version=SCOPE_VERSION,candidate_revision=1,scope_policy=deepcopy(DEFAULT_POLICY),
            protected_evidence_ids=['e'],evidence_bundle={'evidence_hash':'hash','items':[
                {'evidence_id':'e','quote':'A general reusable definition of the relation.', 'anchor_valid':True,'substantive':True}]})
        packet['dispute']['dispute_id']='scope'
        packet['committee_policy'].update(required_votes=3,minimum_distinct_families=3)
        votes=[{**binding(m,packet),'response_status':'ok','dispute_id':'scope',
                'knowledge_scope':'general' if i<3 else 'example','evidence_ids':['e'],
                'reviewed_evidence_ids':['e'],'other_affected_checks':[],'note':'Verified source.'}
               for i,m in enumerate(packet['committee_members'])]
        before=deepcopy(votes)
        result=focused_consensus(votes,packet)
        self.assertEqual(result['status'],'resolved_scope',result)
        self.assertEqual(result['classification']['status'],'include')
        self.assertEqual(votes,before)

    def test_full_report_can_complete_mapping_with_two_votes_and_one_abstention(self):
        f=axis_fixtures.FourAxisIntegrationTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        def abstain(payload,response):
            if payload['fixture_voter_id']=='c':
                response['dimensions']['mapping'].update(status='unassigned',relation_id=None)
            return response
        _,result,_=f.run_case(version='validator_response_v8',model_mapping='matched',assigned_mapping=True,
            dispute_review=True,opinion_override=abstain,weighting={'mode':'equal',
                'thresholds':dict(source=.7,expression=.7,mapping=.65,scope=.65),
                'disagreement_margin':{'mapping':.45,'scope':.45}})
        self.assertEqual(result['weight_snapshot']['axes']['mapping']['status'],'valid')
        self.assertEqual(result['research_operation'],'accept',result['research_operation_basis'])

    def test_frozen_static_majority_closes_mapping_dispute_in_final_resolution(self):
        f=axis_fixtures.FourAxisIntegrationTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        def oppose(payload,response):
            if payload['fixture_voter_id']=='c':
                response['dimensions']['mapping'].update(status='candidate_mapping_error',relation_id=None)
            return response
        weighting={'mode':'static','disagreement_margin':{'mapping':.45},
            'reliability':{'data_version':'development-test','partition':'development','models':{
                seat:{'model_identity':seat,'model_family':seat,'axes':{'mapping':{
                    'correct':1000 if seat!='c' else 0,'evaluated':1000}}} for seat in 'abc'}}}
        _,result,_=f.run_case(version='validator_response_v8',model_mapping='matched',assigned_mapping=True,
            dispute_review=True,opinion_override=oppose,weighting=weighting)
        self.assertEqual(result['weight_snapshot']['axes']['mapping']['status'],'valid')
        self.assertEqual(result['research_operation'],'accept',result['research_operation_basis'])

    def test_scope_majority_survives_final_scope_classification(self):
        f=axis_fixtures.FourAxisIntegrationTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        f.fixture.config['dispute_review']={'enabled':True,'scope_review':True}
        def oppose(payload,response):
            if payload['fixture_voter_id']=='c':response['dimensions']['knowledge_scope']['status']='example'
            return response
        weighting={'mode':'static','disagreement_margin':{'scope':.45},
            'reliability':{'data_version':'development-test','partition':'development','models':{
                seat:{'model_identity':seat,'model_family':seat,'axes':{'scope':{
                    'correct':1000 if seat!='c' else 0,'evaluated':1000}}} for seat in 'abc'}}}
        _,result,_=f.run_case(version='validator_response_v8',model_mapping='matched',assigned_mapping=True,
            opinion_override=oppose,weighting=weighting)
        self.assertEqual(result['weight_snapshot']['axes']['scope']['status'],'include')
        self.assertEqual(result['research_operation'],'accept',result['research_operation_basis'])


class ValidationRecoveryTests(unittest.TestCase):
    def test_expands_only_truncated_seat_and_preserves_client_and_valid_vote(self):
        from review_agent.validation_recovery import recover_validation
        client=object()
        voters=[{'id':'good','client':client},{'id':'short','client':client,'max_output_tokens':8192}]
        validation={'round_id':'r','votes':[{'voter_id':'good','response_status':'ok'},
            {'voter_id':'short','response_status':'output_incomplete'}]}
        state=SimpleNamespace(context={'committee_members':[{'id':'good'},{'id':'short'}]},
            candidate={'candidate_id':'c'},audit_id='audit',current_validation=lambda:validation,validation_key=lambda:'key')
        repo=MagicMock();repo.get_audit.return_value={'rounds':[{'round_id':'r'}]}
        runtime=SimpleNamespace(state=state,repository=repo,budget=AgentBudget({}),
            orchestrator=SimpleNamespace(validators=voters),checkpoint=MagicMock(),tools=MagicMock())
        with patch('review_agent.validation_recovery.judge_independently',return_value=[]) as judge:
            recover_validation(runtime)
        dispatched=judge.call_args.args[0]
        self.assertEqual([v['id'] for v in dispatched],['short'])
        self.assertEqual(dispatched[0]['max_output_tokens'],16384)
        self.assertIs(dispatched[0]['client'],client)
        self.assertEqual(voters[1]['max_output_tokens'],8192)


if __name__=='__main__':unittest.main()
