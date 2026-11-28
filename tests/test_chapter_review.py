"""Chapter budget isolation, unknown handoff, compact planning and frozen preparation."""
from copy import deepcopy
import json,shutil,unittest
from pathlib import Path
from uuid import uuid4

from evaluation.chapter_review import ChapterFence
from review_agent.repository import ReviewRepository
from review_agent import planner_delivery
from review_agent.planner_contracts import argument_schemas


class ChapterFenceTests(unittest.TestCase):
    def setUp(self):
        root=Path(__file__).resolve().parents[1]/'outputs'
        self.folder=(root/('chapter-fence-test-'+uuid4().hex)).resolve();assert self.folder.is_relative_to(root.resolve())
        self.folder.mkdir();self.addCleanup(shutil.rmtree,self.folder)
        self.repo=ReviewRepository(self.folder/'review.sqlite3');self.repo.initialize()
        self.fence=ChapterFence({'llm_calls':7,'known_tokens':100000,'seconds':120},{'first':1,'second':2},['a','b','c'],tokens_per_initial_seat=10)
        self.fence.register(self.repo.database_path)

    def request(self,cid,seat='a',kind='triple_review'):
        revision=1 if cid=='first' else 2
        proposal={'candidate':{'candidate_id':cid,'revision':revision},'candidate_id':cid}
        return self.fence.allow_request({'id':seat},proposal,kind)

    def add_receipt(self,cid,status='api_error',unknown=False):
        key=uuid4().hex;owner='test-owner';self.repo.claim_validation_request(key,owner)
        attempt=self.repo.begin_request_attempt(key,owner,60,{'task_type':'planner_action',
            'proposal':{'candidate_id':cid},'binding':{'voter_id':'planner'}})
        self.repo.finish_request_attempt(attempt,owner,{'voter_id':'planner','response_status':status,'outcome_unknown':unknown,
            'input_tokens':10,'output_tokens':2})
        return attempt

    def test_advanced_calls_cannot_consume_later_candidates_first_ballots(self):
        self.assertTrue(self.request('first','a'))
        self.assertTrue(self.request('first','planner','planner_action'))
        self.assertFalse(self.request('first','planner','planner_action'))
        self.assertTrue(self.request('first','b'));self.assertTrue(self.request('first','c'))
        for seat in 'abc':self.assertTrue(self.request('second',seat))
        self.assertEqual(self.fence.snapshot()['dispatch_reservations'],7)
        self.assertEqual(self.fence.snapshot()['reserved_initial_slots'],0)

    def test_unknown_stays_with_its_candidate_and_other_candidates_continue(self):
        self.add_receipt('first',unknown=True)
        self.assertFalse(self.request('first','a'))
        self.assertTrue(self.request('second','a'))
        snapshot=self.fence.snapshot()
        self.assertEqual(snapshot['unknown_requests'],1)
        self.assertEqual(snapshot['quarantined_candidate_ids'],['first'])
        self.assertIsNone(snapshot['stop_reason'])

    def test_late_receipt_updates_usage_without_a_second_provider_attempt(self):
        identity=self.add_receipt('first',unknown=True)
        self.assertEqual(self.fence.snapshot()['known_tokens'],12)
        self.repo.finish_request_attempt(identity,'test-owner',{'voter_id':'planner','response_status':'ok','input_tokens':13,'output_tokens':3},late=True)
        snapshot=self.fence.snapshot()
        self.assertEqual(snapshot['known_tokens'],16)
        self.assertEqual(snapshot['unique_provider_attempts'],1)

    def test_a_local_handoff_releases_unneeded_initial_reservations(self):
        self.fence.root_finished('first')
        self.assertEqual(self.fence.snapshot()['reserved_initial_slots'],3)
        for seat in 'abc':self.assertTrue(self.request('second',seat))


class CompactPlannerTests(unittest.TestCase):
    def setUp(self):
        from tests.test_short_planner import ShortPlannerTests
        fixture=ShortPlannerTests('runTest');fixture.setUp();self.fixture=fixture

    def test_contracts_are_factored_but_every_choice_and_variable_check_remains(self):
        f=self.fixture
        legacy,_=planner_delivery.build(f.state,f.payload,f.tools)
        f.state.context['planner_delivery_version']=planner_delivery.COMPACT_VERSION
        compact,_=planner_delivery.build(f.state,f.payload,f.tools)
        self.assertEqual([c['choice_id'] for c in legacy['legal_choices']],[c['choice_id'] for c in compact['legal_choices']])
        for before,after in zip(legacy['legal_choices'],compact['legal_choices']):
            self.assertEqual(before['parameters_schema'],compact['parameter_contracts'][after['parameters_schema_id']])
        self.assertEqual(compact['output_schema']['properties']['parameters'],{'type':'object','additionalProperties':True})
        self.assertLess(len(json.dumps(compact)),len(json.dumps(legacy)))
        choice=next(c for c in compact['legal_choices'] if c['tool']=='finish_review')
        with self.assertRaises(ValueError):
            planner_delivery.project({'choice_id':choice['choice_id'],'parameters':{'target_issue':'injected'}},{'payload':compact})

    def test_transport_ends_with_short_action_instruction_and_never_requests_input_echo(self):
        from review_agent.planner_requests import proposal_for,judge_once
        from review_agent.llm_clients import MockLLMClient,LLMResponse
        f=self.fixture;f.state.context['planner_delivery_version']=planner_delivery.COMPACT_VERSION
        captured={}
        def answer(payload,**kwargs):
            captured.update(kwargs)
            choice=next(c for c in payload['legal_choices'] if c['tool']=='finish_review')
            return LLMResponse({'choice_id':choice['choice_id'],'parameters':{}},input_tokens=12,output_tokens=5)
        client=MockLLMClient([]);client.complete_json=answer
        voter={'id':'planner','model_id':'mock','model_family':'mock','client':client,'max_output_tokens':4096}
        proposal=proposal_for(f.state,f.payload,f.tools,voter=voter)
        result=judge_once(voter,proposal)
        self.assertEqual(result['response_status'],'ok',result)
        self.assertIn('不要输出 audit_id',captured['user_suffix'])
        self.assertTrue(captured['compact_json'])
        self.assertEqual(proposal['version'],planner_delivery.COMPACT_VERSION)


class ChapterPrepareTests(unittest.TestCase):
    def test_current_immutable_revision_is_frozen_without_old_votes_or_model_calls(self):
        from tests.test_review_four_axes import FourAxisIntegrationTests
        from evaluation.chapter_review import prepare
        from evaluation.agent_resolution import verify
        fixture=FourAxisIntegrationTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        candidate,_,_=fixture.run_case(version='validator_response_v8')
        root=Path(__file__).resolve().parents[1]/'outputs'
        output=(root/('chapter-prepare-test-'+uuid4().hex)).resolve()
        staging=output.with_name(output.name+'_inputs')
        for path in (output,staging):
            assert path.is_relative_to(root.resolve())
            self.addCleanup(lambda p=path:shutil.rmtree(p) if p.exists() else None)
        result=prepare(output,fixture.fixture.repo.database_path,run_id=candidate['run_id'],
            limits={'llm_calls':7,'known_tokens':100000,'seconds':120})
        self.assertEqual(result['model_calls'],0)
        frozen,bindings=verify(output)
        self.assertEqual(len(bindings),fixture.fixture.repo.count_candidates(candidate['run_id']))
        target=ReviewRepository(output/'review.sqlite3')
        self.assertEqual(target.get_revision(candidate['candidate_id']),candidate)
        with target.connect() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM request_attempts').fetchone()[0],0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM audit_runs').fetchone()[0],0)


if __name__=='__main__':unittest.main()
