"""Projection saves wire input while preserving evidence checks and replay fences."""
from copy import deepcopy
from types import SimpleNamespace
import json
import unittest
from unittest.mock import patch,MagicMock
from review_agent.input_delivery import POLICY,VERSION,pack,unpack,project,evidence_view
from review_agent.contracts import sha256_json,proposal_digest
from review_agent.validator_contracts import versions_for,prompt_for
from review_agent.validators import validator_payload,_judge_validator_once
from review_agent.request_identity import semantic_request_key
from review_agent.request_cache import validation_request_key
from review_agent.llm_clients import LLMResponse
from tests import test_compact_review as fixtures

class InputProjectionTests(unittest.TestCase):
    def test_dictionary_roundtrip_and_unknown_semantic_fields(self):
        repeated={'expression':{'head':'甲'*200,'tail':'乙'*200},'rules':['Preserve all conditions.'*30]}
        original={'tasks':[deepcopy(repeated)for _ in range(9)]}
        wire=pack(original)
        self.assertEqual(unpack(wire),original)
        self.assertLess(len(json.dumps(wire)),len(json.dumps(original)))
        item={'evidence_id':'E','quote':'原文不可删','text':'原文不可删','source_span':{'start':0},
              'document_version':'hash','anchor_valid':True,'substantive':True,
              'future_semantic_constraint':{'negated':True},'section_id':'chapter','start':4,'end':10}
        view=evidence_view(item)
        self.assertNotIn('source_span',view);self.assertNotIn('text',view)
        self.assertEqual(view['future_semantic_constraint'],item['future_semantic_constraint'])
        self.assertEqual(view['quote'],item['quote']);self.assertIn('source_span',item)
        self.assertEqual(unpack(project({'evidence':[item]}))['evidence'],[view])

    def test_reference_collisions_and_cycles_fail_closed(self):
        with self.assertRaises(ValueError):pack({'bad':{'$value_ref':'untrusted'}})
        with self.assertRaises(ValueError):unpack({'input_encoding':VERSION,'shared_values':{'a':{'$value_ref':'a'}},'review_request':{'$value_ref':'a'}})

class FrozenProjectionTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.CompactReviewTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.p=deepcopy(self.f.proposal)
        self.p.update(versions_for({'validator_contract_version':'validator_response_v8',
            'validator_prompt_version':'triple_validator_v8_compact_v7','review_input_delivery':VERSION}))
        self.p['proposal_digest']=proposal_digest(self.p)

    def test_new_wire_keeps_local_validation_and_old_semantic_fence(self):
        voter=self.f.voter;before=deepcopy(self.p)
        with patch.object(voter['client'],'complete_json',return_value=LLMResponse(self.f.raw))as call:
            result=_judge_validator_once(voter,self.p)
        self.assertEqual(result['response_status'],'ok',result)
        actual=unpack(call.call_args.args[0]);legacy=validator_payload(self.p,voter)
        self.assertEqual(actual['evidence'],[evidence_view(e)for e in legacy['evidence']])
        for key in set(legacy)-{'evidence'}:self.assertEqual(actual[key],legacy[key])
        self.assertEqual(self.p,before)
        self.assertNotEqual(validation_request_key(voter,self.p),validation_request_key(voter,self.f.proposal))
        self.assertEqual(semantic_request_key('triple_review',voter,self.p),semantic_request_key('triple_review',voter,self.f.proposal))
        bad=deepcopy(self.f.raw);bad['dimensions']['counterevidence']['evidence_ids']=[]
        with patch.object(voter['client'],'complete_json',return_value=LLMResponse(bad)):
            self.assertEqual(_judge_validator_once(voter,self.p)['response_status'],'invalid_contract')

    def test_empty_memory_is_omitted_and_instructions_are_sent_once(self):
        from review_agent.experience import INSTRUCTION
        empty={'positive':[],'negative':[],'annotated_experience':{'cases':[],'instruction':INSTRUCTION}}
        self.p['review_memory']=empty
        payload=validator_payload(self.p,self.f.voter)
        self.assertNotIn('history_examples',payload)
        self.assertNotIn('annotation_learning_instruction',payload)
        memory=deepcopy(empty);memory['annotated_experience']['cases']=[{'case_id':'teacher'}]
        self.p['review_memory']=memory;before=deepcopy(self.p)
        payload=validator_payload(self.p,self.f.voter)
        self.assertEqual(payload['annotation_learning_instruction'],INSTRUCTION)
        self.assertNotIn('instruction',payload['history_examples']['cases']['annotated_experience'])
        self.assertEqual(payload['history_examples']['cases']['annotated_experience']['cases'],[{'case_id':'teacher'}])
        self.assertEqual(self.p,before)
        self.p['review_memory']={**empty,'positive':[{'case_id':'legacy'}]}
        payload=validator_payload(self.p,self.f.voter)
        self.assertEqual(payload['history_examples']['cases'],{'positive':[{'case_id':'legacy'}]})
        self.assertNotIn('annotation_learning_instruction',payload)

    def test_policy_is_frozen_and_old_wire_is_preserved(self):
        old=validator_payload(self.f.proposal,self.f.voter)
        self.assertNotIn('input_encoding',old)
        self.p['review_input_policy']['source_text']='trusted'
        self.p['proposal_digest']=proposal_digest(self.p)
        with self.assertRaises(ValueError):prompt_for(self.p)

    def test_field_repair_sends_failed_check_without_other_dimension_notes(self):
        from review_agent.response_corrections import make_plan,repair_payload
        raw=deepcopy(self.f.raw)
        raw['dimensions']['counterevidence']['note']=False
        plan,errors=make_plan(raw,self.p,self.p['correction_policy'])
        self.assertFalse(errors,errors)
        wire=unpack(repair_payload(raw,plan,self.p))
        self.assertEqual(set(wire['original_response']['dimensions']),{'counterevidence'})
        self.assertIn('triple_support',wire['locked_check_statuses'])
        self.assertEqual(wire['original_response']['evidence_assessments'],raw['evidence_assessments'])
        self.assertEqual(raw['dimensions']['counterevidence']['note'],False)

class FocusedFollowupTests(unittest.TestCase):
    def test_real_focused_contract_resolves_one_failed_check_without_new_ballots(self):
        from tests import test_vote_weighting as weighting
        from review_agent.agent_state import AgentState
        from review_agent.orchestrator import Budget
        from review_agent.case_budget import CaseBudget
        from review_agent.failed_check_followup import run
        fixture=weighting.WeightingIntegrationTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        def uncertain(payload,response):
            if payload['fixture_voter_id']=='c':
                response['dimensions']['relation_semantics']['status']='unknown'
                response['expression_findings']=[{'check':'relation_semantics','kind':'unresolved',
                    'meaning_effect':'unresolved','normalization':None,'rule_id':'MEANING-001',
                    'evidence_ids':response['dimensions']['relation_semantics']['evidence_ids'],
                    'note':'Need direct relation context.','suggested_change':'Review only this relation.'}]
            return response
        candidate,_,owner,base,votes=fixture.run_case(opinion_override=uncertain,dispute_review=True)
        bundle=deepcopy(base['evidence_bundle'])
        bundle['items'].append({'evidence_id':'new-followup','quote':'A regulates B directly.',
                                'anchor_valid':True,'substantive':True})
        bundle['evidence_hash']=sha256_json({k:v for k,v in bundle.items() if k!='evidence_hash'})
        for voter in owner.validators:
            voter['client']._callable=lambda p:{'answer':'supports','definition_ids':[],
                'evidence_reviews':{e['evidence_id']:{'role':'support','note':'Reviewed exact statement.'} for e in p['evidence']},
                'other_affected_checks':[],'note':'Only the frozen relation question.'}
        state=AgentState(candidate,{},base['audit_id']);state.bundle=deepcopy(base['evidence_bundle'])
        case=owner.repository.ensure_case(candidate['candidate_id'])
        limits={'max_llm_calls_per_candidate':12,'total_timeout_seconds':120}
        budget=Budget(limits,CaseBudget(limits,owner.repository,[case],task_type='local_followup_test',task_id='followup-test'))
        before=sha256_json(votes)
        results=run(owner,state,base,votes,bundle,budget,{'max_focused_input_bytes':200000})
        self.assertEqual([r['status'] for r in results],['resolved_supports'])
        self.assertEqual(budget.llm_calls,3)
        self.assertEqual(sha256_json(votes),before)
        self.assertEqual(len(owner.repository.get_audit(candidate['candidate_id'],base['audit_id'])['rounds']),1)

    def test_projected_deterministic_audit_keeps_three_independent_initial_votes(self):
        from tests import test_review_four_axes as integration
        from review_agent.llm_clients import MockLLMClient
        fixture=integration.FourAxisIntegrationTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.fixture.config['review_input_delivery']=VERSION
        original=MockLLMClient.complete_json
        def complete(client,payload,**kwargs):
            return original(client,unpack(payload),**kwargs)
        with patch.object(MockLLMClient,'complete_json',complete):
            candidate,result,owner=fixture.run_case(version='validator_response_v8',model_mapping='matched',assigned_mapping=True)
        self.assertEqual(result['consensus']['result'],'accept_consensus')
        audit=owner.repository.get_audit(candidate['candidate_id'],result['audit_id'])
        self.assertEqual(len(audit['rounds']),1)
        self.assertEqual(len(audit['votes']),3)
        self.assertTrue(audit['context']['resolution_snapshots_enabled'])

    def test_only_open_failed_claims_are_dispatched_and_old_votes_are_immutable(self):
        from review_agent.failed_check_followup import run
        from review_agent.disputes import target_for
        from review_agent.agent_state import AgentState
        candidate={'candidate_id':'c','revision':1,'triple':{'head':'A','surface_relation':'regulates','tail':'B'}}
        proposal={'candidate':candidate,'evidence_bundle':{'items':[{'evidence_id':'old'}]}}
        state=AgentState(candidate,{},'audit');votes=[{'voter_id':'a','response_status':'ok'}];before=deepcopy(votes)
        owner=SimpleNamespace(repository=MagicMock(),validators=[{'id':'a'}],committee=MagicMock())
        budget=SimpleNamespace(shared=SimpleNamespace(deadline_epoch=10**12,case_ids=[],remaining_calls=lambda:10,remaining_seconds=lambda:60),max_llm_calls=12,llm_calls=0)
        report={'disputes':[{'check':'qualifiers','status':'open'},{'check':'knowledge_scope','status':'policy_equivalent'}]}
        with patch('review_agent.disputes.build_report',return_value=report),patch('review_agent.dispute_review.review',return_value={'status':'human_review'})as review,patch('review_agent.resolution_state.resolve_review_state',return_value={}),patch('review_agent.resolution_state.update_issue_ledger'):
            results=run(owner,state,proposal,votes,{'items':[{'evidence_id':'old'},{'evidence_id':'new'}]},budget,{})
        self.assertEqual(len(results),1);self.assertEqual(review.call_count,1)
        self.assertEqual(review.call_args.args[2]['check'],'qualifiers')
        self.assertEqual(votes,before)
        self.assertFalse(state.context['failed_check_followup']['whole_candidate_ballots_repeated'])

if __name__=='__main__':unittest.main()
