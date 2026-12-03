"""Completed deterministic reviews must be recognized on the next batch run."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from review_agent.batch import versions_for
from review_agent.orchestrator import ReviewOrchestrator
from tests import test_field_spec as fixtures


class DeterministicCheckpointVersionTests(unittest.TestCase):
    def test_disabled_durable_planner_metadata_and_scope_are_frozen_for_checkpoint_reuse(self):
        fixture=fixtures.FieldSpecIntegrationTests('runTest')
        fixture.setUp();self.addCleanup(fixture.doCleanups)
        original=ReviewOrchestrator.__init__
        def configure(owner,*args,**kwargs):
            config=deepcopy(kwargs.get('config') or {})
            config['planner']={**config.get('planner',{}),'enabled':False,'strategy':'deterministic',
                'durable_requests':True,'failure_policy':'bounded_minimum_v1'}
            kwargs['config']=config
            original(owner,*args,**kwargs)
        with patch.object(ReviewOrchestrator,'__init__',configure):
            candidate,result,owner,audit,_=fixture.run_case(frequency=False)
        self.assertTrue(result['independent_review_completed'])
        versions=versions_for(owner.config)
        for key,value in versions.items():self.assertEqual(audit['context'].get(key),value,key)
        for key in ('planner_request_contract_version','planner_failure_policy_hash','scope_policy_hash'):
            self.assertIn(key,audit['context'])
        repo=owner.repository;members=owner.committee_members()
        self.assertTrue(repo.has_healthy_audit(candidate['candidate_id'],candidate['revision'],versions,members))
        changed=deepcopy(versions);changed['scope_policy_hash']='different-scope'
        self.assertFalse(repo.has_healthy_audit(candidate['candidate_id'],candidate['revision'],changed,members))
        changed_members=deepcopy(members);changed_members[0]['model_id']='different-model'
        self.assertFalse(repo.has_healthy_audit(candidate['candidate_id'],candidate['revision'],versions,changed_members))


if __name__=='__main__':unittest.main()
