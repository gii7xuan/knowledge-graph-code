import json
import unittest
from review_agent.reset_review_results import reset_stopped_shadow_results
from tests import test_field_spec as fixtures


class ResetReviewResultsTests(unittest.TestCase):
    def test_removes_old_judgments_keeps_sources_and_unknown_billing_fences(self):
        fixture=fixtures.FieldSpecIntegrationTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        candidate,_,owner,audit,_=fixture.run_case(frequency=False)
        repo=owner.repository
        repo.create_run({'run_id':'reset-only','mode':'shadow'})
        with repo.transaction(immediate=True) as connection:
            connection.execute('UPDATE candidates SET run_id=? WHERE candidate_id=?',('reset-only',candidate['candidate_id']))
        # The legacy fixture writes a manual decision even in shadow mode;
        # assert the guard, then remove that synthetic decision to model the
        # production tiered shadow round (which has no authoritative decisions).
        with self.assertRaisesRegex(ValueError,'authoritative'):
            reset_stopped_shadow_results(repo,['reset-only'])
        with repo.transaction(immediate=True) as connection:
            connection.execute('DELETE FROM import_outbox WHERE candidate_id=?',(candidate['candidate_id'],))
            connection.execute('DELETE FROM decisions WHERE candidate_id=?',(candidate['candidate_id'],))
            connection.execute('UPDATE candidates SET latest_decision_id=NULL WHERE candidate_id=?',(candidate['candidate_id'],))
        repo.create_run({'run_id':'unrelated','mode':'shadow'})
        repo.add_candidate({'candidate_id':'other','run_id':'unrelated','revision':1,'document_id':'other',
            'document_version':'v','ontology_version':'o','source_chunk_id':'s','triple':{'head':'a','surface_relation':'b','tail':'c'}})
        repo.start_audit('other',1,{'audit_id':'keep-this','mode':'shadow'})
        with repo.transaction(immediate=True) as connection:
            attempt=connection.execute("SELECT attempt_id,request_key FROM request_attempts WHERE json_extract(metadata_json,'$.binding.audit_id')=? LIMIT 1",(audit['audit_id'],)).fetchone()
            connection.execute("UPDATE request_attempts SET state='unknown' WHERE attempt_id=?",(attempt['attempt_id'],))
            connection.execute("UPDATE validation_requests SET status='unknown' WHERE request_key=?",(attempt['request_key'],))
            cost_before=[tuple(row) for row in connection.execute('SELECT * FROM case_cost_events')]
        source=repo.get_revision(candidate['candidate_id'])
        result=reset_stopped_shadow_results(repo,['reset-only'])
        self.assertGreaterEqual(result['deleted_rows']['audit_runs'],1)
        self.assertEqual(result['preserved_unresolved_fences'],1)
        self.assertEqual(repo.get_revision(candidate['candidate_id']),source)
        self.assertEqual(repo.get_audit('other','keep-this')['status'],'running')
        with repo.connect() as connection:
            self.assertEqual([tuple(row) for row in connection.execute('SELECT * FROM case_cost_events')],cost_before)
            old=connection.execute('SELECT * FROM request_attempts WHERE attempt_id=?',(attempt['attempt_id'],)).fetchone()
            self.assertEqual(old['state'],'unknown')
            self.assertNotIn('proposal',json.loads(old['metadata_json']))
            self.assertNotIn('raw_response',json.loads(old['result_json']))
            self.assertNotIn('verdict',json.loads(old['result_json']))
            self.assertIsNotNone(connection.execute('SELECT 1 FROM validation_request_families WHERE request_key=?',(attempt['request_key'],)).fetchone())
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM shadow_audit_observations WHERE candidate_id=?',(candidate['candidate_id'],)).fetchone()[0],0)


if __name__=='__main__':unittest.main()
