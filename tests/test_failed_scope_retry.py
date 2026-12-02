"""Only selected failed source intervals may be sent during a recovery."""
import unittest
import httpx
from types import SimpleNamespace
from document.hierarchy_index import split_markdown_text, build_document_index
from extract_triplets.pipeline_v4 import extract_candidates, source_scope, completion_response
from tests.test_triplet_speedup import Client, valid, ONTOLOGY


class FailedScopeRetryTests(unittest.TestCase):
    def setUp(self):
        self.index = build_document_index(split_markdown_text('# First\nA relates B.\n# Second\nC relates D.\n', 'fixture', 1200, 0))

    def test_only_requested_failed_chunk_is_dispatched(self):
        chunk = self.index['chunks'][-1]
        scope = source_scope(self.index, chunk)
        client = Client(lambda _: {'triplets': [valid('C', 'D', 'C relates D.')],
                                  'coverage_status': 'complete_for_supplied_scope'})
        result = extract_candidates(self.index, ONTOLOGY, {}, llm_client=client, model='fixture', run_id='retry',
                                    settings={'retry_scopes': [scope]})
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result['source_scope_count'], 1)
        self.assertEqual(len(result['candidates']), 1)
        self.assertEqual(result['requests'][0]['scope'], scope)

    def test_overlap_is_rejected_before_api_dispatch(self):
        scope = source_scope(self.index, self.index['chunks'][-1])
        client = Client(lambda _: self.fail('must not dispatch'))
        with self.assertRaisesRegex(ValueError, 'overlap'):
            extract_candidates(self.index, ONTOLOGY, {}, llm_client=client, model='fixture', run_id='retry',
                               settings={'retry_scopes': [scope, scope]})
        self.assertEqual(client.calls, [])

    def test_outside_source_interval_is_rejected(self):
        scope = source_scope(self.index, self.index['chunks'][-1])
        scope['core_start'] = 0
        client = Client(lambda _: self.fail('must not dispatch'))
        with self.assertRaisesRegex(ValueError, 'ownership'):
            extract_candidates(self.index, ONTOLOGY, {}, llm_client=client, model='fixture', run_id='retry',
                               settings={'retry_scopes': [scope]})

    def test_connection_timeout_does_not_split_source(self):
        def unavailable(_):
            raise httpx.ConnectTimeout('connection timeout')
        client = Client(unavailable)
        scope = source_scope(self.index, self.index['chunks'][-1])
        result = extract_candidates(self.index, ONTOLOGY, {}, llm_client=client, model='fixture', run_id='retry',
            settings={'retry_scopes': [scope], 'request_attempts': 1, 'min_scope_chars': 1})
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(len(result['requests']), 1)
        self.assertEqual(result['status'], 'incomplete')

    def test_fresh_transport_is_closed_after_each_completion(self):
        made = []
        def factory():
            client = Client(lambda _: {'triplets': [], 'coverage_status': 'complete_for_supplied_scope'})
            client.closed = False
            client.close = lambda: setattr(client, 'closed', True)
            made.append(client)
            return client
        root = SimpleNamespace(_extraction_client_factory=factory)
        for _ in range(2):
            completion_response(root, stream_responses=False, messages=[{}, {'content': '{}'}])
        self.assertEqual(len(made), 2)
        self.assertTrue(all(c.closed for c in made))

    def test_known_truncated_parent_is_not_requested_again(self):
        scope = source_scope(self.index, self.index['chunks'][-1])
        client = Client(lambda _: {'triplets': [], 'coverage_status': 'complete_for_supplied_scope'})
        result = extract_candidates(self.index, ONTOLOGY, {}, llm_client=client, model='fixture', run_id='retry',
            settings={'retry_scopes': [scope], 'pre_split_scopes': [scope], 'max_split_depth': 1})
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(result['requests'][0]['reused_prior_truncation'])
        self.assertTrue(result['requests'][0]['recovered_by_subscopes'])
        self.assertEqual(result['status'], 'completed_for_selected_policy')

if __name__ == '__main__':
    unittest.main()
