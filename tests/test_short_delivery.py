from copy import deepcopy
import unittest

from review_agent import focused_delivery as delivery
from review_agent.dispute_review import response_errors


class EvidenceRowsTests(unittest.TestCase):
    def setUp(self):
        self.proposal={'version':'candidate_dispute_review_v1','delivery_version':delivery.VERSION,
            'dispute':{'dispute_id':'d','check':'triple_support','question':'Does A cause B?','claim':{}},
            'evidence_bundle':{'items':[{'evidence_id':x,'quote':'A causes B.','anchor_valid':True} for x in ['a','b']]},
            'protected_evidence_ids':['a'],'ontology_context':None,'resolution_policy':'review_resolution_snapshot_v1'}
        self.raw={'answer':'supports','definition_ids':[],'evidence_reviews':{
            'a':{'role':'support','note':'Explicit statement.'},'b':{'role':'context','note':'Checked.'}},
            'other_affected_checks':[],'note':'The complete claim is stated.'}

    def test_derived_lists_follow_actual_records(self):
        value,proof=delivery.project(self.raw,self.proposal)
        self.assertEqual(value['reviewed_evidence_ids'],['a','b'])
        self.assertEqual(value['positive_support']['evidence_ids'],['a'])
        self.assertEqual(value['counterevidence_search']['evidence_ids'],[])
        self.assertEqual(response_errors(value,self.proposal),[])
        self.assertEqual(proof['operation'],'derive_lists_from_returned_evidence_roles')

    def test_unreviewed_and_missing_records_never_become_completed_counter_search(self):
        self.raw['evidence_reviews']['a']['role']='unreviewed'
        value,proof=delivery.project(self.raw,self.proposal)
        self.assertNotIn('a',value['reviewed_evidence_ids'])
        self.assertEqual(value['counterevidence_search']['status'],'incomplete')
        self.assertTrue(response_errors(value,self.proposal))
        del self.raw['evidence_reviews']['a']
        with self.assertRaises(ValueError):delivery.project(self.raw,self.proposal)

    def test_real_counterevidence_cannot_be_silently_removed(self):
        self.raw['evidence_reviews']['b']['role']='counter'
        value,_=delivery.project(self.raw,self.proposal)
        self.assertTrue(response_errors(value,self.proposal))
        self.raw['answer']='unresolved'
        value,_=delivery.project(self.raw,self.proposal)
        self.assertEqual(response_errors(value,self.proposal),[])

    def test_template_placeholder_is_not_an_evidence_observation(self):
        self.raw['evidence_reviews']['a']['note']='__FILL_FROM_REVIEW__'
        with self.assertRaisesRegex(ValueError,'unfilled template'):delivery.project(self.raw,self.proposal)

    def test_repair_preserves_valid_observations_and_cannot_resend_unknown(self):
        receipt={'response_status':'invalid_contract','attempt_id':'attempt','raw_response':deepcopy(self.raw)}
        repair=delivery.repair_proposal(self.proposal,receipt)
        changed=deepcopy(self.raw);changed['evidence_reviews']['a']['role']='irrelevant'
        with self.assertRaisesRegex(ValueError,'valid evidence observation'):delivery.project(changed,repair)
        receipt['outcome_unknown']=True
        self.assertIsNone(delivery.repair_proposal(self.proposal,receipt))
        receipt={'response_status':'ok','raw_response':self.raw}
        self.assertIsNone(delivery.repair_proposal(self.proposal,receipt))


class FocusedTransportTests(unittest.TestCase):
    def setUp(self):
        from tests.test_claim_disputes import FocusedReviewTests
        self.f=FocusedReviewTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)

    def test_one_truncated_seat_gets_one_bound_short_repair_with_real_accounting(self):
        from review_agent.llm_clients import LLMResponse
        from review_agent.agent_state import AgentBudget
        from review_agent.dispute_review import review,focused_consensus
        from review_agent.contracts import sha256_json
        f=self.f;counts={v['id']:0 for v in f.voters};limits=[]
        before=deepcopy(f.repo.get_audit(f.base['candidate']['candidate_id'],f.base['audit_id'])['votes'])
        for voter in f.voters:
            identity=voter['id'];original=voter['client'].complete_json
            def call(payload,identity=identity,original=original,**kwargs):
                limits.append(kwargs['max_tokens']);return original(payload,**kwargs)
            voter['client'].complete_json=call
            def respond(payload,identity=identity):
                counts[identity]+=1
                if identity==f.voters[0]['id'] and counts[identity]==1:
                    return LLMResponse('{"answer":',input_tokens=10,output_tokens=5,
                        returned_model_id='fixture_'+identity,finish_reason='length')
                raw={'answer':'supports','definition_ids':[],
                    'evidence_reviews':{e['evidence_id']:{'role':'support' if e['evidence_id']=='added-context' else 'context',
                        'note':'MOCK exact evidence assessment.'} for e in payload['evidence']},
                    'other_affected_checks':[],'note':'MOCK exact question supported.'}
                return LLMResponse(raw,input_tokens=10,output_tokens=5,returned_model_id='fixture_'+identity)
            voter['client']._callable=respond
        budget=AgentBudget({'max_llm_calls_per_candidate':8,'total_timeout_seconds':60,
            'focused_delivery_version':delivery.VERSION,'max_focused_repairs_per_seat':1,
            'focused_review_max_output_tokens':4096,'max_focused_input_bytes':262144})
        result=review(f.repo,f.base,f.dispute,f.bundle,f.voters,f.committee,budget,resolution_policy='review_resolution_snapshot_v1')
        self.assertEqual(result['status'],'resolved_supports',result)
        self.assertEqual(result['model_calls'],4);self.assertEqual(budget.usage['llm_calls'],4)
        self.assertTrue(all(x==4096 for x in limits));self.assertEqual(max(counts.values()),2)
        self.assertIn('repair_receipt',result['votes'][0])
        self.assertEqual(before,f.repo.get_audit(f.base['candidate']['candidate_id'],f.base['audit_id'])['votes'])
        with f.repo.connect() as c:
            kinds=[r[0] for r in c.execute("SELECT json_extract(metadata_json,'$.task_type') FROM request_attempts")]
        self.assertEqual(kinds.count('candidate_dispute_repair'),1)
        changed=deepcopy(result['votes']);changed[0]['positive_support']['evidence_ids']=[]
        verdict=focused_consensus(changed,result['review_proposal'])
        self.assertNotEqual(verdict['status'],'resolved_supports')


if __name__=='__main__':unittest.main()
