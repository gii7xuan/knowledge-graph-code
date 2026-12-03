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


if __name__=='__main__':unittest.main()
