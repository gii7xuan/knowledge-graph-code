"""Only synthetic evidence and a local HTTP server; no external model calls."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from types import SimpleNamespace
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from review_agent import response_contract_v6_1 as contract
from review_agent.contracts import proposal_digest
from review_agent.llm_clients import OpenAICompatibleClient
from review_agent.output_structure import resolve_profile
from review_agent.repository import ReviewRepository
from review_agent.request_pool import RequestPool, pool_call
from review_agent.validator_contracts import versions_for
from review_agent.validators import judge_validator
from tests import test_validator_v6_dimensions as fixtures


class RequestPoolTests(unittest.TestCase):
    def setUp(self):
        self.folder=Path(__file__).resolve().parents[1]/'runs/_test_request_pool'/uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree,self.folder)
        self.fixture=fixtures.ValidatorV6DimensionTests('runTest');self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.raw=self.fixture.response()
        self.http_status=200
        self.requests=[]
        self.delay={}
        self.entered={}
        self.release=threading.Event()
        self.addCleanup(self.release.set)
        owner=self
        class Handler(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def handle(self):
                try:super().handle()
                except ConnectionResetError:pass  # Expected when a timed-out worker is killed.
            def log_message(self,*args):pass
            def do_POST(self):
                request=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                owner.requests.append((self.client_address,request))
                content=request['messages'][1]['content']
                for name,event in owner.entered.items():
                    if name in content:event.set()
                for name,delay in owner.delay.items():
                    if name in content:
                        owner.release.wait(delay)
                body=json.dumps({'id':'local_response','model':request['model'],
                    'choices':[{'index':0,'finish_reason':'stop','message':{'role':'assistant','content':json.dumps(owner.raw)}}],
                    'usage':{'prompt_tokens':11,'completion_tokens':7}}).encode()
                if owner.http_status==402:body=json.dumps({'error':{'message':'Insufficient Balance','type':'billing_error'}}).encode()
                try:
                    self.send_response(owner.http_status);self.send_header('Content-Type','application/json')
                    self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
                except (OSError,ConnectionError):pass
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)
        self.pool=RequestPool(max_workers=2)
        self.addCleanup(self.pool.close)
        self.repo=ReviewRepository(self.folder/'review.sqlite3');self.repo.initialize()
        self.repo.request_pool_endpoint=self.pool.endpoint
        self.client=OpenAICompatibleClient(api_key='synthetic-pool-key',
            base_url='http://127.0.0.1:'+str(self.server.server_port)+'/v1',model_id='local-model',model_family='local',
            timeout_seconds=15,thinking_mode='disabled')
        self.voter={'id':'a','model_id':'local-model','model_family':'local','client':self.client,
                    'http_timeout_seconds':15,'request_timeout_seconds':15}

    def proposal(self,name):
        p=deepcopy(self.fixture.proposal)
        p.update(versions_for({'validator_contract_version':contract.CONTRACT_VERSION}))
        p['candidate']['candidate_id']=name
        p['validator_generation']=[{'voter_id':'a','max_output_tokens':4096,
            'output_transport':resolve_profile(self.voter,{},contract.RESPONSE_SCHEMA)}]
        p['proposal_digest']=proposal_digest(p)
        return p

    def judge(self,name,timeout=12):
        return judge_validator(self.voter,self.proposal(name),repository=self.repo,per_call_timeout_seconds=timeout)

    def test_reuses_process_and_http_connection_without_leaking_pool_secret(self):
        # A one-slot pool makes connection reuse deterministic.
        self.pool.close();self.pool=RequestPool(max_workers=1)
        self.addCleanup(self.pool.close);self.repo.request_pool_endpoint=self.pool.endpoint
        first=self.judge('first');second=self.judge('second')
        self.assertEqual(first['response_status'],'ok',first)
        self.assertEqual(second['response_status'],'ok',second)
        a,b=first['transport_metrics'],second['transport_metrics']
        self.assertEqual(a['request_worker_pid'],b['request_worker_pid'])
        self.assertFalse(a['http_client_reused']);self.assertTrue(b['http_client_reused'])
        self.assertEqual(self.requests[0][0],self.requests[1][0])
        self.assertEqual(second['input_tokens'],11);self.assertEqual(second['output_tokens'],7)
        self.assertEqual(len(self.requests),2)
        database=self.repo.database_path.read_bytes()
        for secret in ('synthetic-pool-key',self.pool.endpoint['token']):self.assertNotIn(secret.encode(),database)
        for _,request in self.requests:self.assertEqual(request['thinking'],{'type':'disabled'})

    def test_timeout_terminates_only_assigned_worker_and_replacement_works(self):
        self.assertEqual(self.judge('warm-one')['response_status'],'ok')
        self.assertEqual(self.judge('warm-two')['response_status'],'ok')
        self.delay['slow-candidate']=10;self.entered['slow-candidate']=threading.Event()
        with ThreadPoolExecutor(max_workers=2) as executor:
            slow=executor.submit(self.judge,'slow-candidate',1.5)
            self.assertTrue(self.entered['slow-candidate'].wait(2))
            fast=executor.submit(self.judge,'fast-candidate',8)
            fast_vote=fast.result(timeout=12);slow_vote=slow.result(timeout=8)
        self.assertEqual(fast_vote['response_status'],'ok',fast_vote)
        self.assertEqual(slow_vote['response_status'],'timeout',slow_vote)
        self.assertTrue(slow_vote['retryable']);self.assertTrue(slow_vote['remote_outcome_unknown'])
        self.assertTrue(slow_vote['worker_terminated'])
        self.release.set()
        self.assertEqual(self.judge('replacement')['response_status'],'ok')

    def test_host_limit_is_shared_across_batch_request_pools(self):
        self.pool.close()
        limits = {'127.0.0.1:' + str(self.server.server_port): 1}
        self.pool = RequestPool(max_workers=2, max_in_flight_per_host=limits)
        other_pool = RequestPool(max_workers=2, max_in_flight_per_host=limits)
        self.addCleanup(self.pool.close)
        self.addCleanup(other_pool.close)
        self.repo.request_pool_endpoint = self.pool.endpoint
        other_repo = ReviewRepository(self.repo.database_path)
        other_repo.request_pool_endpoint = other_pool.endpoint
        self.delay['host-blocker'] = 10
        self.entered['host-blocker'] = threading.Event()
        self.entered['host-queued'] = threading.Event()
        with ThreadPoolExecutor(max_workers=2) as executor:
            blocking = executor.submit(self.judge, 'host-blocker')
            try:
                self.assertTrue(self.entered['host-blocker'].wait(8))
                queued = executor.submit(judge_validator, self.voter, self.proposal('host-queued'),
                                         repository=other_repo, per_call_timeout_seconds=12)
                self.assertFalse(self.entered['host-queued'].wait(.4))
            finally:
                self.release.set()
            self.assertEqual(blocking.result(timeout=8)['response_status'], 'ok')
            self.assertEqual(queued.result(timeout=10)['response_status'], 'ok')

    def test_grouped_review_dispatches_in_the_persistent_pool(self):
        from review_agent import batch_protocol
        from review_agent.request_execution import judge_typed
        from tests.test_batch_screening import vote
        self.raw = {"results": [vote("candidate_1")]}
        payload = {"sources": [{"source_id": "s1", "text": "A relates B."}],
                   "candidates": [{"candidate_id": "candidate_1", "source_id": "s1"}]}
        voter = {**self.voter, "model_identity": "local-model", "max_output_tokens": 800}
        proposal = {"batch_id": "test_batch", "input": payload,
                    "output_transport": resolve_profile(voter, {}, batch_protocol.RESPONSE_SCHEMA)}
        binding = {"batch_id": "test_batch", "voter_id": voter["id"],
                   **{k: voter[k] for k in ("model_id", "model_identity", "model_family")}}
        result = judge_typed(voter, proposal, self.repo, task_type=batch_protocol.TASK_TYPE,
            binding=binding, invoke=lambda _: self.fail("provider must run in the pool"),
            validate_cached=lambda _: [], prompt_hash=batch_protocol.PROMPT_HASH, timeout=12)
        self.assertEqual(result["response_status"], "ok", result)
        self.assertEqual(result["usable_results"], {"candidate_1": vote("candidate_1")})
        self.assertEqual(result["transport_metrics"]["request_execution_mode"], "persistent_pool_v1")

    def test_lost_dispatch_receipt_never_falls_back_to_second_send(self):
        self.pool.close();self.pool=RequestPool(max_workers=1)
        self.addCleanup(self.pool.close);self.repo.request_pool_endpoint=self.pool.endpoint
        self.assertEqual(self.judge('warm')['response_status'],'ok')
        self.requests.clear()
        from review_agent import request_pool
        original=request_pool.pool_call
        def lose_receipt(endpoint,operation,**kwargs):
            original(endpoint,operation,**kwargs)
            if operation=='submit':raise OSError('synthetic receipt lost')
        with patch.object(request_pool,'pool_call',side_effect=lose_receipt),patch('review_agent.request_execution.subprocess.Popen') as popen:
            vote=self.judge('lost-receipt')
        self.assertEqual(vote['error_code'],'DISPATCH_OUTCOME_UNKNOWN')
        self.assertTrue(vote['outcome_unknown']);self.assertFalse(vote['retryable']);self.assertEqual(popen.call_count,0)
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            row=self.repo.request_history(vote['request_key'])[0]
            if row['state']=='completed':break
            time.sleep(.05)
        self.assertEqual(row['state'],'completed',row['result'])
        self.assertEqual(len(self.requests),1)

    def test_request_settles_after_candidate_process_is_killed(self):
        self.delay['orphan-candidate']=10;self.entered['orphan-candidate']=threading.Event()
        p=self.proposal('orphan-candidate')
        data={'database':str(self.repo.database_path),'endpoint':self.pool.endpoint,
              'base_url':self.client.base_url,'proposal':p}
        script=('import json,sys; from tests.test_request_pool import isolated_caller; '
                'isolated_caller(json.load(sys.stdin))')
        process=subprocess.Popen([sys.executable,'-c',script],stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            process.stdin.write(json.dumps(data).encode());process.stdin.close()
            self.assertTrue(self.entered['orphan-candidate'].wait(8))
            process.kill();process.wait(timeout=3)
            self.release.set()
            from review_agent.request_cache import validation_request_key
            key=validation_request_key(self.voter,p)
            deadline=time.monotonic()+8
            while time.monotonic()<deadline:
                rows=self.repo.request_history(key)
                if rows and rows[0]['state']=='completed':break
                time.sleep(.05)
            self.assertTrue(rows);self.assertEqual(rows[0]['state'],'completed')
            self.assertEqual(len(self.requests),1)
        finally:
            if process.poll() is None:process.kill();process.wait(timeout=3)

    def test_queued_deadline_does_not_send_and_worker_can_recycle(self):
        self.pool.close();self.pool=RequestPool(max_workers=1,max_requests_per_worker=1)
        self.addCleanup(self.pool.close);self.repo.request_pool_endpoint=self.pool.endpoint
        first=self.judge('recycle-one');second=self.judge('recycle-two')
        self.assertEqual(first['response_status'],'ok',first);self.assertEqual(second['response_status'],'ok',second)
        self.assertNotEqual(first['transport_metrics']['request_worker_pid'],second['transport_metrics']['request_worker_pid'])
        self.delay['queue-blocker']=10;self.entered['queue-blocker']=threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            blocked=executor.submit(self.judge,'queue-blocker',10)
            self.assertTrue(self.entered['queue-blocker'].wait(6))
            queued=self.judge('queued-deadline',.25)
            self.release.set()
            self.assertEqual(blocked.result(timeout=5)['response_status'],'ok')
        self.assertEqual(queued['actual_calls'],0,queued)
        self.assertTrue(queued['not_sent']);self.assertTrue(queued['retryable'])
        self.assertEqual(len(self.requests),3)

    def test_loopback_authentication_and_bounds(self):
        with self.assertRaises(RuntimeError):pool_call({**self.pool.endpoint,'token':'wrong'},'stop',attempt_id='none')
        self.assertFalse(pool_call(self.pool.endpoint,'stop',attempt_id='unknown')['stopped'])
        with self.assertRaises(ValueError):pool_call({'address':['example.com',123],'token':'wrong'},'stop')

    def test_billing_pause_blocks_next_request_even_with_warm_pool(self):
        self.assertEqual(self.judge('warm-before-billing')['response_status'],'ok')
        self.http_status=402
        failed=self.judge('billing-error')
        self.assertTrue(failed['pause_job']);self.assertFalse(failed['retryable'])
        blocked=self.judge('after-billing')
        self.assertTrue(blocked['pause_job']);self.assertEqual(blocked['actual_calls'],0)
        self.assertEqual(len(self.requests),2)

    def test_shutdown_drains_active_request_and_cancels_unsent_queue(self):
        self.pool.close();self.pool=RequestPool(max_workers=1)
        self.addCleanup(self.pool.close);self.repo.request_pool_endpoint=self.pool.endpoint
        self.assertEqual(self.judge('warm-shutdown')['response_status'],'ok')
        self.delay['shutdown-active']=10;self.entered['shutdown-active']=threading.Event()
        with ThreadPoolExecutor(max_workers=2) as executor:
            active=executor.submit(self.judge,'shutdown-active',10)
            self.assertTrue(self.entered['shutdown-active'].wait(3))
            queued=executor.submit(self.judge,'shutdown-queued',10)
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                with self.pool._lock:count=len(self.pool._jobs)
                if count==2:break
                time.sleep(.01)
            self.assertEqual(count,2)
            self.pool.close()
            self.release.set()
            self.assertEqual(active.result(timeout=5)['response_status'],'ok')
            unsent=queued.result(timeout=5)
        self.assertEqual(unsent['actual_calls'],0,unsent);self.assertTrue(unsent['not_sent'])
        self.assertEqual(len(self.requests),2)

    def test_candidate_worker_receives_shared_pool_without_persisting_handle(self):
        from tests.test_review_execution import BatchExecutionTests
        from review_agent.batch import _candidate_worker
        fixture=BatchExecutionTests('runTest')
        fixture.tmp=SimpleNamespace(name=str(self.folder));fixture.repo=self.repo
        fixture.config={'mode':'shadow','validators':[{'id':'a','model_env':'TEST_REVIEW_MODEL',
            'family_env':'TEST_REVIEW_FAMILY','api_key_env':'TEST_REVIEW_KEY','base_url_env':'TEST_REVIEW_URL'}]}
        self.addCleanup(fixture.doCleanups)
        received=[]
        class Sender:
            def send(self,value):received.append(value)
            def close(self):pass
        with patch.dict('os.environ',{'TEST_REVIEW_MODEL':'test-model','TEST_REVIEW_FAMILY':'test-family',
                                     'TEST_REVIEW_KEY':'synthetic-candidate-key','TEST_REVIEW_URL':'http://127.0.0.1'}):
            config,requests=fixture.prepare_real_worker(200)
            payload={'database':str(self.repo.database_path),'run_id':'real','candidate_id':'real-candidate',
                'revision':1,'config':config,'audit_id':'pool_candidate_audit','memory_snapshot_id':0,
                'execution_id':'pool_integration','deadline_epoch':time.time()+25,
                'request_pool_endpoint':self.pool.endpoint}
            _candidate_worker(Sender(),payload)
        self.assertEqual(received[0]['status'],'completed',received)
        self.assertEqual(len(requests),1)
        audit=self.repo.get_audit('real-candidate','pool_candidate_audit')
        self.assertEqual(audit['votes'][0]['transport_metrics']['request_execution_mode'],'persistent_pool_v1')
        self.assertNotIn(self.pool.endpoint['token'],json.dumps(audit))


def isolated_caller(data):
    repository=ReviewRepository(data['database']);repository.request_pool_endpoint=data['endpoint']
    client=OpenAICompatibleClient(api_key='synthetic-pool-key',base_url=data['base_url'],
        model_id='local-model',model_family='local',timeout_seconds=15,thinking_mode='disabled')
    voter={'id':'a','model_id':'local-model','model_family':'local','client':client,
           'http_timeout_seconds':15,'request_timeout_seconds':15}
    judge_validator(voter,data['proposal'],repository=repository,per_call_timeout_seconds=12)


if __name__=='__main__':unittest.main()
