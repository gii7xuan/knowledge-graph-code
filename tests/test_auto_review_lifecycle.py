import unittest
from pathlib import Path
from uuid import uuid4
import time
from unittest.mock import patch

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


def inline_review_worker(sender, payload):
    repo = ReviewRepository(payload["database"])
    repo.job_lease_binding = payload["job_binding"]
    cid, revision = payload["candidate_id"], payload["revision"]
    audit = repo.start_audit(cid, revision, {
        "audit_id": payload["audit_id"], "mode": "active", "job_id": payload["job_id"],
        "inline_revision_owner": payload["inline_revision_owner"],
    })
    decision = "auto_revise" if revision == 1 else "manual_review"
    if revision > 1 and payload["config"]["planner"]["enabled"]:
        raise AssertionError("inline recheck must use the deterministic planner")
    result = {"decision": decision, "independent_review_completed": True}
    committed = repo.commit_audit_if_current(cid, revision, audit, result)
    sender.send({"status": "completed", "result": {**result, "committed": committed}})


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

    def test_batch_reserves_revision_and_rechecks_new_version_before_completion(self):
        from review_agent.batch import run_review_batch

        parent = self.repo.create_job("audit", {"run_id": "run_test"})
        job_id = parent["job_id"]
        lease = self.repo.claim_job("batch_owner", job_id=job_id)
        binding = {"job_id": job_id, "owner": "batch_owner", "lease_token": lease["lease_token"]}
        phases = []

        def apply_stub(service, payload, *, inline_recheck_job_id, inline_batch_binding):
            repo = service.repository
            task = repo.auto_revision_task(payload["task_id"])
            self.assertEqual(inline_recheck_job_id, job_id)
            self.assertEqual(inline_batch_binding, binding)
            self.assertIsNone(repo.claim_job("background", job_types=("auto_revise",)))
            updated = repo.revise_candidate(task["candidate_id"], task["baseline_row_version"],
                {"triple": {"tail": "corrected"}},
                _auto_revision_metadata={"revision_source": "auto_revise", "auto_revision_count": 1})
            repo.update_auto_revision_task(task["task_id"], "applied")
            return {"status": "revision_applied", "inline_requeued": True, "new_revision": updated["revision"],
                    "recheck_baseline_row_version": updated["row_version"]}

        config = {"mode": "active", "planner": {"enabled": True, "strategy": "deterministic"},
                  "routing": {"auto_routing_enabled": True, "auto_revise_enabled": True, "max_auto_revisions": 1}}
        with patch("review_agent.auto_revision.execute_auto_revision", side_effect=apply_stub):
            result = run_review_batch(self.repo, "run_test", config, candidate_ids=["cand_test"],
                job_id=job_id, job_binding=binding, _worker_target=inline_review_worker,
                on_progress=lambda progress: phases.append(progress["phase"]))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([r["revision"] for r in result["results"]], [1, 2])
        self.assertEqual(result["auto_revised_requeued"], 1)
        self.assertEqual(result["auto_revision_round"], 1)
        self.assertEqual(self.repo.latest_decision("cand_test")["decision"], "manual_review")
        self.assertEqual(phases[-1], "candidate_review")
        self.assertIn("auto_revision", phases)
        with self.repo.connect() as c:
            jobs = c.execute("SELECT job_type,status FROM jobs ORDER BY job_type").fetchall()
        self.assertEqual([tuple(job) for job in jobs], [("audit", "running"), ("auto_revise", "completed")])

    def test_paused_batch_reclaims_its_frozen_revision_handoff_when_resumed(self):
        from review_agent.auto_revision import recover_auto_reviews

        parent = self.repo.create_job("audit", {"run_id": "run_test"})
        job_id = parent["job_id"]
        lease = self.repo.claim_job("batch_owner", job_id=job_id)
        audit = self.repo.start_audit("cand_test", 1, {
            "mode": "active", "job_id": job_id, "inline_revision_owner": "original_execution",
        })
        self.assertTrue(self.repo.commit_audit_if_current("cand_test", 1, audit, {"decision": "auto_revise"}))
        task_job, = self.repo.inline_revision_jobs("original_execution", job_id)
        self.repo.release_inline_revision_jobs("original_execution", paused=True)
        self.repo.complete_job(job_id, {}, paused=True, owner="batch_owner", lease_token=lease["lease_token"])

        self.assertIsNone(self.repo.claim_job("background", job_types=("auto_revise",)))
        self.assertEqual(recover_auto_reviews(self.repo, stale_seconds=0)["repaired_jobs"], [])
        self.repo.resume_job(job_id, "test resume")
        self.repo.claim_job("batch_owner", job_id=job_id)
        resumed_job, = self.repo.inline_revision_jobs("resumed_execution", job_id)
        self.assertEqual(resumed_job["job_id"], task_job["job_id"])
        self.assertNotEqual(resumed_job["lease_token"], task_job["lease_token"])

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
