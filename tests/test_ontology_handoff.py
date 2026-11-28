"""Offline coverage of the ontology continuation, request accounting and wakeup."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evaluation.ontology_handoff import WorkflowFence, owner, publish_reviewed, rebound
from review_agent.contracts import sha256_json
from review_agent.experiment_profiles import build_config
from review_agent.extension_eligibility import extension_eligibility


class ProfileTests(unittest.TestCase):
    def test_compact_planner_preserves_complete_catalogue_and_dynamic_validation(self):
        from review_agent.planner_delivery import build,project
        from review_agent.planner_contracts import argument_schemas
        schemas=argument_schemas(True,True)
        dynamic=deepcopy(schemas['assess_ontology_coverage']);ids=['R'+str(i) for i in range(48)]
        dynamic['properties']['exclusions'].update(minItems=48,maxItems=48)
        dynamic['properties']['exclusions']['items']['properties']['relation_id']['enum']=ids
        state=SimpleNamespace(candidate={'candidate_id':'case'},context={'planner_delivery_version':'planner_choice_v2'})
        payload={'available_tools':['assess_ontology_coverage'],'required_obligations':[],'unresolved_issues':[],
            'action_parameter_schemas':{'assess_ontology_coverage':dynamic},
            'full_coverage_catalogue':{'complete':True,'properties':[{'id':i} for i in ids]}}
        wire,choices=build(state,payload,schemas)
        self.assertEqual(48,len(wire['full_coverage_catalogue']['properties']))
        self.assertNotIn('action_parameter_schemas',wire)
        params={'exclusions':[{'relation_id':i,'evidence_ids':['e'],'note':'source predicate differs'} for i in ids],
                'search_queries':['complete bound release']}
        proposal={'payload':wire}
        good={'choice_id':choices[0]['choice_id'],'parameters':params}
        self.assertEqual(48,len(project(good,proposal)['arguments']['exclusions']))
        bad=deepcopy(good);bad['parameters']['exclusions']=params['exclusions'][:8]
        with self.assertRaises(ValueError):project(bad,proposal)

    def test_new_workflow_enables_extension_without_changing_frozen_profiles(self):
        base={'consensus':{'committee_size':3}}
        for name in ('handoff_revision','experience_learning'):
            self.assertFalse(build_config(base,profile=name)['ontology_extension']['enabled'])
        c=build_config(base,profile='ontology_resolution_learning')
        self.assertTrue(c['ontology_extension']['enabled'])
        self.assertTrue(c['ontology_extension']['durable_requests'])
        self.assertFalse(c['ontology_extension']['auto_publish_enabled'])
        self.assertIn('request_ontology_extension',c['planner']['allowed_tools'])
        self.assertEqual(0,c['ontology_extension']['budget']['max_retries_per_request'])

    def state(self):
        return SimpleNamespace(candidate={'revision':1,'triple':{'head_type':'C','tail_type':'C'}},
            context={'resolution_snapshots_enabled':True,'response_contract_version':'validator_response_v8',
                     'agent_resolution_policy':{'ontology_pipeline_enabled':True}},
            ontology_lookup={'scope':'full_frozen_ontology','candidate_revision':1,'matched_ids':['R'],
                'mapping_preflight':{'relation_candidates':[{'id':'R','missing_information':['definition_missing_in_bound_release']}]}},
            guard={'relation_known':False},issues=[],pending_extension_id=None,
            current_validation=lambda:{'consensus':{'source_support_consensus':{'result':'supported'},
                'eligible_voter_ids':['a']},'votes':[{'voter_id':'a','schema_issue':'not_covered'}]})

    def test_missing_definition_is_not_forced_to_prove_global_absence(self):
        eligibility=extension_eligibility(self.state())
        self.assertIn('revise_definition',eligibility['allowed_change_kinds'])
        self.assertNotIn('add_object_property',eligibility['allowed_change_kinds'])
        self.assertEqual(['R'],eligibility['definition_fill_only_ids'])

    def test_missing_source_cannot_create_definition(self):
        state=self.state();state.current_validation=lambda:{'consensus':{'source_support_consensus':{'result':'insufficient'}}}
        self.assertFalse(extension_eligibility(state)['allowed_change_kinds'])

    def test_definitions_on_endpoint_classes_are_actionable(self):
        state=self.state();state.ontology_lookup['mapping_preflight']['entities']={'head':{'type_candidates':[
            {'class_id':'C','definition_available':False},{'class_id':'weak','definition_available':False}]}}
        self.assertEqual(['C','R'],extension_eligibility(state)['definition_fill_only_ids'])


class OntologyWorkflowTests(unittest.TestCase):
    def setUp(self):
        from tests.test_ontology_extension_agent import OntologyExtensionTests
        self.f=OntologyExtensionTests('runTest');self.f.setUp();self.addCleanup(self.f.doCleanups)

    def test_durable_ontology_planning_review_publication_and_fresh_candidate_job(self):
        f=self.f;f.config['ontology_extension']['durable_requests']=True
        f.config['ontology_extension']['budget'].update(max_retries_per_request=0,total_timeout_seconds=120)
        result=f.review()
        self.assertEqual('approve',result['recommendation'],result)
        with f.repo.connect() as c:
            requests=[json.loads(r[0]) for r in c.execute("SELECT metadata_json FROM request_attempts WHERE json_extract(metadata_json,'$.task_type')='planner_action'")]
        self.assertEqual(len(f.planner.calls),len(requests))
        self.assertTrue(all(r['proposal']['version']=='ontology_planner_action_v1' for r in requests))
        original_hash=sha256_json(f.repo.get_revision(f.candidate['candidate_id'],1))
        publication=publish_reviewed(f.repo,f.root,f.config,f.extension_id)
        self.assertEqual(original_hash,sha256_json(f.repo.get_revision(f.candidate['candidate_id'],1)))
        self.assertEqual(2,f.repo.get_revision(f.candidate['candidate_id'])['revision'])
        self.assertTrue(publication['reaudit_jobs'])
        self.assertFalse(publication['old_votes_reused'])

    def test_budget_counts_prior_requests_and_quarantines_only_unknown_owner(self):
        f=self.f
        fence=WorkflowFence({'llm_calls':100,'known_tokens':1000000,'seconds':120})
        fence.register(f.repo.database_path);fence.start_account()
        baseline=fence.reservations
        record={'task_type':'ontology_review','proposal':{'task_id':'extension_unknown'}}
        f.repo.claim_validation_request('key-test','test-owner')
        attempt=f.repo.begin_request_attempt('key-test','test-owner',60,record)
        f.repo.finish_request_attempt(attempt,'test-owner',{'response_status':'api_error','outcome_unknown':True,'input_tokens':3,'output_tokens':2})
        fence.refresh()
        self.assertIsNone(fence.stop)
        self.assertFalse(fence.allow_request({'id':'a'},{'task_id':'extension_unknown'},'ontology_review'))
        self.assertTrue(fence.allow_request({'id':'a'},{'candidate_id':'healthy'},'triple_review'))
        self.assertEqual(baseline+1,fence.reservations)
        self.assertEqual('extension_unknown',owner({'task_id':'extension_unknown'}))

    def test_ontology_planning_cannot_spend_later_initial_ballots(self):
        fence=WorkflowFence({'llm_calls':3,'known_tokens':1000000,'seconds':120})
        fence.initial_remaining={('later',s) for s in 'abc'}
        self.assertFalse(fence.allow_request({'id':'planner'},{'task_id':'extension'},'planner_action'))
        for seat in 'abc':self.assertTrue(fence.allow_request({'id':seat},{'candidate_id':'later'},'triple_review'))
        self.assertFalse(fence.initial_remaining)

    def test_unknown_ontology_plan_is_not_retried_or_replayed(self):
        f=self.f;f.config['ontology_extension']['durable_requests']=True
        f.config['ontology_extension']['budget']['max_retries_per_request']=0
        result=f.review(planner=[TimeoutError('synthetic timeout')])
        self.assertEqual('needs_human',result['recommendation'])
        self.assertEqual(1,len(f.planner.calls))
        replay=f.runtime.run(f.extension_id,result['audit_id'])
        self.assertTrue(replay.get('reused_completed'))
        self.assertEqual(1,len(f.planner.calls))


if __name__=='__main__':unittest.main()
