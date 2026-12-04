import json
import time
import unittest
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from review_agent.auto_revision import draft_schema, draft_format_errors, model_task
from review_agent.llm_clients import MockLLMClient, LLMResponse
from review_agent.repository import ReviewRepository


class Budget:
    def __init__(self, limit=10):
        self.limit, self.calls, self.charged_tokens = limit, 0, 0
        self.deadline_epoch = time.time()+30

    def reserve_calls(self, count):
        if self.calls+count > self.limit:
            return False
        self.calls += count
        return True

    def refund_calls(self, count):
        self.calls -= count

    def remaining_seconds(self):
        return self.deadline_epoch-time.time()

    def tokens(self, attempt):
        self.charged_tokens += sum(attempt.get(k) or 0 for k in ('input_tokens', 'output_tokens'))


class DraftFormatTests(unittest.TestCase):
    def setUp(self):
        self.database = Path('runs/_test_auto_review') / (uuid4().hex+'.sqlite3')
        self.repo = ReviewRepository(self.database)
        self.repo.initialize()
        self.candidate = {'candidate_id':'format_candidate', 'revision':1,
                          'triple':{'tail':'40 Gbit/s的数据传输', 'tail_kind':'proposition'}}
        self.payload = {'candidate':self.candidate, 'output_schema':draft_schema()}
        changes = {'tail':'40 Gbit/s', 'tail_kind':'literal', 'datatype':'float', 'value':'40', 'unit':'Gbit/s'}
        self.action = {'action':'propose_revision', 'target_issue':'PROPOSITION_ENDPOINT_REQUIRES_REVISION',
            'rationale_summary':'Preserve the stated rate.', 'arguments':{'changes':changes,
            'evidence_ids':['ev_rate'], 'reason':'Source states the rate.',
            'field_evidence':{k:['ev_rate'] for k in changes},
            'field_notes':{k:'The source explicitly states this rate.' for k in changes}}}
        self.budget = Budget()

    def tearDown(self):
        for suffix in ('', '-wal', '-shm'):
            Path(str(self.database)+suffix).unlink(missing_ok=True)

    def run_task(self, values):
        self.client = MockLLMClient([v if isinstance(v, Exception) else
            LLMResponse(json.dumps(v), input_tokens=7, output_tokens=3) for v in values])
        return model_task(self.repo, self.client, self.candidate, 'draft1', 'revision_draft', self.payload, self.budget)

    def test_schema_accepts_field_grounding_and_rejects_invalid_enum(self):
        self.assertEqual(draft_format_errors(self.action, self.payload), [])
        bad = deepcopy(self.action)
        bad['arguments']['changes']['tail_kind'] = 'value'
        self.assertTrue(any('enum' in e for e in draft_format_errors(bad, self.payload)))

    def test_one_format_correction_keeps_receipts_feedback_and_cost(self):
        bad = deepcopy(self.action)
        bad['arguments']['changes']['tail_kind'] = 'value'
        result = self.run_task([bad, self.action])
        self.assertEqual(result['response_status'], 'ok', result)
        self.assertEqual(result['actual_calls'], 2)
        self.assertEqual(self.budget.calls, 2)
        self.assertEqual(self.budget.charged_tokens, 20)
        self.assertEqual(len(self.client.calls), 2)
        self.assertIn('original_response', self.client.calls[1]['format_correction'])
        self.assertEqual(result['attempts'][0]['response_status'], 'invalid_contract')
        self.assertEqual(len(self.repo.request_history(result['request_key'])), 2)

    def test_missing_grounding_is_correctable_once(self):
        bad = deepcopy(self.action)
        del bad['arguments']['field_notes']
        self.assertEqual(self.run_task([bad, self.action])['response_status'], 'ok')

    def test_second_invalid_response_stops(self):
        bad = deepcopy(self.action)
        bad['arguments']['changes']['tail_kind'] = 'value'
        result = self.run_task([bad, bad, self.action])
        self.assertEqual(result['response_status'], 'invalid_contract')
        self.assertEqual(len(self.client.calls), 2)

    def test_transport_error_is_never_format_retried(self):
        result = self.run_task([RuntimeError('HTTP 503 unavailable'), self.action])
        self.assertEqual(result['response_status'], 'api_error')
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.budget.calls, 1)

    def test_unknown_is_never_retried(self):
        result = self.run_task([TimeoutError('unknown completion'), self.action])
        self.assertTrue(result.get('outcome_unknown'))
        self.assertEqual(len(self.client.calls), 1)

    def test_correction_cannot_change_claim(self):
        bad = deepcopy(self.action)
        bad['arguments']['changes']['tail_kind'] = 'value'
        changed = deepcopy(self.action)
        changed['arguments']['changes']['value'] = '100'
        result = self.run_task([bad, changed])
        self.assertEqual(result['response_status'], 'invalid_contract')
        self.assertIn('substantive', result['error'])

    def test_one_remaining_call_does_not_dispatch_correction(self):
        self.budget = Budget(1)
        bad = deepcopy(self.action)
        bad['arguments']['changes']['tail_kind'] = 'value'
        self.run_task([bad, self.action])
        self.assertEqual(len(self.client.calls), 1)

    def test_truncated_draft_gets_one_larger_frozen_response_without_semantic_rewrite_feedback(self):
        from review_agent.auto_revision import model_task
        seen=[]
        class Client(MockLLMClient):
            def complete_json(inner,payload,**kwargs):
                seen.append(kwargs)
                return super(Client,inner).complete_json(payload,**kwargs)
        client=Client([LLMResponse('{"action":',input_tokens=7,output_tokens=3072,finish_reason='length'),
            LLMResponse(json.dumps(self.action),input_tokens=7,output_tokens=3)])
        result=model_task(self.repo,client,self.candidate,'draft1','revision_draft',self.payload,self.budget)
        self.assertEqual(result['response_status'],'ok',result)
        self.assertEqual([r['max_tokens'] for r in seen],[3072,6144])
        self.assertNotIn('format_correction',client.calls[1])
        self.assertEqual(self.budget.calls,2)

    def test_planner_timeout_is_configured_and_bounded_by_remaining_deadline(self):
        from unittest.mock import patch
        from review_agent.auto_revision import model_task
        self.budget.deadline_epoch=time.time()+180
        client=MockLLMClient(self.action)
        with patch('review_agent.request_execution.judge_typed',return_value={'response_status':'unavailable','actual_calls':0}) as judge:
            model_task(self.repo,client,self.candidate,'draft-timeout','revision_draft',self.payload,self.budget,timeout_seconds=120)
        self.assertEqual(judge.call_args.kwargs['timeout'],120)
        self.assertEqual(judge.call_args.args[0]['http_timeout_seconds'],120)
        self.assertEqual(self.budget.calls,0)


if __name__ == '__main__':
    unittest.main()
