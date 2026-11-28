from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from evaluation.full_corpus_budget import CorpusBudget, CorpusBudgetStopped, OwnerNeedsHuman
from evaluation.full_corpus_experiment import read
from evaluation.run_power import keep_system_awake
from review_agent.llm_clients import LLMResponse


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(__file__).resolve().parents[1] / 'outputs' / ('availability-test-' + uuid4().hex)
        self.directory.mkdir()
        self.addCleanup(shutil.rmtree, self.directory)
        self.budget = CorpusBudget(self.directory, request_limit=20, token_limit=1000000,
                                   allowed_destinations=['https://provider.test/v1'])
        self.client = SimpleNamespace(base_url='https://provider.test/v1', model_id='offline')
        self.budget.configure_availability({'failure_threshold': 2, 'initial_backoff_seconds': 0,
            'max_backoff_seconds': 0, 'successful_probes_required': 2})

    def fail(self, payload):
        def send(*args, **kwargs):
            raise TimeoutError('no terminal response')
        with self.assertRaises(TimeoutError):
            self.budget.invoke(self.client, send, payload)

    def test_two_failures_gate_parallel_sources_until_two_metered_probes_pass(self):
        self.fail({'candidate_id': 'A'});self.fail({'candidate_id': 'B'})
        self.assertEqual('waiting_for_service', self.budget.availability.state(self.budget.availability.key(self.client))['status'])
        gate = threading.Barrier(3)
        calls, lock = [], threading.Lock()
        def send(client, payload, **kwargs):
            with lock:
                calls.append(payload.get('task_type') or payload['candidate_id'])
            return LLMResponse('{"ok":true}', input_tokens=1, output_tokens=1, finish_reason='stop')
        def run(cid):
            gate.wait(timeout=5)
            return self.budget.invoke(self.client, send, {'candidate_id': cid})
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(run, ['C', 'D', 'E']))
        self.assertEqual(['service_availability_probe', 'service_availability_probe'], calls[:2])
        self.assertEqual(2, calls.count('service_availability_probe'))
        self.assertEqual(7, self.budget.snapshot()['provider_requests'])
        self.assertEqual(['A', 'B'], self.budget.snapshot()['quarantined_owners'])
        with self.assertRaises(OwnerNeedsHuman):
            self.budget.invoke(self.client, send, {'candidate_id': 'A'})

    def test_failures_before_response_still_save_delivery_diagnostics(self):
        def send(*args, **kwargs):
            error = TimeoutError('no response object')
            error.transport_metrics = {'trace': [
                {'event': 'connection.connect_tcp.started', 'elapsed_ms': 0},
                {'event': 'connection.connect_tcp.failed', 'elapsed_ms': 21000}]}
            raise error
        with self.assertRaises(TimeoutError):
            self.budget.invoke(self.client, send, {'candidate_id': 'A'})
        files = list(self.directory.glob('*.error.json'))
        self.assertEqual(1, len(files))
        self.assertEqual('not_sent_before_headers', read(files[0])['delivery_proof'])
        self.assertEqual(2, len(read(files[0])['transport_metrics']['trace']))
        self.assertEqual(1, self.budget.snapshot()['unknown_result_requests'])

    def test_recovery_grant_is_not_applied_to_health_probes(self):
        self.fail({'candidate_id':'A'});self.fail({'candidate_id':'B'})
        with self.budget.connect() as c:identity=c.execute("SELECT id FROM requests WHERE owner='A'").fetchone()[0]
        self.budget.authorize_explicit_recovery('offline-grant',[identity],authorization='Explicit fixture approval')
        def send(*args,**kwargs):return LLMResponse('{"ok":true}',input_tokens=1,output_tokens=1,finish_reason='stop')
        with self.budget.explicit_recovery(identity,'offline-grant'):
            self.budget.invoke(self.client,send,{'candidate_id':'A'})
        self.assertEqual(5,self.budget.snapshot()['provider_requests'])
        with self.budget.connect() as c:
            self.assertEqual(2,c.execute("SELECT count(*) FROM requests WHERE stage='service_availability_probe'").fetchone()[0])
            self.assertEqual(1,c.execute('SELECT count(*) FROM request_recoveries').fetchone()[0])

    def test_service_probes_cannot_exceed_global_budget(self):
        self.fail({'candidate_id': 'A'});self.fail({'candidate_id': 'B'})
        self.budget.request_limit = 2  # local synthetic cap, no real-run settings mutation
        with self.assertRaises(CorpusBudgetStopped):
            self.budget.invoke(self.client, lambda *a, **k: self.fail('budget escaped'), {'candidate_id': 'C'})
        self.assertEqual(2, self.budget.snapshot()['provider_requests'])

    def test_run_awake_guard_restores_execution_state_even_on_error(self):
        with patch('ctypes.windll.kernel32.SetThreadExecutionState', return_value=1) as function:
            with self.assertRaises(RuntimeError):
                with keep_system_awake() as state:
                    self.assertTrue(state['system_sleep_inhibited'])
                    raise RuntimeError('synthetic failure')
        self.assertEqual([0x80000001, 0x80000000], [call.args[0] for call in function.call_args_list])


if __name__ == '__main__':
    unittest.main()
