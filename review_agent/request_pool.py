"""Batch-owned request workers survive disposable candidate processes.

Only authenticated loopback JSON IPC is used. Credentials stay in memory and
anonymous worker pipes; pool handles must never enter proposals or audit rows.
Losing a dispatch acknowledgement is an unknown outcome, never a fallback send.
"""
from collections import Counter, OrderedDict
import hmac
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

MAX_MESSAGE_BYTES = 16 * 1024 * 1024
POOL_SUPPORTED_TASK_TYPES = frozenset({
    'triple_review',
    'auto_review_model_task',
    'candidate_revision_review',
    'candidate_dispute_review',
    'candidate_dispute_repair',
    'candidate_semantic_recheck_v1',
    'ontology_review',
    'ontology_competency_review',
    'ontology_vote_clarification',
    'ontology_coverage_assessment_v1',
    'ontology_definition_audit_v1',
    'planner_action',
    'candidate_batch_review_v1',
})

_capacity = threading.Condition()
_in_flight = Counter()


def _limits(values):
    result = {str(key).lower(): limit for key, limit in (values or {}).items()}
    if any(type(limit) is not int or limit < 1 for limit in result.values()):
        raise ValueError('request concurrency limits must be positive integers')
    return result


def _receive(connection):
    def exact(size):
        data=bytearray()
        while len(data)<size:
            part=connection.recv(size-len(data))
            if not part:raise EOFError('request pool connection closed')
            data.extend(part)
        return bytes(data)
    size=struct.unpack('!I',exact(4))[0]
    if size>MAX_MESSAGE_BYTES:raise ValueError('request pool message too large')
    value=json.loads(exact(size).decode('utf-8'))
    if not isinstance(value,dict):raise ValueError('request pool message must be an object')
    return value


def _send(connection,value):
    data=json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8')
    if len(data)>MAX_MESSAGE_BYTES:raise ValueError('request pool message too large')
    connection.sendall(struct.pack('!I',len(data))+data)


def pool_call(endpoint, operation, *, timeout=6, **values):
    host,port=endpoint['address']
    if host!='127.0.0.1':raise ValueError('request pool must use loopback')
    with socket.create_connection((host,port),timeout=timeout) as connection:
        connection.settimeout(timeout)
        _send(connection,{'token':endpoint['token'],'operation':operation,**values})
        result=_receive(connection)
    if not result.get('ok'):raise RuntimeError(result.get('error','request pool operation rejected'))
    return result


def _terminate(process):
    if process.poll() is None:
        process.terminate()
        try:process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)
    return process.poll() is not None


class _Worker:
    def __init__(self,max_requests):
        self.process=None
        self.responses=None
        self.requests=0
        self.max_requests=max_requests

    def start(self):
        if self.process is not None:return
        self.responses=queue.Queue()
        self.process=subprocess.Popen([sys.executable,'-m','review_agent.request_worker','--persistent'],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
            cwd=str(Path(__file__).resolve().parents[1]),env=os.environ.copy(),
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        process,responses=self.process,self.responses
        def read():
            try:
                for line in process.stdout:
                    responses.put(json.loads(line))
            except (ValueError,OSError):pass
            finally:responses.put(None)
        threading.Thread(target=read,daemon=True,name='request-pool-receipts').start()

    def close(self, *, terminate=False):
        process=self.process
        if process is None:return True
        if terminate:
            stopped=_terminate(process)
        else:
            try:process.stdin.close()
            except OSError:pass
            try:process.wait(timeout=1)
            except subprocess.TimeoutExpired:return self.close(terminate=True)
            stopped=True
        for stream in (process.stdin,process.stdout):
            try:stream.close()
            except OSError:pass
        self.process=None
        self.requests=0
        return stopped


class RequestPool:
    def __init__(self, max_workers=6, max_requests_per_worker=128, *,
                 max_in_flight_per_host=None, max_in_flight_per_slot=None):
        if not 1<=int(max_workers)<=32:raise ValueError('request pool size must be 1..32')
        if int(max_requests_per_worker)<1:raise ValueError('worker recycle limit must be positive')
        self._lock=threading.Lock()
        self._jobs={}
        self._retired=OrderedDict()
        self._closed=False
        self._host_limits = _limits(max_in_flight_per_host)
        self._slot_limits = _limits(max_in_flight_per_slot)
        self._available=queue.Queue()
        for _ in range(int(max_workers)):
            self._available.put(_Worker(int(max_requests_per_worker)))
        token=secrets.token_hex(32)
        pool=self
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(6)
                try:
                    message=_receive(self.request)
                    if not hmac.compare_digest(str(message.get('token','')),token):
                        _send(self.request,{'ok':False,'error':'unauthorized request pool client'})
                        return
                    if message['operation']=='submit':
                        pool.submit(message['descriptor'])
                        result={'ok':True}
                    elif message['operation']=='stop':
                        result={'ok':True,'stopped':pool.stop(message['attempt_id'])}
                    else:raise ValueError('unknown request pool operation')
                    _send(self.request,result)
                except (OSError,EOFError,ValueError,KeyError,TypeError,RuntimeError):
                    # Never include descriptors, tokens or credentials in errors.
                    try:_send(self.request,{'ok':False,'error':'request pool operation failed'})
                    except OSError:pass
        class Server(socketserver.ThreadingTCPServer):
            daemon_threads=True
            block_on_close=False
        self._server=Server(('127.0.0.1',0),Handler)
        self.endpoint={'address':list(self._server.server_address),'token':token}
        self._thread=threading.Thread(target=self._server.serve_forever,
                                      kwargs={'poll_interval':.05},daemon=True,name='review-request-pool')
        self._thread.start()

    def submit(self,descriptor):
        if descriptor['task_type'] not in POOL_SUPPORTED_TASK_TYPES:raise ValueError('unsupported task_type for request pool')
        from .repository import ReviewRepository
        attempt=ReviewRepository(descriptor['database']).request_attempt(descriptor['attempt_id'])
        if (not attempt or attempt['state']!='running' or attempt['owner_token']!=descriptor['owner']
                or attempt['request_key']!=descriptor['request_key']):
            raise ValueError('request pool owner mismatch')
        with self._lock:
            if self._closed:raise RuntimeError('request pool is draining')
            identity=descriptor['attempt_id']
            if identity in self._jobs or identity in self._retired:return
            job={'lock':threading.Lock(),'stop':threading.Event(),'worker':None,'dispatched':False,
                 'descriptor':descriptor}
            self._jobs[identity]=job
        threading.Thread(target=self._run,args=(descriptor,attempt,job),daemon=True,
                         name='request-pool-task').start()

    def stop(self,attempt_id):
        with self._lock:
            job=self._jobs.get(attempt_id)
            if job is None:return self._retired.get(attempt_id,False)
        with job['lock']:
            job['stop'].set()
            worker=job['worker']
            stopped=worker.close(terminate=True) if worker else True
            # Settle queued cancellation before acknowledging it, so the caller
            # cannot count a request that never reached a provider as one call.
            self._settle_failure(job['descriptor'],job,stopped=stopped,
                error_code='REQUEST_TIMEOUT_RETRYABLE' if stopped else 'HARD_REQUEST_TIMEOUT')
            return stopped

    def _settle_failure(self,descriptor,job,*,stopped,error_code):
        from .repository import ReviewRepository
        repository=ReviewRepository(descriptor['database'])
        attempt=repository.request_attempt(descriptor['attempt_id'])
        if attempt['state'] in {'completed','failed','not_sent'}:return
        not_sent=not job['dispatched']
        previous=attempt.get('result') or {}
        result={**previous,**attempt['metadata']['binding'],'response_status':'api_error' if not_sent else 'timeout',
            'verdict':None,'error_code':'REQUEST_NOT_SENT' if not_sent else error_code,
            'error':'request pool worker stopped or deadline expired',
            'retryable':bool(stopped),'outcome_unknown':not stopped,
            'remote_outcome_unknown':not not_sent,'worker_terminated':bool(stopped),
            'previous_timeout_classification':{key:previous.get(key) for key in ('error_code','outcome_unknown','retryable')}}
        if not_sent:result.update(not_sent=True,actual_calls=0)
        repository.finish_request_attempt(descriptor['attempt_id'],descriptor['owner'],result)

    def _run(self,descriptor,attempt,job):
        worker=None
        clean=False
        acquired = []
        try:
            host = urlsplit(descriptor['client']['base_url']).netloc.rsplit('@', 1)[-1].lower()
            slot = str(descriptor['voter']['id']).lower()
            rules = [(('host', host), self._host_limits.get(host, self._host_limits.get('default'))),
                     (('slot', host, slot), self._slot_limits.get(slot, self._slot_limits.get('default')))]
            rules = [(key, limit) for key, limit in rules if limit is not None]
            with _capacity:
                while rules and not job['stop'].is_set() and time.time() < attempt['deadline_at']:
                    if all(_in_flight[key] < limit for key, limit in rules):
                        acquired = [key for key, _ in rules]
                        _in_flight.update(acquired)
                        break
                    _capacity.wait(.05)
            while not job['stop'].is_set() and time.time()<attempt['deadline_at']:
                try:
                    worker=self._available.get(timeout=min(.05,max(.001,attempt['deadline_at']-time.time())))
                    break
                except queue.Empty:pass
            with job['lock']:
                if worker is None or job['stop'].is_set() or time.time()>=attempt['deadline_at']:
                    job['stop'].set()
                else:
                    job['worker']=worker
                    worker.start()
                    # Once dispatch begins, a broken pipe/receipt is not proof of
                    # zero provider execution. Never fall back to another worker.
                    job['dispatched']=True
                    process=worker.process
            if job['dispatched'] and not job['stop'].is_set():
                process.stdin.write(json.dumps(descriptor,ensure_ascii=False).encode('utf-8')+b'\n')
                process.stdin.flush()
            while worker is not None and not job['stop'].is_set() and time.time()<attempt['deadline_at']:
                try:receipt=worker.responses.get(timeout=.025)
                except queue.Empty:continue
                if receipt is not None and receipt.get('attempt_id')==descriptor['attempt_id']:
                    clean=True
                    worker.requests+=1
                break
            if not clean:
                with job['lock']:
                    job['stop'].set()
                    stopped=worker.close(terminate=True) if worker else True
                self._settle_failure(descriptor,job,stopped=stopped,
                                     error_code='REQUEST_TIMEOUT_RETRYABLE' if stopped else 'HARD_REQUEST_TIMEOUT')
        except Exception:
            with job['lock']:
                job['stop'].set()
                try:stopped=worker.close(terminate=True) if worker else True
                except (OSError,subprocess.TimeoutExpired):stopped=False
            try:self._settle_failure(descriptor,job,stopped=stopped,
                                     error_code='REQUEST_TIMEOUT_RETRYABLE' if stopped else 'HARD_REQUEST_TIMEOUT')
            except Exception:pass  # Settlement failure remains fenced in SQLite.
        finally:
            with _capacity:
                for key in acquired:
                    _in_flight[key] -= 1
                    if not _in_flight[key]:
                        del _in_flight[key]
                _capacity.notify_all()
            with job['lock']:
                with self._lock:
                    if worker is not None and (self._closed or worker.requests>=worker.max_requests):
                        worker.close()
                    job['worker']=None
                    stopped=worker is None or worker.process is None or clean
                    self._jobs.pop(descriptor['attempt_id'],None)
                    self._retired[descriptor['attempt_id']]=stopped
                    while len(self._retired)>1024:self._retired.popitem(last=False)
                    if worker is not None:self._available.put(worker)

    def close(self):
        """Drain in-flight work; settle undispatched submissions as not sent."""
        with self._lock:
            self._closed=True
            jobs=list(self._jobs.values())
        for job in jobs:
            with job['lock']:
                if not job['dispatched']:
                    job['stop'].set()
                    self._settle_failure(job['descriptor'],job,stopped=True,error_code='REQUEST_NOT_SENT')
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=1)
        while True:
            try:worker=self._available.get_nowait()
            except queue.Empty:break
            worker.close()
