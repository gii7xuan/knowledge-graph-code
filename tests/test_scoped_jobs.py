from pathlib import Path
import shutil
import unittest
from uuid import uuid4
from review_agent.scoped_jobs import ScopedJobRepository


class ScopedJobTests(unittest.TestCase):
    def test_does_not_claim_other_run_or_mixed_candidate_job(self):
        folder=Path(__file__).resolve().parents[1]/'runs/_test_scoped_jobs'/uuid4().hex
        folder.mkdir(parents=True);self.addCleanup(shutil.rmtree,folder)
        repo=ScopedJobRepository(folder/'review.sqlite3',run_ids=['allowed']);repo.initialize()
        for run,candidate in [('other','o'),('allowed','a')]:
            repo.create_run({'run_id':run})
            repo.add_candidate({'candidate_id':candidate,'run_id':run,'revision':1,'document_id':run,
                'document_version':'v','ontology_version':'o','source_chunk_id':'s','triple':{'head':'a','surface_relation':'b','tail':'c'}})
        other=repo.create_job('audit',{'run_id':'other','candidate_ids':['o']})
        mixed=repo.create_job('audit',{'run_id':'allowed','candidate_ids':['a','o']})
        allowed=repo.create_job('audit',{'run_id':'allowed','candidate_ids':['a']})
        claim=repo.claim_job('test',job_types=['audit'])
        self.assertEqual(claim['job_id'],allowed['job_id'])
        self.assertEqual(repo.get_job(other['job_id'])['status'],'queued')
        self.assertEqual(repo.get_job(mixed['job_id'])['status'],'queued')

    def test_extension_requires_current_subscribers_entirely_in_scope(self):
        import json
        folder=Path(__file__).resolve().parents[1]/'runs/_test_scoped_jobs'/uuid4().hex
        folder.mkdir(parents=True);self.addCleanup(shutil.rmtree,folder)
        repo=ScopedJobRepository(folder/'review.sqlite3',run_ids=['allowed']);repo.initialize()
        for run in ('allowed','other'):
            repo.create_run({'run_id':run})
        for run,candidate in [('other','o'),('allowed','a'),('allowed','b')]:
            repo.add_candidate({'candidate_id':candidate,'run_id':run,'revision':1,'document_id':run,
                'document_version':'v','ontology_version':'o','source_chunk_id':'s',
                'triple':{'head':'a','surface_relation':'b','tail':'c'}})
        jobs={}
        for ext,subscribers in [('mixed',['b','o']),('stale',['b']),('empty',[]),('allowed',['a'])]:
            with repo.transaction(immediate=True) as conn:
                conn.execute('INSERT INTO ontology_extension_tasks '
                    '(extension_id,gap_key,base_release_id,base_ontology_version,base_profile_hash,status,task_json) '
                    'VALUES(?,?,?,?,?,?,?)',
                    (ext,ext,'base','o','p','proposed',json.dumps({'extension_id':ext})))
                for cid in subscribers:
                    conn.execute('INSERT INTO ontology_extension_subscriptions '
                        '(extension_id,candidate_id,revision,expected_row_version,source_proposal_digest) VALUES(?,?,1,1,?)',
                        (ext,cid,'digest'))
                    if ext!='stale':
                        conn.execute('UPDATE candidates SET pending_extension_id=? WHERE candidate_id=?',(ext,cid))
            jobs[ext]=repo.create_job('ontology_extension',{'extension_id':ext,'audit_id':ext})
        claimed=repo.claim_job('test',job_types=['ontology_extension'])
        self.assertEqual(claimed['job_id'],jobs['allowed']['job_id'])
        for ext in ('mixed','stale','empty'):
            self.assertEqual(repo.get_job(jobs[ext]['job_id'])['status'],'queued')


if __name__=='__main__':unittest.main()
