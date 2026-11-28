from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from evaluation.full_corpus_budget import CorpusBudget, CorpusBudgetStopped, OwnerNeedsHuman, atomic_json
from review_agent.llm_clients import LLMResponse


class CorpusBudgetTests(unittest.TestCase):
    def test_scoped_agent_clients_keep_owner_in_provider_threads_and_restore_context(self):
        from evaluation.full_corpus_experiment import scoped_client
        budget=self.budget()
        client=SimpleNamespace(base_url=self.client.base_url,model_id='offline')
        def complete(payload,**kwargs):
            def respond(*args,**kw):
                if payload.get('fail'):raise TimeoutError('unknown scoped call')
                return LLMResponse('{}',input_tokens=2,output_tokens=1)
            return budget.invoke(client,respond,payload,**kwargs)
        client.complete_json=complete
        clients={key:scoped_client(client,budget,'agent_review',key) for key in ('A','B')}
        def run(key):
            try:clients[key].complete_json({'task_id':'draft_'+key,'fail':key=='A'})
            except TimeoutError:pass
            return budget.stage,budget.owner,getattr(budget._request_context,'explicit_owner',None)
        with ThreadPoolExecutor(max_workers=2) as pool:restored=list(pool.map(run,('A','B')))
        self.assertEqual(restored,[('preflight','preflight',None)]*2)
        with budget.connect() as c:rows=[tuple(r) for r in c.execute('select stage,owner,state from requests order by owner')]
        self.assertEqual(rows,[('agent_review','A','unknown'),('agent_review','B','completed')])
        self.assertEqual(budget.snapshot()['quarantined_owners'],['A'])
        clients['B'].complete_json({'identity':{'candidate_id':'B'},'planner':True})
        self.assertEqual(budget.snapshot()['provider_requests'],3)

    def test_service_probe_does_not_inherit_scoped_candidate_owner(self):
        budget=self.budget()
        with budget.request_scope('agent_review','A'):
            budget.stage,budget.owner='service_availability_probe','probe_fixture'
            budget._request_context.availability_probe=True
            try:budget.invoke(self.client,lambda *a,**kw:LLMResponse('{}',input_tokens=1,output_tokens=1),{'task_type':'service_availability_probe'})
            finally:budget._request_context.availability_probe=False
        with budget.connect() as c:row=c.execute('select stage,owner from requests').fetchone()
        self.assertEqual(tuple(row),('service_availability_probe','probe_fixture'))

    def test_gateway_timeout_is_unknown_and_legacy_planner_identity_is_fenced(self):
        budget=self.budget()
        class GatewayTimeout(RuntimeError):status_code=504
        def fail(*args,**kwargs):raise GatewayTimeout('HTTP 504')
        with self.assertRaises(GatewayTimeout):budget.invoke(self.client,fail,{'identity':{'candidate_id':'A'}})
        with budget.connect() as c:self.assertEqual(c.execute('select state from requests').fetchone()[0],'unknown')
        self.assertIn('A',budget.snapshot()['quarantined_owners'])
        # Even an older status classification cannot release the same owner.
        with budget.connect() as c:c.execute("update requests set state='failed_known'")
        self.assertEqual(budget.snapshot()['unknown_result_requests'],1)
        with budget.request_scope('agent_review','A'):
            with self.assertRaises(OwnerNeedsHuman):budget.invoke(self.client,fail,{'identity':{'candidate_id':'A'},'next':True})

    def setUp(self):
        self.folder = Path(__file__).resolve().parents[1] / 'outputs' / ('budget-test-' + uuid4().hex)
        self.folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.folder)
        self.client = SimpleNamespace(base_url='https://provider.test/v1', model_id='offline')

    def budget(self, requests=10):
        return CorpusBudget(self.folder, request_limit=requests, token_limit=1000000,
                            allowed_destinations=['https://provider.test/v1'])

    def test_success_is_charged_once_and_replayed_without_dispatch(self):
        budget = self.budget()
        calls = []
        def call(*args, **kwargs):
            calls.append(1)
            return LLMResponse('{"ok":true}', input_tokens=10, output_tokens=5)
        a = budget.invoke(self.client, call, {'candidate_id': 'A'})
        b = budget.invoke(self.client, call, {'candidate_id': 'A'})
        self.assertEqual(1, len(calls))
        self.assertFalse(a.cached)
        self.assertTrue(b.cached)
        self.assertEqual(15, budget.snapshot()['known_total_tokens'])
        self.assertEqual(1, budget.snapshot()['provider_requests'])

    def test_unknown_owner_is_handed_off_while_other_owners_continue(self):
        budget = self.budget()
        def fail(*args, **kwargs):
            raise TimeoutError('no terminal completion')
        with self.assertRaises(TimeoutError):
            budget.invoke(self.client, fail, {'candidate_id': 'A'})
        with self.assertRaises(OwnerNeedsHuman):
            budget.invoke(self.client, fail, {'candidate_id': 'A', 'next': True})
        response = budget.invoke(self.client, lambda *a, **k: LLMResponse('{}', input_tokens=2, output_tokens=3), {'candidate_id': 'B'})
        self.assertEqual('{}', response.content)
        self.assertEqual(['A'], budget.snapshot()['quarantined_owners'])
        self.assertGreater(budget.snapshot()['held_token_reservations'], 0)
        self.assertIsNone(budget.snapshot()['stop_reason'])

    def test_explicit_recovery_keeps_unknown_original_and_only_dispatches_once(self):
        budget=self.budget()
        def fail(*args,**kwargs):raise TimeoutError('uncertain original')
        with self.assertRaises(TimeoutError):budget.invoke(self.client,fail,{'candidate_id':'A'})
        with budget.connect() as c:identity=c.execute("SELECT id FROM requests WHERE state='unknown'").fetchone()[0]
        budget.authorize_explicit_recovery('user-grant',[identity],authorization='Explicit offline fixture approval')
        calls=[]
        def respond(*args,**kwargs):calls.append(1);return LLMResponse('{}',input_tokens=2,output_tokens=3)
        with budget.explicit_recovery(identity,'user-grant'):
            a=budget.invoke(self.client,respond,{'candidate_id':'A'})
            b=budget.invoke(self.client,respond,{'candidate_id':'A'})
        self.assertFalse(a.cached);self.assertTrue(b.cached);self.assertEqual(1,len(calls))
        self.assertEqual(2,budget.snapshot()['provider_requests']);self.assertEqual(1,budget.snapshot()['unknown_result_requests'])
        with budget.connect() as c:
            self.assertEqual('unknown',c.execute('SELECT state FROM requests WHERE id=?',(identity,)).fetchone()[0])
            self.assertEqual(1,c.execute('SELECT count(*) FROM request_recoveries').fetchone()[0])

    def test_explicit_recovery_rejects_changed_payload_and_retains_new_unknown(self):
        budget=self.budget()
        def fail(*args,**kwargs):raise TimeoutError('uncertain result')
        with self.assertRaises(TimeoutError):budget.invoke(self.client,fail,{'candidate_id':'A'})
        with budget.connect() as c:identity=c.execute('SELECT id FROM requests').fetchone()[0]
        budget.authorize_explicit_recovery('grant',[identity],authorization='Explicit offline fixture approval')
        with budget.explicit_recovery(identity,'grant'):
            with self.assertRaises(ValueError):budget.invoke(self.client,fail,{'candidate_id':'A','changed':True})
            with self.assertRaises(TimeoutError):budget.invoke(self.client,fail,{'candidate_id':'A'})
            with self.assertRaises(OwnerNeedsHuman):budget.invoke(self.client,fail,{'candidate_id':'A'})
        self.assertEqual(2,budget.snapshot()['provider_requests'])
        self.assertEqual(2,budget.snapshot()['unknown_result_requests'])

    def test_no_usage_is_not_reported_as_zero_or_resubmitted(self):
        budget = self.budget()
        budget.invoke(self.client, lambda *a, **k: LLMResponse('{}'), {'candidate_id': 'A'})
        state = budget.snapshot()
        self.assertEqual(1, state['unknown_usage_requests'])
        self.assertEqual(0, state['unknown_result_requests'])
        self.assertGreater(state['held_token_reservations'], 0)
        resumed = self.budget()
        self.assertTrue(resumed.invoke(self.client, lambda *a, **k: self.fail('replayed request was sent'), {'candidate_id': 'A'}).cached)

    def test_request_cap_reservations_are_atomic_under_parallel_votes(self):
        budget = self.budget(2)
        def run(n):
            try:
                budget.invoke(self.client, lambda *a, **k: LLMResponse('{}', input_tokens=1, output_tokens=1), {'candidate_id': str(n)})
                return 'sent'
            except CorpusBudgetStopped:
                return 'stopped'
        with ThreadPoolExecutor(3) as pool:
            result = list(pool.map(run, range(3)))
        self.assertEqual(2, result.count('sent'))
        self.assertEqual(2, budget.snapshot()['provider_requests'])

    def test_parallel_stages_keep_their_own_owner_and_quarantine(self):
        budget = self.budget()
        gate = threading.Barrier(2)
        def run(stage):
            budget.stage, budget.owner = stage, stage + '_owner'
            gate.wait(timeout=5)
            def respond(*args, **kwargs):
                if stage == 'construction':
                    raise TimeoutError('unknown construction result')
                return LLMResponse('{}', input_tokens=1, output_tokens=1)
            try:
                budget.invoke(self.client, respond, {'source': stage})
            except TimeoutError:
                pass
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(run, ['construction', 'extraction']))
        with budget.connect() as connection:
            rows = {r['stage']: (r['owner'], r['state']) for r in connection.execute('SELECT * FROM requests')}
        self.assertEqual(('construction_owner', 'unknown'), rows['construction'])
        self.assertEqual(('extraction_owner', 'completed'), rows['extraction'])
        self.assertEqual(['construction_owner'], budget.snapshot()['quarantined_owners'])
        self.assertEqual('preflight', budget.stage)

    def test_process_interruption_is_quarantined_on_resume(self):
        budget = self.budget()
        with budget.connect() as c:
            c.execute("INSERT INTO requests(id,fingerprint,stage,owner,model,destination,state,reserved_tokens,started) VALUES('orphan','fp','test','A','offline','https://provider.test/v1','running',100,0)")
        resumed = self.budget()
        self.assertEqual(['A'], resumed.snapshot()['quarantined_owners'])
        with self.assertRaises(OwnerNeedsHuman):
            resumed.invoke(self.client, lambda *a, **k: self.fail('orphan was resent'), {'candidate_id': 'A'})

    def test_unlisted_destination_never_dispatches(self):
        budget = self.budget()
        other = SimpleNamespace(base_url='https://elsewhere.test', model_id='offline')
        with self.assertRaises(CorpusBudgetStopped):
            budget.invoke(other, lambda *a, **k: self.fail('unlisted destination was contacted'), {})
        self.assertEqual(0, budget.snapshot()['provider_requests'])

    def test_transient_windows_lock_retries_without_changing_json_bytes(self):
        path = self.folder / 'status.json'
        expected = self.folder / 'expected.json'
        value = {'status': '运行', 'count': 77}
        import json
        expected.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        original, calls = Path.replace, []
        def flaky(temporary, destination):
            calls.append(str(temporary))
            if len(calls) < 3:
                raise PermissionError('synthetic Windows sharing violation')
            return original(temporary, destination)
        with patch.object(Path, 'replace', autospec=True, side_effect=flaky), patch('evaluation.full_corpus_budget.time.sleep'):
            atomic_json(path, value, attempts=3)
        self.assertEqual(3, len(calls))
        self.assertEqual(expected.read_bytes(), path.read_bytes())
        self.assertFalse(list(self.folder.glob('*.tmp')))

    def test_permanent_lock_keeps_previous_complete_snapshot(self):
        path = self.folder / 'status.json'
        path.write_bytes(b'{"old":true}')
        with patch.object(Path, 'replace', side_effect=PermissionError('locked')), patch('evaluation.full_corpus_budget.time.sleep'):
            with self.assertRaises(PermissionError):
                atomic_json(path, {'new': True}, attempts=2)
        self.assertEqual(b'{"old":true}', path.read_bytes())
        self.assertFalse(list(self.folder.glob('*.tmp')))


if __name__ == '__main__':
    unittest.main()
