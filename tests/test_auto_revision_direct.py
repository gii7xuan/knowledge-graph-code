"""Direct revision application remains a pending version until full recheck."""
import json,unittest
from unittest.mock import patch
from tests import test_tiered_integration as integration
from review_agent.revision_service import RevisionService
from review_agent.repository import ConflictError


class DirectRevisionTests(unittest.TestCase):
    def setUp(self):
        self.fixture=integration.TieredIntegrationTests('runTest')
        self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)

    def run_pipeline(self,direct=True):
        original=self.fixture.review
        def configured(*args,**kwargs):
            candidate,result,owner=original(*args,**kwargs)
            owner.config['routing']['direct_apply_auto_revision']=direct
            return candidate,result,owner
        with patch.object(self.fixture,'review',side_effect=configured):
            if direct:
                with patch.object(RevisionService,'review',side_effect=AssertionError('no preliminary committee in direct mode')):
                    self.fixture.check_automatic_draft(use_review_seat=True)
            else:
                self.fixture.check_automatic_draft(enable_live_direct_after_audit=True)
        repo=self.fixture.fixture.fixture.repo
        with repo.connect() as c:
            task_id=c.execute('SELECT task_id FROM auto_revision_tasks').fetchone()[0]
        return repo,repo.auto_revision_task(task_id)

    def test_one_final_committee_admits_the_new_version_without_draft_votes(self):
        repo,task=self.run_pipeline()
        self.assertEqual(task['status'],'applied')
        self.assertEqual(task['result']['application_policy'],'direct_auto_recheck_v1')
        self.assertFalse(task['result']['admission_granted'])
        self.assertEqual(repo.get_candidate(task['candidate_id'])['revision'],2)
        decision=repo.latest_decision(task['candidate_id'])
        self.assertEqual(decision['decision'],'auto_accept')
        self.assertEqual(decision['revision'],2)
        audit=repo.get_audit(task['candidate_id'],decision['audit_id'])
        self.assertEqual(len(audit['votes']),3)
        self.assertTrue(all(v['response_status']=='ok' for v in audit['votes']))
        with repo.connect() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM revision_votes').fetchone()[0],0)
            jobs=[json.loads(r[0]) for r in c.execute("SELECT payload_json FROM jobs WHERE job_type='audit'")]
        self.assertEqual(sum(j.get('parent_task_id')==task['task_id'] for j in jobs),1)
        self.assertFalse(any(v.get('audit_id')==task['parent_audit_id'] for v in audit['votes']))

    def test_legacy_policy_still_requires_preliminary_approval(self):
        repo,task=self.run_pipeline(direct=False)
        with repo.connect() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM revision_votes').fetchone()[0],3)
        self.assertNotIn('application_policy',task['result'])

    def test_nonautomatic_apply_cannot_request_an_approval_bypass(self):
        repo=self.fixture.fixture.fixture.repo
        with self.assertRaises(ConflictError):
            RevisionService(repo).apply('missing','missing',skip_approval_check=True)

    def prepared(self, *, source_only=False):
        from review_agent.auto_revision import execute_auto_revision

        class Stopped(BaseException):pass
        original=self.fixture.review;captured={}
        def configured(*args,**kwargs):
            candidate,result,owner=original(*args,**kwargs)
            owner.config['routing']['direct_apply_auto_revision']=True
            return candidate,result,owner
        def before_apply(service,draft_id,draft_hash,**kwargs):
            captured.update(repo=service.repository,draft_id=draft_id,draft_hash=draft_hash,kwargs=kwargs)
            raise Stopped()
        def revise(service,payload):
            if not source_only:
                return execute_auto_revision(service,payload)
            service.config['ontology_guard']={'enabled':False}
            captured.update(service=service,payload=payload)
            with patch('review_agent.admission.load_release',side_effect=AssertionError('ontology loaded')), \
                 patch.object(service.orchestrator.ontology_guard,'check',side_effect=AssertionError('ontology checked')):
                return execute_auto_revision(service,payload)

        with patch.object(self.fixture,'review',side_effect=configured),patch.object(RevisionService,'apply',before_apply), \
             patch('review_agent.auto_revision.execute_auto_revision',side_effect=revise), \
             patch.object(RevisionService,'review',side_effect=AssertionError('unexpected preliminary committee')):
            with self.assertRaises(Stopped):self.fixture.test_automatic_draft_approval_apply_and_fresh_admission()
        return captured

    def test_source_only_revision_omits_formal_context_and_applies_without_loading_release(self):
        from review_agent.auto_revision import execute_auto_revision
        data=self.prepared(source_only=True)
        service,repo=data['service'],data['repo']
        payload=service.orchestrator.planner_client.calls[-1]
        self.assertTrue(payload['source_only'])
        self.assertNotIn('ontology_context',payload)
        self.assertNotIn('mapping_preflight',payload)
        self.assertNotIn('relation_id',payload['candidate']['triple'])
        changes=payload['output_schema']['$defs']['propose_revision']['properties']['changes']['properties']
        self.assertNotIn('relation_id',changes)
        draft=RevisionService(repo).draft(data['draft_id'])
        with patch('review_agent.admission.load_release',side_effect=AssertionError('ontology loaded')):
            result=execute_auto_revision(service,data['payload'])
        self.assertEqual(result['status'],'revision_applied')
        self.assertTrue(repo.get_candidate(draft['candidate_id'])['revision_provenance']['source_only'])
        job=repo.get_job(result['reaudit_job_id'])
        self.assertTrue(job['payload']['auto_recheck'])
        self.assertEqual(job['payload']['target_revision'],2)

    def test_pending_revision_is_not_admitted_and_stale_cas_cannot_apply(self):
        data=self.prepared();repo=data['repo'];service=RevisionService(repo)
        draft=service.draft(data['draft_id'])
        self.assertEqual(repo.get_candidate(draft['candidate_id'])['revision'],1)
        self.assertFalse(repo.current_admitted_contributions(draft['candidate_id'])['desired'])
        with repo.transaction(immediate=True) as c:
            c.execute('UPDATE candidates SET row_version=row_version+1 WHERE candidate_id=?',(draft['candidate_id'],))
        with self.assertRaises(ConflictError):service.apply(data['draft_id'],data['draft_hash'],**data['kwargs'])
        self.assertEqual(repo.get_candidate(draft['candidate_id'])['revision'],1)

    def test_inline_apply_has_no_extra_audit_job_and_recovers_an_undispatched_recheck(self):
        from review_agent.auto_revision import recover_auto_reviews

        data = self.prepared()
        repo = data["repo"]
        batch = repo.create_job("audit", {"run_id": "inline"})
        lease = repo.claim_job("batch", job_id=batch["job_id"])
        binding = {"job_id": lease["job_id"], "owner": "batch", "lease_token": lease["lease_token"]}
        receipt = RevisionService(repo).apply(data["draft_id"], data["draft_hash"], **data["kwargs"],
            inline_recheck_job_id=lease["job_id"], inline_batch_binding=binding)
        self.assertTrue(receipt["inline_requeued"])
        task = repo.auto_revision_task(receipt["parent_task_id"])
        self.assertEqual(task["recheck_task_id"], lease["job_id"])
        self.assertEqual(task["applied_revision"], task["base_revision"] + 1)
        self.assertEqual(recover_auto_reviews(repo, stale_seconds=0)["repaired_jobs"], [])
        with repo.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM jobs WHERE job_type='audit'").fetchone()[0], 1)
        repo.complete_job(lease["job_id"], {}, failed=True, owner="batch", lease_token=lease["lease_token"])
        recovered = recover_auto_reviews(repo, stale_seconds=0)["repaired_jobs"]
        self.assertEqual(len(recovered), 1)
        payload = repo.get_job(recovered[0])["payload"]
        self.assertTrue(payload["auto_recheck"])
        self.assertEqual(payload["target_revision"], task["applied_revision"])
        self.assertEqual(recover_auto_reviews(repo, stale_seconds=0)["repaired_jobs"], [])

    def test_direct_application_requires_frozen_authorization_and_exact_draft_binding(self):
        data=self.prepared();repo=data['repo'];service=RevisionService(repo)
        task=repo.auto_revision_task(data['kwargs']['parent_task_id'])
        payload=task['payload'];payload['context']['admission_policy']['direct_apply_auto_revision']=False
        with repo.transaction(immediate=True) as c:
            c.execute('UPDATE auto_revision_tasks SET payload_json=? WHERE task_id=?',(json.dumps(payload),task['task_id']))
        with self.assertRaises(ConflictError):service.apply(data['draft_id'],data['draft_hash'],**data['kwargs'])
        with self.assertRaises(ConflictError):service.apply(data['draft_id'],'tampered-hash',**data['kwargs'])
        self.assertEqual(repo.get_candidate(task['candidate_id'])['revision'],1)

    def test_planner_gets_bounded_evidence_and_complete_formal_mapping_definitions(self):
        from review_agent.auto_revision_context import draft_context
        from review_agent.admission import load_admission_artifacts
        data=self.prepared();repo=data['repo']
        task=repo.auto_revision_task(data['kwargs']['parent_task_id'])
        candidate=repo.get_revision(task['candidate_id'],task['base_revision'])
        _,document=load_admission_artifacts(repo,candidate)
        bundle,checked,payload,_=draft_context(repo,candidate,task,document)
        self.assertLessEqual(sum(len(e['quote']) for e in payload['evidence_bundle']['items']),3000)
        self.assertTrue(all(set(e)=={'evidence_id','section','quote'} for e in payload['evidence_bundle']['items']))
        self.assertEqual(payload['candidate']['triple'],candidate['triple'])
        self.assertIn('current_chunk',checked)
        self.assertTrue(checked['current_chunk']['complete'])
        relation=next(r for r in payload['ontology_context']['properties'] if r['id']=='R_old')
        self.assertTrue(relation['definition'])
        self.assertEqual(relation['domain'],['C'])
        self.assertEqual(relation['range'],['C'])
        self.assertTrue(all(e['anchor_valid'] for e in bundle['items']))

    def test_partial_chunk_never_authorizes_not_stated(self):
        from review_agent.auto_revision_context import checked_current_scope
        from review_agent.expression_revision import validate_revision_action
        data=self.prepared();draft=RevisionService(data['repo']).draft(data['draft_id'])
        candidate=draft['before']
        partial=checked_current_scope(candidate,{'by_chunk_id':{candidate['source_chunk_id']:{'content':'x'*4001}}})
        self.assertEqual(partial,{})
        action={'action':'propose_revision','target_issue':'condition','rationale_summary':'test scoped absence',
            'arguments':{'changes':draft['changes'],'evidence_ids':draft['evidence_ids'],'reason':'test scope',
                'field_evidence':draft['field_evidence'],'field_notes':draft['qualifier_verification']['field_notes'],
                'reviewed_scopes':draft['qualifier_verification']['reviewed_scopes']}}
        with self.assertRaisesRegex(ValueError,'inspected scope'):
            validate_revision_action(action,candidate,draft['evidence_bundle'],checked_scopes=tuple(partial))


if __name__=='__main__':unittest.main()
