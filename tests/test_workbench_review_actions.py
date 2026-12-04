"""HTTP action tests against isolated SQLite/source/release artifacts."""
import json
import shutil
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import workbench_app as app
from review_agent.jobs import JobRunner
from review_agent.service import ReviewService
from tests.test_admission_graph_sync import AdmissionFixture


class WorkbenchReviewActions(unittest.TestCase):
    def setUp(self):
        self.folder=Path(__file__).resolve().parents[1]/'runs/_test_workbench_actions'/uuid4().hex
        self.f=AdmissionFixture(self.folder)
        self.addCleanup(shutil.rmtree,self.folder)
        self.c=self.f.candidate()
        self.service=ReviewService(self.f.repo,config={'mode':'shadow'})
        self.server=ThreadingHTTPServer(('127.0.0.1',0),app.WorkbenchHandler)
        self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        def stop():
            self.server.shutdown();self.server.server_close();self.thread.join(timeout=2)
        self.addCleanup(stop)
        self.service_patch=patch.object(app,'get_default_service',return_value=self.service)
        self.service_patch.start();self.addCleanup(self.service_patch.stop)

    def request(self,path,body=None):
        request=urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}'+path,
            data=json.dumps(body).encode('utf-8') if body is not None else None,
            headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(request,timeout=10) as response:
            return response.status,json.load(response)

    def test_http_batch_submission_runs_the_requested_job_before_old_backlog(self):
        executed=[]
        finished=threading.Event()
        def handle(payload):
            executed.append(payload['_job_id'])
            finished.set()
            return {'status':'completed','completed':1,'failed':0}
        runner=JobRunner(self.f.repo,handle,max_workers=1)
        runner._last_auto_recovery=time.monotonic()
        self.addCleanup(runner.shutdown)
        self.service.job_runner=runner
        older=self.f.repo.create_job('audit',{'run_id':'run','limit':1})
        status,created=self.request('/api/triplets/audit-jobs',{'run_id':'run'})
        self.assertEqual(status,202)
        self.assertNotEqual(created['job_id'],older['job_id'])
        self.assertTrue(finished.wait(5),'created task never reached its worker')
        self.assertEqual(executed[0],created['job_id'])
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            _,job=self.request('/api/triplets/audit-jobs/'+created['job_id'])
            if job['status']=='completed':break
            time.sleep(.02)
        self.assertEqual(job['status'],'completed',job)
        self.assertEqual(job['progress']['completed'],1)

    def test_http_human_acceptance_saves_a_decision_and_queues_graph_import(self):
        request=self.f.request(self.c['candidate_id'])
        request['decision']=request.pop('action')
        status,bundle=self.request('/api/triplets/candidates/'+self.c['candidate_id']+'/human-bundles',
            {**request,'spans':[{'quote':'A connects B.','role':'support','note':'The source states this relation explicitly.'}]})
        self.assertEqual(status,201)
        status,_=self.request('/api/triplets/decision',{**request,'human_bundle_id':bundle['bundle_id'],
            'annotation':{'valid_for_kg':1,'source_support':'supported'}})
        self.assertEqual(status,200)
        _,detail=self.request('/api/triplets/candidates/'+self.c['candidate_id']+'?include_review=1')
        self.assertEqual(detail['candidate']['human_status'],'accepted')
        self.assertEqual(detail['latest_decision']['decision'],'human_accept')
        with self.f.repo.connect() as conn:
            outbox=conn.execute("SELECT operation,status FROM import_outbox WHERE candidate_id=?",
                (self.c['candidate_id'],)).fetchall()
        self.assertEqual([(r['operation'],r['status']) for r in outbox],[('upsert','pending')])

    def test_http_batch_runs_real_spawned_worker_and_persists_three_local_model_votes(self):
        from tests.test_review_planner import valid_response
        calls=[]
        class ModelHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                request=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append(request['model'])
                payload=json.loads(request['messages'][-1]['content'])
                response={'id':'local_'+request['model'],'object':'chat.completion','created':1,
                    'model':request['model'],'choices':[{'index':0,'message':{'role':'assistant',
                    'content':json.dumps(valid_response(payload))},'finish_reason':'stop'}],
                    'usage':{'prompt_tokens':10,'completion_tokens':10,'total_tokens':20}}
                data=json.dumps(response).encode('utf-8')
                self.send_response(200);self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
            def log_message(self,*_):pass
        model_server=ThreadingHTTPServer(('127.0.0.1',0),ModelHandler)
        model_thread=threading.Thread(target=model_server.serve_forever,daemon=True);model_thread.start()
        def stop_model():
            model_server.shutdown();model_server.server_close();model_thread.join(timeout=2)
        self.addCleanup(stop_model)
        connections=self.folder/'local_models.json'
        connections.write_text(json.dumps({'models':[{'id':'local','api_key':'local_fixture_only',
            'base_url':f'http://127.0.0.1:{model_server.server_port}/v1'}]}),encoding='utf-8')
        self.service.config={'mode':'shadow','planner':{'enabled':False},
            'consensus':{'committee_size':3,'required_votes':3,'minimum_distinct_families':3,'max_rounds':1},
            'validators':[{'id':s,'model':s,'family':s,'connection_config':str(connections),
                'connection_model_id':'local','stream_responses':False,
                'request_timeout_seconds':10,'http_timeout_seconds':10} for s in 'abc'],
            'budget':{'total_timeout_seconds':45,'per_call_timeout_seconds':10,'max_parallel_candidates':1,
                'max_llm_calls_per_candidate':3,'max_retries_per_request':0}}
        runner=JobRunner(self.f.repo,self.service.execute_audit_job,max_workers=1)
        self.addCleanup(runner.shutdown);self.service.job_runner=runner
        status,created=self.request('/api/triplets/audit-jobs',{'run_id':'run'})
        self.assertEqual(status,202)
        deadline=time.monotonic()+50
        while time.monotonic()<deadline:
            _,job=self.request('/api/triplets/audit-jobs/'+created['job_id'])
            if job['status'] not in {'queued','running'}:break
            time.sleep(.1)
        self.assertEqual(job['status'],'completed',job)
        self.assertEqual(sorted(calls),list('abc'))
        audit=self.f.repo.get_audit(self.c['candidate_id'])
        self.assertEqual(audit['status'],'completed')
        self.assertEqual(len(audit['votes']),3)
        self.assertTrue(all(v['response_status']=='ok' for v in audit['votes']))

    def test_audit_endpoint_returns_exact_selection_used_by_evidence_ui(self):
        from review_agent.orchestrator import ReviewOrchestrator
        from review_agent.ontology_guard import OntologyGuard,load_snapshot
        from review_agent.llm_clients import MockLLMClient
        from tests.test_review_planner import valid_response
        voters=[{'id':seat,'model_id':seat,'model_family':seat,
                 'client':MockLLMClient(valid_response,model_id=seat,model_family=seat)} for seat in 'abc']
        config={'mode':'shadow','planner':{'enabled':False},'consensus':{'committee_size':3,
            'required_votes':3,'minimum_distinct_families':3,'max_rounds':1},
            'budget':{'max_llm_calls_per_candidate':3,'total_timeout_seconds':30}}
        result=ReviewOrchestrator(self.f.repo,OntologyGuard(load_snapshot(self.f.release.ontology)),
            voters,config=config).audit_candidate(self.c['candidate_id'],1,self.f.index)
        _,audit=self.request('/api/triplets/candidates/'+self.c['candidate_id']+'/audit')
        proposal=audit['rounds'][-1]
        self.assertEqual(audit['selection'],{'audit_id':result['audit_id'],'revision':1,
            'selected_round_id':proposal['round_id'],'selected_proposal_digest':proposal['proposal_digest'],
            'selected_evidence_hash':proposal['evidence_bundle']['evidence_hash']})
        current=self.f.repo.get_candidate(self.c['candidate_id'])
        eid=audit['evidence_bundle']['items'][0]['evidence_id']
        status,bundle=self.request('/api/triplets/candidates/'+self.c['candidate_id']+'/human-bundles',
            {**audit['selection'],'expected_row_version':current['row_version'],'evidence_ids':[eid],
             'evidence_assessments':[{'evidence_id':eid,'role':'support','note':'Explicit source statement.'}]})
        self.assertEqual(status,201)
        status,result=self.request('/api/triplets/decision',{'candidate_id':self.c['candidate_id'],
            'revision':1,'expected_row_version':current['row_version'],'audit_id':audit['audit_id'],
            'idempotency_key':uuid4().hex,'decision':'accept','reason_code':'HUMAN_ACCEPT',
            'human_bundle_id':bundle['bundle_id'],'annotation':{'valid_for_kg':1,'source_support':'supported'}})
        self.assertEqual(status,200)
        self.assertTrue(result['ok'])


if __name__=='__main__':unittest.main()
