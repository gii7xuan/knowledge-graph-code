import unittest
from types import SimpleNamespace

from confidence.risk_policy import RiskPolicy, find_reject_threshold
from review_agent.tiered_routing import (completion_signals, classify_axes, compute_proposed_route,
                                        merge_admission_policy, knowledge_value_signal)
from review_agent.review_axes import aggregate_axes


class TieredRoutingTests(unittest.TestCase):
    def counts(self, valid=3, invalid=0, uncertain=0, missing=0, repairs=()):
        c = dict(committee_size=3, required_votes=3, minimum_distinct_families=3,
                 valid_votes=valid, invalid_votes=invalid, uncertain_votes=uncertain,
                 missing_votes=missing, error_votes=0, valid_distinct_family_count=valid,
                 invalid_distinct_family_count=invalid, repairable_reason_codes=list(repairs),
                 source_support_consensus={'result':'supported'})
        c.update(completion_signals(c))
        return c

    def axes(self, source='supported', expression='standard', scope='include'):
        return {k:{'status':v} for k,v in zip(('source','expression','mapping','scope'),
                                           (source,expression,'valid',scope))}

    def policy(self, **changes):
        value = dict(auto_routing_enabled=True,auto_accept_enabled=True,auto_revise_enabled=True,
                    semantic_auto_reject_enabled=True,cold_start_fallback_enabled=True,
                    allow_contradicted_reject_without_threshold=True,max_auto_revisions=1,
                    policy_origin='missing_or_default',accept_validated=False,reject_validated=False,
                    high_threshold=None,low_threshold=None)
        value.update(changes)
        return value

    def route(self, c=None, axes=None, policy=None, p=None, **changes):
        guard={'status':'pass','relation_known':True}
        c=c or self.counts()
        signals=classify_axes(axes or self.axes(),complete=c['independent_review_completed'],guard=guard)
        return compute_proposed_route(guard=guard,evidence={'items':[{'anchor_valid':True}],
            'anchor_validation_complete':True},consensus=c,probability=p,gaps={},
            admission_policy=policy or self.policy(),axes_signal=signals,**changes)

    def test_rule_accept_and_no_fabricated_probability(self):
        result=self.route()
        self.assertEqual(result['decision'],'auto_accept')
        self.assertEqual(result['admission_basis'],'rule_fallback')

    def test_recheck_soft_abstention_requires_full_axis_quorum_and_no_opposition(self):
        c=self.counts(2,0,1);c.update(required_votes=2,minimum_distinct_families=2)
        c.update(completion_signals(c))
        policy=self.policy(recheck_soft_abstention_enabled=True)
        self.assertEqual(self.route(c,policy=policy,auto_revision_count=1)['decision'],'auto_accept')
        self.assertNotEqual(self.route(c,policy=policy)['decision'],'auto_accept')
        self.assertNotEqual(self.route(c,self.axes(source='unresolved'),policy,auto_revision_count=1)['decision'],'auto_accept')
        c['invalid_votes']=1
        self.assertNotEqual(self.route(c,policy=policy,auto_revision_count=1)['decision'],'auto_accept')

    def test_weak_support_with_explicit_target_can_revise(self):
        c=self.counts(1,0,2,repairs=['CONDITION_MISSING'])
        self.assertEqual(self.route(c,self.axes(source='unresolved'),p=.2)['decision'],'auto_revise')

    def test_supported_unmapped_fact_defers_mapping_only_repair(self):
        guard = {'status': 'unmapped', 'hard_failure': False}
        axes = self.axes()
        axes['mapping']['status'] = 'unmapped'
        signals = classify_axes(axes, guard=guard)
        for repairs, expected in (
            (['ONTOLOGY_MAPPING_REPAIRABLE'], 'pending_ontology_alignment'),
            (['ONTOLOGY_MAPPING_REPAIRABLE', 'QUALIFIER_INCOMPLETE'], 'auto_revise'),
        ):
            route = compute_proposed_route(guard=guard,
                evidence={'items': [{'anchor_valid': True}], 'anchor_validation_complete': True},
                consensus=self.counts(repairs=repairs), probability=None, admission_policy=self.policy(),
                axes_signal=signals)
            self.assertEqual(route['decision'], expected)

    def test_unresolved_source_without_target_cannot_reject_or_revise_on_soft_conflict(self):
        c=self.counts(2,0,1)
        policy=self.policy(accept_validated=True,reject_validated=True,high_threshold=.85,low_threshold=.35)
        for p in (.2,.5):
            self.assertEqual(self.route(c,self.axes(source='unresolved'),policy,p)['decision'],'manual_review')
            self.assertEqual(self.route(c,self.axes(source='unresolved',expression='unresolved'),policy,p)['decision'],'manual_review')

    def test_raw_votes_through_axes_preserve_unresolved_source_guard(self):
        proposal={'admission_policy':{'tiered_routing':True},'committee_policy':{
            'required_votes':3,'minimum_distinct_families':3},'ontology_check':{'status':'pass','relation_known':True}}
        votes=[{'voter_id':n,'model_family':n,'review_axes':self.axes(source='supported' if i<2 else 'unresolved'),
                'knowledge_scope':'general'} for i,n in enumerate('abc')]
        c=self.counts(2,0,1)
        axes=aggregate_axes(votes,proposal,c)
        self.assertEqual(axes['source']['status'],'unresolved')
        policy=self.policy(accept_validated=True,reject_validated=True,high_threshold=.85,low_threshold=.35)
        self.assertEqual(self.route(c,axes,policy,.2)['decision'],'manual_review')
        c=self.counts(1,0,2,repairs=['CONDITION_MISSING'])
        votes[1]['review_axes']['source']['status']='unresolved'
        axes=aggregate_axes(votes,proposal,c)
        self.assertEqual(self.route(c,axes,policy,.2)['decision'],'auto_revise')

    def test_hard_conflict_overrides_scope_rejection(self):
        c=self.counts(2,2)
        self.assertEqual(self.route(c,self.axes(scope='exclude'))['decision'],'manual_review')

    def test_single_validated_side_is_not_overridden_by_fallback(self):
        policy=self.policy(reject_validated=True,low_threshold=.35)
        self.assertEqual(self.route(policy=policy,p=.2)['decision'],'auto_reject')

    def test_revision_limit_and_disabled_branch(self):
        c=self.counts(1,0,2,repairs=['DIRECTION_MISMATCH'])
        self.assertEqual(self.route(c,self.axes(source='unresolved'),auto_revision_count=1)['decision'],'manual_review')
        policy=self.policy();policy['auto_accept_enabled']=False
        self.assertEqual(self.route(policy=policy)['reason_codes'],['AUTOMATIC_ROUTE_DISABLED'])

    def test_value_failure_or_inconsistency_is_unknown(self):
        self.assertEqual(knowledge_value_signal({'score':.9,'raw_label':'low'})['status'],'unknown')
        self.assertEqual(knowledge_value_signal({'score':float('nan')})['status'],'unknown')
        self.assertEqual(knowledge_value_signal({'score':.1})['status'],'low')
        signal=knowledge_value_signal({'score':.1,'raw_label':'high'})
        self.assertEqual(knowledge_value_signal(signal)['status'],'unknown')
        self.assertNotEqual(self.route(knowledge_value=signal)['decision'],'auto_reject')

    def test_model_policy_hash_mismatch_cannot_fallback(self):
        policy=self.policy(policy_origin='calibrated',calibrator_ready=True,
            calibrator_artifact_sha256='new',policy_calibrator_artifact_sha256='old')
        self.assertIn('CALIBRATOR_POLICY_MISMATCH',self.route(policy=policy,p=.99)['reason_codes'])

    def test_default_false_flags_do_not_disable_authorized_fallback(self):
        snapshot=merge_admission_policy(RiskPolicy().policy,{'auto_routing_enabled':True,
            'auto_accept_enabled':True,'cold_start_fallback_enabled':True})
        self.assertTrue(snapshot['auto_accept_enabled'])

    def test_parameterized_axes_allow_one_missing_seat(self):
        c=self.counts();c.update(committee_size=4,required_votes=3,minimum_distinct_families=2,missing_votes=1)
        c.update(completion_signals(c))
        proposal={'admission_policy':{'tiered_routing':True},'committee_policy':{
            'required_votes':3,'minimum_distinct_families':2},'ontology_check':{'status':'pass'}}
        votes=[{'voter_id':n,'model_family':n,'review_axes':self.axes(),'knowledge_scope':'general'} for n in 'abc']
        axes=aggregate_axes(votes,proposal,c)
        self.assertEqual([axes[k]['status'] for k in ('source','expression','mapping','scope')],
                         ['supported','standard','valid','include'])

    def test_negative_wilson_threshold_is_independent(self):
        report=find_reject_threshold([0]*100+[1]*100,[.1]*100+[.9]*100)
        self.assertTrue(report['enabled'])
        self.assertEqual(report['threshold'],.1)


if __name__=='__main__':
    unittest.main()
