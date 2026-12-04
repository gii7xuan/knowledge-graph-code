"""Deterministic feedback scoring, model separation, and frozen batch policies."""
from copy import deepcopy
import shutil
from pathlib import Path
from types import SimpleNamespace
import unittest
from uuid import uuid4

from review_agent.repository import ReviewRepository
from review_agent.scope_policy import DEFAULT_POLICY
from review_agent.reliability_store import (record_reliability_from_feedback,build_reliability_snapshot,
    derive_human_axis_truth,freeze_batch_reliability,score_pair)
from review_agent.vote_weighting import normalize_policy,effective_factor,DYNAMIC_VERSION


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.folder=Path(__file__).resolve().parents[1]/'outputs'/('reliability-test-'+uuid4().hex)
        self.folder.mkdir(parents=True);self.addCleanup(shutil.rmtree,self.folder)
        db=ReviewRepository(self.folder/'review.sqlite3');db.initialize()
        self.candidate={'candidate_id':'c','revision':1,'triple':{'head':'A','tail':'B'}}
        self.members=[{'id':v,'model_identity':v,'model_id':v,'model_family':v} for v in 'abc']
        self.proposal={'candidate':self.candidate,'round_id':1,'proposal_digest':'packet',
            'committee_members':self.members,'review_scope_policy':DEFAULT_POLICY}
        self.audit={'audit_id':'audit','rounds':[self.proposal],'context':{},'votes':[
            {'voter_id':v,'model_identity':v,'model_id':v,'model_family':v,'round_id':1,
             'proposal_digest':'packet','response_status':'ok','source_support':'supported',
             'expression_status':'faithful','mapping':{'status':'matched'},'knowledge_scope':'general'} for v in 'abc']}
        self.repository=SimpleNamespace(transaction=db.transaction,connect=db.connect,
            get_revision=lambda *args:deepcopy(self.candidate),get_audit=lambda *args,**kwargs:deepcopy(self.audit))
        self.event={'event_id':'teacher','candidate_id':'c','revision':1,'audit_id':'audit',
            'label_source':'human_confirmed','labels':{'source_support':'contradicted',
                'expression_status':'needs_revision','mapping_status':'incorrect','knowledge_scope':'example'}}

    def record(self,event=None):
        return record_reliability_from_feedback(self.repository,event or self.event,sample_source='structured_annotation')

    def snapshot(self,**kwargs):return build_reliability_snapshot(self.repository,self.members,**kwargs)

    def test_asymmetric_scoring_and_idempotency(self):
        self.assertEqual(self.record()['inserted'],12)
        first=self.snapshot();self.assertEqual(self.record()['inserted'],0)
        self.assertEqual(first,self.snapshot())
        axes=first['models']['a']['axes']
        self.assertEqual(axes['source'],{'correct':0,'evaluated':3})
        for axis in ('expression','mapping','scope'):self.assertEqual(axes[axis],{'correct':0,'evaluated':2})
        normalize_policy({'mode':'dynamic','reliability':first})

    def test_actions_and_guard_cannot_invent_truth_but_defer_can_label_one_axis(self):
        for action in ('accept','accept_corrected','modify','reject','defer'):
            self.assertEqual(derive_human_axis_truth({'action':action,'reason_code':'FACT_INCORRECT'},guard_passed=True),{})
        truth=derive_human_axis_truth({'action':'defer','labels':{'source_support':'supported'}})
        self.assertEqual(truth,{'source':'supported'})
        self.assertEqual(derive_human_axis_truth({'labels':{'adjudication_status':'pending','source_support':'supported'}}),{})
        self.assertEqual(derive_human_axis_truth({'labels':{'triple_correct':True,'relation_mapping_correct':False}}),{})

    def test_unknown_failed_foreign_and_changed_packet_votes_are_excluded(self):
        self.audit['votes'][0]['source_support']='insufficient'
        self.audit['votes'][1]['response_status']='timeout'
        self.audit['votes'][2]['model_identity']='replacement'
        event={**self.event,'labels':{'source_support':'supported'}}
        self.assertEqual(self.record(event)['inserted'],0)
        self.assertEqual(self.snapshot()['models'],{})
        self.audit['rounds'][0]['candidate']={'candidate_id':'c','revision':2}
        self.assertEqual(self.record()['reason'],'matching_round_not_found')

    def test_latest_human_packet_replaces_counts_and_unknown_retracts_them(self):
        self.record();before=self.snapshot()
        changed={**self.event,'event_id':'correction','labels':{'source_support':'supported'}}
        self.record(changed);after=self.snapshot()
        self.assertNotEqual(after['data_version'],before['data_version'])
        self.assertEqual(after['models']['a']['axes'],{'source':{'correct':1,'evaluated':1}})
        with self.assertRaisesRegex(ValueError,'content changed'):self.record({**changed,'labels':{}})
        self.record({**changed,'event_id':'uncertain','labels':{}})
        self.assertEqual(self.snapshot()['models'],{})

    def test_window_is_per_identity_and_axis_and_snapshot_is_frozen(self):
        for i in range(12):
            self.candidate['candidate_id']='c'+str(i)
            self.record({**self.event,'event_id':'e'+str(i),'candidate_id':self.candidate['candidate_id'],
                         'labels':{'source_support':'supported' if i>=2 else 'contradicted'}})
        snapshot=self.snapshot(window_size=10)
        self.assertEqual(snapshot['models']['a']['axes']['source'],{'correct':10,'evaluated':10})
        config={'vote_weighting':{'mode':'dynamic','version':DYNAMIC_VERSION,'auto_load_reliability':True,
            'reliability_window_size':10}}
        frozen=freeze_batch_reliability(self.repository,config,self.members)
        self.assertEqual(frozen['vote_weighting']['reliability'],snapshot)
        self.assertNotIn('reliability',config['vote_weighting'])
        self.record({**self.event,'event_id':'later','candidate_id':self.candidate['candidate_id']})
        self.assertEqual(frozen['vote_weighting']['reliability'],snapshot)
        members=deepcopy(self.members);members[0]['model_identity']='new-model'
        self.assertNotIn('a',build_reliability_snapshot(self.repository,members)['models'])

    def test_test_partition_and_ai_labels_cannot_teach(self):
        self.assertEqual(record_reliability_from_feedback(self.repository,self.event,partition='test')['status'],'skipped')
        self.assertEqual(self.record({**self.event,'label_source':'gpt_preannotation'})['status'],'skipped')
        self.audit['context']['dataset_split']='test'
        self.assertEqual(self.record()['status'],'skipped')

    def test_scoring_is_asymmetric_and_integer(self):
        self.assertEqual(score_pair('source','contradicted','supported'),('false_negative',0,1))
        self.assertEqual(score_pair('source','supported','contradicted'),('false_positive',0,3))
        self.assertEqual(score_pair('mapping','correct','correct'),('match',1,1))


class DynamicPriorTests(unittest.TestCase):
    def test_focused_review_uses_the_same_mature_factors_and_caps(self):
        from review_agent.vote_weighting import focused_weighting
        p=normalize_policy({'mode':'dynamic','version':DYNAMIC_VERSION,
            'seat_weights':{'a':.36,'b':.36,'c':.28},'reliability':{
                'data_version':'test-train','partition':'train','models':{
                    'a':{'model_identity':'a','model_family':'a','axes':{'mapping':{'correct':100,'evaluated':100}}}}}})
        proposal={'committee_policy':{'committee_size':3,'vote_weighting':p},'committee_members':[
            {'id':v,'model_identity':v,'model_family':v} for v in 'abc'],
            'dispute':{'check':'mapping'},'proposal_digest':'focused'}
        snapshot=focused_weighting([{'voter_id':v,'answer':'supports'} for v in 'abc'],proposal)['weight_snapshot']
        seats=snapshot['axes']['mapping']['seats']
        self.assertAlmostEqual(sum(s['weight'] for s in seats.values()),1)
        self.assertAlmostEqual(seats['a']['weight'],.49)
        self.assertEqual(snapshot['version'],DYNAMIC_VERSION)

    def test_new_version_uses_seat_prior_only_until_history_is_ready(self):
        p=normalize_policy({'mode':'dynamic','version':DYNAMIC_VERSION,'seat_weights':{'a':.36,'b':.36,'c':.28}})
        member={'model_identity':'a','model_family':'a'}
        self.assertAlmostEqual(effective_factor(p,'a','source',member,.5)[0],.18)
        p['reliability']['models']['a']={'model_identity':'a','model_family':'a',
            'axes':{'source':{'correct':9,'evaluated':10}}}
        factor,r,history=effective_factor(p,'a','source',member,1)
        self.assertEqual(factor,r);self.assertEqual(history['reason'],'smoothed_development_accuracy')
        legacy=deepcopy(p);legacy['version']='axis_weighting_v1'
        self.assertAlmostEqual(effective_factor(legacy,'a','source',member,1)[0],.36*r)
        self.assertEqual(effective_factor(p,'a','expression',member,1)[0],.36)
        for bad in ({'auto_load_reliability':1},{'reliability_window_size':True},{'reliability_window_size':0}):
            with self.assertRaises(ValueError):normalize_policy({'mode':'dynamic',**bad})


if __name__=='__main__':unittest.main()
