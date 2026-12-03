from copy import deepcopy
import unittest

from review_agent.batch import versions_for
from review_agent.request_cache import validation_request_key
from review_agent.validators import judge_validator
from tests import test_field_spec as fixtures


class ActiveModeReuseTests(unittest.TestCase):
    def test_shadow_checkpoint_is_not_active_and_paid_semantic_votes_are_reused(self):
        fixture=fixtures.FieldSpecIntegrationTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        candidate,_,owner,audit,old=fixture.run_case(frequency=False)
        repo=owner.repository
        self.assertEqual(audit['mode'],'shadow')
        active_config={**owner.config,'mode':'active'}
        self.assertFalse(repo.has_healthy_audit(candidate['candidate_id'],1,versions_for(active_config),owner.committee_members()))
        owner.config=active_config
        context={**audit['context'],'mode':'active','admission_policy':owner.admission_policy()}
        active=owner._proposal('active-reuse',old['candidate'],old['ontology_check'],old['evidence_bundle'],old['round_id'],context)
        self.assertNotEqual(active['proposal_digest'],old['proposal_digest'])
        for voter in owner.validators:
            self.assertEqual(validation_request_key(voter,old),validation_request_key(voter,active))
            before=len(voter['client'].calls)
            vote=judge_validator(voter,active,repository=repo)
            self.assertEqual(vote['response_status'],'ok',vote)
            self.assertTrue(vote['cached']);self.assertEqual(vote['actual_calls'],0)
            self.assertEqual(len(voter['client'].calls),before)
            self.assertEqual(vote['proposal_digest'],active['proposal_digest'])
        self.assertEqual(repo.get_audit(candidate['candidate_id'],audit['audit_id'])['mode'],'shadow')


if __name__=='__main__':unittest.main()
