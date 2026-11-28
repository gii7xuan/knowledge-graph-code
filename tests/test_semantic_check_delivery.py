"""Known semantic inconsistencies receive one check-bound, separately recorded review."""
from copy import deepcopy
import unittest

from review_agent import semantic_check_delivery as delivery
from review_agent.contracts import sha256_json


def unresolved(ids):
    return {'kind':'unresolved','normalization':None,'rule_id':'MOD-001','meaning_effect':'unresolved',
        'suggested_change':'Resolve modality from source.','note':'MOCK uncertainty remains.','evidence_ids':ids}


class CheckProjectionTests(unittest.TestCase):
    def setUp(self):
        self.original={'dimensions':{c:{'status':'pass','evidence_ids':['e'],'note':'original'} for c in delivery.CHECKS},
            'expression_findings':[],'evidence_assessments':[{'evidence_id':'e','role':'counter','note':'original'}]}
        self.original['dimensions']['qualifiers']['status']='unknown'
        self.proposal={'base_proposal':{'response_contract_version':'validator_response_v8'},
            'target_checks':['qualifiers'],'original_response':deepcopy(self.original),
            'original_response_hash':sha256_json(self.original)}
        self.raw={'checks':{'qualifiers':{'judgment':deepcopy(self.original['dimensions']['qualifiers']),
            'findings':[unresolved(['e'])]}}}

    def test_missing_finding_and_status_conflict_are_both_diagnosed(self):
        self.assertEqual(delivery.targets(self.original),['qualifiers'])
        changed=deepcopy(self.original)
        finding=unresolved(['e']);finding.update(check='qualifiers',kind='semantic_error',meaning_effect='changed')
        changed['expression_findings']=[finding]
        self.assertEqual(delivery.targets(changed),['qualifiers'])
        changed['dimensions']['qualifiers']['status']='fail'
        self.assertEqual(delivery.targets(changed),[])

    def test_assembly_preserves_all_other_checks_roles_and_original(self):
        merged,proof=delivery.project(self.raw,self.proposal)
        self.assertEqual(merged['dimensions']['qualifiers']['status'],'unknown')
        self.assertEqual(merged['expression_findings'][0]['check'],'qualifiers')
        for c in delivery.CHECKS[:-1]:self.assertEqual(merged['dimensions'][c],self.original['dimensions'][c])
        self.assertEqual(merged['evidence_assessments'],self.original['evidence_assessments'])
        self.assertEqual(self.original,self.proposal['original_response'])
        self.assertEqual(proof['assembled_response_hash'],sha256_json(merged))
        self.raw['checks']['entity_reference']=deepcopy(self.raw['checks']['qualifiers'])
        with self.assertRaises(ValueError):delivery.project(self.raw,self.proposal)

    def test_projection_proof_cannot_hide_changed_judgments(self):
        merged,proof=delivery.project(self.raw,self.proposal)
        result={'wire_response':self.raw,'delivery_projection':proof,'review_vote':{'raw_response':merged}}
        self.assertTrue(delivery.verify(result,self.proposal))
        result['review_vote']['raw_response']['dimensions']['qualifiers']['status']='pass'
        self.assertFalse(delivery.verify(result,self.proposal))


class CheckTransportTests(unittest.TestCase):
    def test_one_reassessment_preserves_unknown_and_invalid_original_with_no_resend(self):
        from tests.test_review_four_axes import FourAxisIntegrationTests
        from review_agent.experiment_profiles import build_config
        from review_agent.runtime import AgentRuntime
        from review_agent.orchestrator import ReviewOrchestrator
        from review_agent.planner_contracts import ActionError
        from review_agent.semantic_recheck import candidates,valid,judge_once
        fixture=FourAxisIntegrationTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        c,_,old=fixture.run_case(version='validator_response_v8')
        config=build_config(fixture.fixture.config,profile='handoff_revision')
        counts=[]
        for member in old.validators:
            base=member['client']._callable
            def respond(payload,base=base):
                if payload.get('task_type')==delivery.VERSION:
                    counts.append(payload)
                    record=deepcopy(payload['original_records']['qualifiers']['judgment'])
                    return {'checks':{'qualifiers':{'judgment':record,'findings':[unresolved(record['evidence_ids'])]}}}
                raw=base(payload)
                raw['dimensions']['qualifiers']['status']='unknown'
                f=unresolved(raw['dimensions']['qualifiers']['evidence_ids'])
                f.update(check='qualifiers',kind='semantic_error',meaning_effect='changed')
                raw['expression_findings']=[f]
                return raw
            member['client']._callable=respond
        orchestrator=ReviewOrchestrator(fixture.fixture.repo,old.ontology_guard,old.validators,
            config=config,planner_client=None)
        runtime=AgentRuntime(orchestrator);runtime.initialize(c['candidate_id'],c['revision'],fixture.fixture.index,{})
        runtime.tools.inspect_ontology(None,'source check');runtime.tools.run_validation()
        before=deepcopy(runtime.repository.get_audit(c['candidate_id'],runtime.state.audit_id)['votes'])
        self.assertEqual(candidates(runtime.state),['a','b','c'])
        result=runtime.tools.review_semantic_contract('a')
        self.assertEqual(result['status'],'completed',result)
        self.assertTrue(valid(result,result['review_proposal']))
        self.assertEqual(result['review_vote']['dimensions']['qualifiers']['status'],'unknown')
        self.assertEqual(len(counts),1)
        self.assertEqual(runtime.repository.get_audit(c['candidate_id'],runtime.state.audit_id)['votes'],before)
        with self.assertRaises(ActionError):runtime.tools.review_semantic_contract('a')
        self.assertEqual(len(counts),1)
        for receipt in runtime.state.current_validation()['votes']:receipt['outcome_unknown']=True
        self.assertEqual(candidates(runtime.state),[])
        # A new independently judged status/finding conflict still fails the full contract.
        response=deepcopy(result['wire_response'])
        response['checks']['qualifiers']['judgment']['status']='pass'
        member=old.validators[0];member['client']._callable=lambda payload:response
        invalid=judge_once(member,result['review_proposal'])
        self.assertEqual(invalid['response_status'],'invalid_contract',invalid)


if __name__=='__main__':unittest.main()
