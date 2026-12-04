import unittest
from pathlib import Path
from uuid import uuid4
import time

from review_agent.repository import ReviewRepository
from tests.test_review_agent_v3 import candidate


def blocked_recheck_worker(sender, payload):
    repo=ReviewRepository(payload['database'])
    repo.start_audit(payload['candidate_id'],payload['revision'],{
        'audit_id':payload['audit_id'],'mode':'active','execution_deadline_epoch':payload['deadline_epoch'],
        'admission_policy':{'tiered_routing':True}})
    time.sleep(20)


def uninitialized_recheck_worker(sender, payload):
    time.sleep(20)


class AutoReviewLifecycleTests(unittest.TestCase):
    def setUp(self):
        database=Path(__file__).resolve().parents[1]/'runs'/'_test_auto_review'/f'{uuid4().hex}.sqlite3'
        def cleanup():
            for path in (database,Path(str(database)+'-wal'),Path(str(database)+'-shm')):
                path.unlink(missing_ok=True)
        self.addCleanup(cleanup)
        self.repo=ReviewRepository(database)
        self.repo.initialize()
        self.repo.create_run({'run_id':'run_test','schema_version':'triple_review_v3','mode':'active',
                              'source_hash':'doc','ontology_hash':'onto'})
        self.repo.add_candidate(candidate())

    def start(self, mode='active'):
        current=self.repo.get_candidate('cand_test')
        audit=self.repo.start_audit('cand_test',1,{'mode':mode,'admission_policy':{'tiered_routing':True,
            'max_auto_revisions':1}})
        return audit,current['row_version']

    def test_shadow_keeps_authoritative_state_unchanged(self):
        before=self.repo.get_candidate('cand_test')
        audit,_=self.start('shadow')
        self.repo.commit_shadow_audit_observation('cand_test',1,audit,{'decision':'auto_accept'})
        after=self.repo.get_candidate('cand_test')
        self.assertEqual(before['row_version'],after['row_version'])
        self.assertIsNone(self.repo.latest_decision('cand_test'))
        with self.repo.connect() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM import_outbox').fetchone()[0],0)

    def handoff(self):
        audit,_=self.start()
        result={'decision':'auto_revise','workflow_state':'auto_revision_pending','reason_codes':[],
                'admission_policy':{'tiered_routing':True},'repair_targets':['CONDITION_MISSING']}
        self.assertTrue(self.repo.commit_audit_if_current('cand_test',1,audit,result))
        with self.repo.connect() as c:
            task=c.execute('SELECT task_id FROM auto_revision_tasks').fetchone()[0]
        return self.repo.auto_revision_task(task)

    def test_handoff_records_post_commit_baseline_and_one_job(self):
        task=self.handoff()
        self.assertEqual(task['baseline_row_version'],self.repo.get_candidate('cand_test')['row_version'])
        with self.repo.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM jobs WHERE job_type='auto_revise'").fetchone()[0],1)

    def test_new_authoritative_audit_can_retry_failed_task_and_preserves_old_attempt(self):
        old=self.handoff()
        self.repo.escalate_failed_revision_to_manual_review('cand_test',1,old['baseline_row_version'],old['task_id'],['AUTO_REVISE_UNRESOLVED'])
        latest=self.handoff()
        self.assertEqual(latest['task_id'],old['task_id'])
        self.assertNotEqual(latest['parent_audit_id'],old['parent_audit_id'])
        self.assertEqual(latest['status'],'auto_revision_pending')
        with self.repo.connect() as c:
            row=c.execute('SELECT record_json FROM auto_revision_task_history WHERE task_id=?',(old['task_id'],)).fetchone()
        import json
        self.assertEqual(json.loads(row[0])['status'],'failed_escalated')
        from review_agent.auto_revision import execute_auto_revision
        from review_agent.service import ReviewService
        stale=execute_auto_revision(ReviewService(self.repo),{'task_id':old['task_id'],'parent_audit_id':old['parent_audit_id']})
        self.assertEqual(stale['status'],'superseded_by_newer_audit')
        self.assertEqual(self.repo.auto_revision_task(latest['task_id'])['status'],'auto_revision_pending')

    def test_failed_draft_is_visible_and_shadow_does_not_take_authority(self):
        task=self.handoff()
        self.start('shadow')
        result=self.repo.escalate_failed_revision_to_manual_review('cand_test',1,task['baseline_row_version'],
            task['task_id'],['AUTO_REVISE_PATCH_EMPTY'])
        self.assertEqual(result['status'],'failed_escalated')
        self.assertEqual(self.repo.latest_decision('cand_test')['decision'],'manual_review')
        again=self.repo.escalate_failed_revision_to_manual_review('cand_test',1,task['baseline_row_version'],
            task['task_id'],['AUTO_REVISE_PATCH_EMPTY'])
        self.assertNotEqual(again['status'],'failed_escalated')

    def test_new_active_audit_prevents_old_escalation(self):
        task=self.handoff()
        self.start('active')
        result=self.repo.escalate_failed_revision_to_manual_review('cand_test',1,task['baseline_row_version'],
            task['task_id'],['AUTO_REVISE_PATCH_EMPTY'])
        self.assertEqual(result['status'],'superseded_by_newer_audit')
        self.assertEqual(self.repo.latest_decision('cand_test')['decision'],'auto_revise')

    def test_escalation_requires_the_stored_frozen_baseline(self):
        task=self.handoff()
        with self.repo.transaction(immediate=True) as c:
            c.execute('UPDATE candidates SET row_version=row_version+1 WHERE candidate_id=?',('cand_test',))
        result=self.repo.escalate_failed_revision_to_manual_review('cand_test',1,
            self.repo.get_candidate('cand_test')['row_version'],task['task_id'],['AUTO_REVISE_UNRESOLVED'])
        self.assertEqual(result['status'],'frozen_baseline_mismatch')
        self.assertEqual(self.repo.latest_decision('cand_test')['decision'],'auto_revise')

    def test_hard_killed_child_review_is_escalated_by_parent(self):
        self.assert_killed_review_escalates(blocked_recheck_worker)

    def test_child_timeout_before_audit_creation_is_escalated(self):
        self.assert_killed_review_escalates(uninitialized_recheck_worker)

    def assert_killed_review_escalates(self, worker):
        from review_agent.batch import run_review_batch
        current=self.repo.get_candidate('cand_test')
        self.repo.revise_candidate('cand_test',current['row_version'],{'triple':{'tail':'corrected'}},
            _auto_revision_metadata={'revision_source':'auto_revise','auto_revision_count':1})
        config={'mode':'active','planner':{'enabled':False,'strategy':'deterministic'},'validators':[],
            'consensus':{'committee_size':3,'required_votes':3,'minimum_distinct_families':3},
            'routing':{'auto_routing_enabled':True},'budget':{'total_timeout_seconds':2,'max_parallel_candidates':1}}
        result=run_review_batch(self.repo,'run_test',config,candidate_ids=['cand_test'],
                                force=True,_worker_target=worker)
        self.assertEqual(result['failed'],1,result)
        decision=self.repo.latest_decision('cand_test')
        self.assertEqual(decision['decision'],'manual_review')
        self.assertEqual(decision['revision'],2)
        self.assertEqual(decision['decision_source'],'recheck_failure_escalation')

    def test_dispatch_failure_cannot_overwrite_human_change_or_new_active_audit(self):
        from review_agent.auto_revision import record_failed_recheck_dispatch
        from review_agent.repository import utc_now
        current=self.repo.get_candidate('cand_test')
        frozen=current['row_version'];began=utc_now()
        self.start('active')
        self.assertFalse(record_failed_recheck_dispatch(self.repo,'cand_test',1,'missing_child',frozen,began))
        self.assertIsNone(self.repo.latest_decision('cand_test'))
        with self.repo.transaction(immediate=True) as c:
            c.execute('UPDATE candidates SET row_version=row_version+1 WHERE candidate_id=?',('cand_test',))
        self.assertFalse(record_failed_recheck_dispatch(self.repo,'cand_test',1,'missing_child',frozen,utc_now()))

    def test_recovery_escalates_failed_job_without_audit(self):
        from review_agent.auto_revision import recover_auto_reviews
        task=self.handoff()
        current=self.repo.get_candidate('cand_test')
        child=self.repo.revise_candidate('cand_test',current['row_version'],{'triple':{'tail':'corrected'}},
            _auto_revision_metadata={'revision_source':'auto_revise','auto_revision_count':1})
        job=self.repo.create_job('audit',{'auto_recheck':True,'recheck_baseline_row_version':child['row_version']})
        with self.repo.transaction(immediate=True) as c:
            c.execute("UPDATE jobs SET status='failed' WHERE job_id=?",(job['job_id'],))
            c.execute("UPDATE auto_revision_tasks SET status='applied',applied_revision=2,recheck_task_id=? WHERE task_id=?",
                      (job['job_id'],task['task_id']))
        recover_auto_reviews(self.repo,stale_seconds=0)
        self.assertEqual(self.repo.latest_decision('cand_test')['decision'],'manual_review')
        before=self.repo.get_candidate('cand_test')['row_version']
        recover_auto_reviews(self.repo,stale_seconds=0)
        self.assertEqual(self.repo.get_candidate('cand_test')['row_version'],before)

    def test_decision_filters_have_matching_counts(self):
        task=self.handoff()
        self.repo.escalate_failed_revision_to_manual_review('cand_test',1,task['baseline_row_version'],
            task['task_id'],['AUTO_REVISE_PATCH_EMPTY'])
        self.assertEqual(self.repo.count_candidates('run_test',decision_filter='manual_review'),1)
        self.assertEqual(len(self.repo.list_candidates('run_test',decision_filter='manual_review')),1)
        self.assertEqual(self.repo.count_candidates('run_test',decision_filter='auto_accept_revised'),0)


if __name__=='__main__':
    unittest.main()
