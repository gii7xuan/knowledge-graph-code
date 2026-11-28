from contextlib import nullcontext
from pathlib import Path
import json
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from evaluation import recovery_review_coordinator as coordinator
from evaluation.full_corpus_experiment import write, read
from evaluation.corpus_review_workspace import file_hash
from review_agent.repository import ReviewRepository


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / 'runs' / '_test_recovery_review' / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root)

    def test_review_baseline_survives_live_intake_growth(self):
        root = self.root
        repository = ReviewRepository(root / 'review.sqlite3'); repository.initialize()
        with repository.transaction() as c:
            c.execute('CREATE TABLE sentinel(value TEXT)'); c.execute("INSERT INTO sentinel VALUES('old')")
        write(root / 'code_fingerprints.json', {})
        budget = SimpleNamespace(database=root / 'provider_account.sqlite3')
        engine = SimpleNamespace(directory=root, repository=repository, config={'mode':'shadow'}, state={},
            release_root=root/'releases', budget=budget, all_candidates=lambda:[])
        review, record = coordinator.open_review(engine, root)
        baseline = Path(review.review_workspace['session'])/'baseline/review.sqlite3'
        before = file_hash(baseline)
        with repository.transaction() as c:c.execute("INSERT INTO sentinel VALUES('new intake')")
        resumed, saved = coordinator.open_review(engine, root)
        self.assertEqual(record, saved)
        self.assertEqual(file_hash(baseline), before)
        self.assertIs(resumed.budget, budget)
        with resumed.repository.connect() as c:self.assertEqual(c.execute('select count(*) from sentinel').fetchone()[0],1)

    def test_source_and_review_batches_alternate_on_one_account(self):
        root = self.root
        write(root/'status.json',{});write(root/'summary.json',{})
        write(root/'recovery/status.json',{'completed_jobs':0,'total_jobs':4})
        calls=[]
        budget=SimpleNamespace(check=lambda:{},snapshot=lambda:{'provider_requests':7},installed=nullcontext,database=root/'account.sqlite3')
        candidates=[{'candidate_id':'a'},{'candidate_id':'b'}]
        engine=SimpleNamespace(review_enabled=False,check_code=Mock(),budget=budget,all_candidates=lambda:candidates)
        review=SimpleNamespace(config={'mode':'shadow'},directory=root/'review',repository=SimpleNamespace(database_path=root/'review/db.sqlite3'),
            budget=budget,check_code=Mock(),all_candidates=lambda:candidates,
            review_candidates=lambda all_rows, pending_candidates: calls.append(('review',[r['candidate_id'] for r in pending_candidates])))
        intake={'candidate_ids':['a','b'],'review_cursor':0}
        def recover(directory,grant_id,start_job,max_jobs):
            calls.append(('source',start_job))
            result={'completed_jobs':min(start_job+max_jobs,4),'total_jobs':4,'applied_jobs':min(start_job+max_jobs,4),
                'pending_reconciliation_jobs':0,'status':'authorized_recovery_batch_completed'}
            write(root/'recovery/status.json',result)
            return result
        with patch.object(coordinator,'StreamingExperiment',return_value=engine),patch.object(coordinator,'open_review',return_value=(review,intake)), \
             patch.object(coordinator,'recover',side_effect=recover),patch.object(coordinator,'keep_system_awake',return_value=nullcontext()):
            result=coordinator.run(root,'grant',recovery_batch=2,review_batch=1)
        self.assertEqual(calls,[('source',0),('review',['a']),('source',2),('review',['b'])])
        self.assertEqual(result['review_cursor'],2)
        self.assertEqual(read(root/'active_combined_review.json')['review_cursor'],2)
        self.assertTrue(read(root/'status.json')['triple_review_enabled'])
        self.assertEqual(result['status'],'finished_with_recorded_gaps_and_handoffs')

    def test_formal_active_policy_changes_only_the_experiment_working_config(self):
        root = self.root
        repo = ReviewRepository(root/'review.sqlite3');repo.initialize()
        write(root/'code_fingerprints.json',{})
        write(root/'coordinator_review_policy.json',{'mode':'active','routing':{
            'auto_routing_enabled':True,'auto_accept_enabled':True,'auto_revise_enabled':True,
            'semantic_auto_reject_enabled':True,'cold_start_fallback_enabled':True}})
        original={'mode':'shadow','routing':{'auto_accept_enabled':False},'neo4j':{'auto_import_enabled':False}}
        engine=SimpleNamespace(directory=root,repository=repo,config=original,state={},release_root=root/'releases',
            budget=SimpleNamespace(database=root/'provider_account.sqlite3'),all_candidates=lambda:[])
        review,_=coordinator.open_review(engine,root)
        self.assertEqual(review.config['mode'],'active')
        self.assertTrue(review.config['routing']['auto_revise_enabled'])
        self.assertTrue(review.config['routing']['auto_accept_enabled'])
        self.assertFalse(review.config['neo4j']['auto_import_enabled'])
        self.assertEqual(engine.config['mode'],'shadow')
        self.assertFalse(engine.config['routing']['auto_accept_enabled'])
        self.assertEqual(review.config['experiment_execution']['purpose'],'formal_experiment')

    def test_corpus_driver_drains_automatic_revision_with_global_billing_context(self):
        from evaluation.full_corpus_experiment import Experiment
        # Load downstream modules before patching their imported dependencies.
        # Otherwise a first import can retain a mock after this test finishes.
        import ontology_review.runtime
        import ontology_review.publisher
        import evaluation.ontology_handoff
        repo=Mock()
        repo.claim_job.side_effect=[{'job_id':'job','job_type':'auto_revise','lease_token':'lease',
            'payload':{'task_id':'task'}},None,None]
        repo.auto_revision_task.return_value={'candidate_id':'c','base_revision':1}
        repo.get_revision.return_value={'ontology_release_path':str(self.root/'release')}
        engine=SimpleNamespace(repository=repo,config={'mode':'active'},voters=[],planner=Mock(),index={},
            budget=SimpleNamespace(check=Mock(),snapshot=lambda:{'quarantined_owners':[]}),
            check_code=Mock(),event=Mock(),state={'stage_status':{}})
        with patch('evaluation.corpus_review_workspace.activate'),patch('review_agent.orchestrator.ReviewOrchestrator'), \
             patch('review_agent.ontology_guard.OntologyGuard'),patch('review_agent.ontology_guard.load_snapshot',return_value={}), \
             patch('evaluation.full_corpus_experiment.scoped_client',side_effect=lambda client,*args:client), \
             patch('review_agent.auto_revision.execute_auto_revision',return_value={'status':'applied'}) as execute:
            Experiment.review_candidates(engine,[{'candidate_id':'c'}],pending_candidates=[])
        self.assertIn('auto_revise',repo.claim_job.call_args.kwargs['job_types'])
        self.assertEqual(execute.call_args.args[1]['_job_lease_token'],'lease')
        self.assertEqual(engine.budget.stage,'agent_review')
        self.assertEqual(engine.budget.owner,'c')
        self.assertEqual(engine.event.call_args.args[0],'automatic_revision')

    def test_durable_queue_can_claim_the_automatic_revision_job_type(self):
        repo=ReviewRepository(self.root/'claim.sqlite3');repo.initialize()
        expected=repo.create_job('auto_revise',{'task_id':'task'})
        job=repo.claim_job('formal-worker',job_types=['audit','ontology_extension','auto_revise'])
        self.assertEqual(job['job_id'],expected['job_id'])
        self.assertEqual(job['job_type'],'auto_revise')


if __name__=='__main__':unittest.main()
