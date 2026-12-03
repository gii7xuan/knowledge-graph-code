import json
from pathlib import Path
import shutil
import threading
import time
import unittest
from uuid import uuid4

from review_agent.repository import ReviewRepository
from review_agent.run_control import control_path,requested_drain,drain_before_new_candidate


class RunControlTests(unittest.TestCase):
    def setUp(self):
        self.folder=Path(__file__).resolve().parents[1]/'runs/_test_run_control'/uuid4().hex
        self.folder.mkdir(parents=True);self.addCleanup(shutil.rmtree,self.folder)
        self.repo=ReviewRepository(self.folder/'review.sqlite3');self.repo.initialize()
        self.payload={'run_id':'run','execution_id':'batch','config':{'mode':'shadow'},'deadline_epoch':time.time()+5}
        self.entry={'run_id':'run','action':'drain_for_mode_switch','source_mode':'shadow','target_mode':'active','control_id':'operator-1'}
        control_path(self.repo).write_text(json.dumps({'version':'review_run_control_v1','executions':{'batch':self.entry}}),encoding='utf-8')

    def test_control_only_matches_exact_execution_run_and_source_mode(self):
        self.assertEqual(requested_drain(self.repo,self.payload),self.entry)
        for change in ({'run_id':'other'},{'execution_id':'other'},{'config':{'mode':'active'}}):
            self.assertIsNone(requested_drain(self.repo,{**self.payload,**change}))

    def test_waits_for_old_audit_and_returns_pause_without_creating_new_audit(self):
        self.repo.create_run({'run_id':'run','mode':'shadow'})
        self.repo.add_candidate({'candidate_id':'c','run_id':'run','revision':1,'document_id':'doc',
            'document_version':'v','ontology_version':'o','source_chunk_id':'s','triple':{'head':'a','surface_relation':'r','tail':'b'}})
        self.repo.start_audit('c',1,{'audit_id':'old','mode':'shadow','execution_id':'batch'})
        def finish():
            time.sleep(.1)
            self.repo.finish_incomplete_audit('old','failed',{'reason_code':'SYNTHETIC_NO_MODEL'})
        thread=threading.Thread(target=finish);thread.start()
        started=time.monotonic()
        result=drain_before_new_candidate(self.repo,self.payload,quiet_seconds=.03,poll_seconds=.01)
        thread.join()
        self.assertGreaterEqual(time.monotonic()-started,.1)
        self.assertEqual(result['reason_code'],'OPERATOR_MODE_SWITCH_DRAINED')
        with self.repo.connect() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM audit_runs').fetchone()[0],1)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM request_attempts').fetchone()[0],0)


if __name__=='__main__':unittest.main()
