"""Streaming, isolated malformed candidates, compact audit, and explicit legacy reuse."""
import json
import shutil
import ssl
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from document.hierarchy_index import split_markdown_text, build_document_index
from extract_triplets.pipeline_v4 import (completion_response, extract_candidates, extract_source_scope,
    source_scope, audit_record, compact_contract, ExtractionModelError)
from extract_triplets.candidate_contract import RESPONSE_SCHEMA
from review_agent.schema_validation import schema_errors
from llm_runtime import JsonCheckpoint
from tests.test_source_candidate_v4 import ONTOLOGY, raw_candidate


def valid(head='A', tail='B', quote='A relates B.'):
    result = raw_candidate(head, tail, quote)
    result.update(head_type_candidate='C', tail_type_candidate='C', relation_id_candidate='R',
        tail_kind='entity', schema_hint='matched_local_schema', semantic_context={
            'entity_mentions': {side: {'entity_surface': value, 'canonical_entity': value,
                'referent_scope': 'general'} for side, value in [('head', head), ('tail', tail)]},
            'relation_meaning': {'semantic_equivalence': 'equivalent', 'note': 'source predicate'},
            'qualifier_attachments': [], 'knowledge_scope': 'general'})
    return result


class Client:
    base_url = 'https://fixture.invalid/v1'
    def __init__(self, callback):
        self.chat = SimpleNamespace(completions=self)
        self.callback, self.calls = callback, []
    def create(self, **kwargs):
        self.calls.append(kwargs)
        payload = self.callback(json.loads(kwargs['messages'][1]['content']))
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop',
            message=SimpleNamespace(content=json.dumps(payload)))], usage=None, model='fixture', id='fixture')


class SpeedupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / 'runs' / ('speedup-test-' + uuid4().hex)
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root)

    def index(self, text='A relates B.'):
        return build_document_index(split_markdown_text(text, 'fixture', 1200, 0))

    def test_real_stream_collects_terminal_usage_and_closes(self):
        class Stream:
            closed = False
            def __iter__(self):
                for content, finish in [('first', None), ('second', 'length')]:
                    yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content), finish_reason=finish)],
                        usage=None, model='fixture', id='response')
                yield SimpleNamespace(choices=[], usage=SimpleNamespace(total_tokens=42), model='fixture', id='response')
            def close(self): self.closed = True
        stream = Stream()
        requests = []
        def create(**kwargs): requests.append(kwargs); return stream
        client = SimpleNamespace(supports_streaming=True, chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        response = completion_response(client, model='fixture', extra_body={'chat_template_kwargs': {'enable_thinking': False}})
        self.assertEqual(response.choices[0].message.content, 'firstsecond')
        self.assertEqual(response.choices[0].finish_reason, 'length')
        self.assertEqual(response.usage.total_tokens, 42)
        self.assertTrue(stream.closed)
        self.assertTrue(requests[0]['stream'])
        self.assertFalse(requests[0]['extra_body']['chat_template_kwargs']['enable_thinking'])

    def test_non_stream_client_and_explicit_disable(self):
        client = Client(lambda _: {'triplets': [], 'coverage_status': 'complete_for_supplied_scope'})
        response = completion_response(client, stream_responses=False, messages=[{}, {'content': '{}'}])
        self.assertNotIn('stream', client.calls[0])
        self.assertEqual(response.choices[0].finish_reason, 'stop')

    def test_continuation_keeps_overlapping_candidates_without_dispatching_coverage_twice(self):
        source = 'A relates B. C relates D.'
        index = self.index(source)
        chunk = index['chunks'][0]
        root = source_scope(index, chunk)
        overlap = source_scope(index, chunk, source.index('C'), chunk['core_end'])
        checkpoint = JsonCheckpoint(self.root / 'resume_cache')

        def saved(key, scope, triplet):
            checkpoint.put(key, {'coverage_status': 'complete_for_supplied_scope', 'prompt_hash': 'fixture',
                'attempts': [{'scope': scope, 'finish_reason': 'stop'}], 'triplets': [triplet]})
            path = checkpoint.directory / f'{key}.json'
            record = json.loads(path.read_text(encoding='utf-8'))
            return {'scope': scope, 'checkpoint_file': str(path), 'payload_hash': record['payload_hash']}

        main = saved('root', root, valid())
        extra = saved('overlap', overlap, valid('C', 'D', 'C relates D.'))
        binding = dict.fromkeys(('ontology_release_id', 'ontology_version', 'profile_hash'), 'fixture')
        receipt = self.root / 'resume.json'
        receipt.write_text(json.dumps({**binding, 'source_index_hash': index['index_content_hash'],
            'source_run_id': 'previous', 'entries': [main], 'overlapping_entries': [extra]}), encoding='utf-8')
        client = Client(lambda _: self.fail('retained scope must not send a model request'))
        result = extract_candidates(index, ONTOLOGY, binding, llm_client=client, model='fixture', run_id='fixture',
            settings={'retry_scopes': [root], 'retained_successes_path': receipt})
        self.assertEqual(result['status'], 'completed_for_selected_policy')
        self.assertEqual(result['source_scope_count'], 1)
        self.assertEqual(len(result['retained_overlaps']), 1)
        self.assertEqual(len(result['candidates']), 2)
        self.assertFalse(client.calls)

    def test_workbench_certificate_failure_stops_before_retrying_other_scopes(self):
        def fail(_):
            try:
                raise ssl.SSLCertVerificationError('fixture certificate error')
            except ssl.SSLCertVerificationError as exc:
                raise ConnectionError('fixture connection failure') from exc

        client = Client(fail)
        events = []
        index = self.index('A relates B. ' * 280)
        with self.assertRaises(ExtractionModelError) as raised:
            extract_candidates(index, ONTOLOGY, {}, llm_client=client, model='fixture', run_id='fixture',
                settings={'max_workers': 1, 'fail_fast_model_errors': True,
                          'on_attempt': lambda name, record: events.append(audit_record(name, record))})
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(raised.exception.failure['reason_code'], 'MODEL_TLS_CERTIFICATE')
        self.assertEqual(events[-1]['reason_code'], 'MODEL_TLS_CERTIFICATE')

    def test_stream_without_terminal_completion_is_closed_and_rejected(self):
        class Stream:
            closed = False
            def __iter__(self):
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content='{"triplets":'), finish_reason=None)])
            def close(self): self.closed = True
        stream = Stream()
        client = SimpleNamespace(supports_streaming=True,
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: stream)))
        with self.assertRaises(ConnectionError):
            completion_response(client)
        self.assertTrue(stream.closed)

    def test_temporary_transport_failure_leaves_other_source_scopes_running(self):
        from httpx import RemoteProtocolError
        from unittest.mock import patch

        calls = 0
        class UpstreamError(RuntimeError):
            status_code = 502

        def respond(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RemoteProtocolError('incomplete response stream')
            if calls == 2:
                raise UpstreamError('upstream gateway failed')
            return {'triplets': [], 'coverage_status': 'complete_for_supplied_scope'}

        client = Client(respond)
        index = self.index('A relates B. ' * 280)
        with patch('extract_triplets.pipeline_v4.time.sleep'):
            result = extract_candidates(index, ONTOLOGY, {}, llm_client=client, model='fixture', run_id='fixture',
                settings={'max_workers': 1, 'fail_fast_model_errors': True})
        self.assertEqual(result['requests'][0]['status'], 'failed')
        self.assertEqual(len(result['requests'][0]['attempts']), 2)
        self.assertTrue(all(row['status'] == 'complete_for_supplied_scope' for row in result['requests'][1:]))
        self.assertEqual(len(result['requests']), len(index['chunks']))
        self.assertGreater(calls, 2)

    def test_four_valid_one_malformed_does_not_split_whole_scope(self):
        text = ' '.join('A%d relates B%d.' % (i, i) for i in range(5))
        rows = [valid('A%d' % i, 'B%d' % i, 'A%d relates B%d.' % (i, i)) for i in range(5)]
        rows[-1]['tail'] = 123
        client = Client(lambda _: {'triplets': rows, 'coverage_status': 'complete_for_supplied_scope'})
        result = extract_candidates(self.index(text), ONTOLOGY, {}, llm_client=client, model='fixture', run_id='fixture')
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(len(result['candidates']), 4)
        self.assertEqual(len(result['malformed_or_context_outputs']), 1)
        self.assertEqual(result['requests'][0]['malformed_candidate_count'], 1)
        self.assertNotIn('output_schema', json.loads(client.calls[0]['messages'][1]['content']))
        self.assertIn('semantic_context', client.calls[0]['messages'][0]['content'])

    def test_partial_with_usable_output_stays_explicitly_incomplete_without_split(self):
        client = Client(lambda _: {'triplets': [valid()], 'coverage_status': 'partial'})
        result = extract_candidates(self.index(), ONTOLOGY, {}, llm_client=client, model='fixture', run_id='fixture')
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(len(result['candidates']), 1)
        self.assertEqual(result['status'], 'incomplete')

    def test_default_all_malformed_split_is_bounded_at_one_level(self):
        client = Client(lambda _: {'triplets': [{'head': 'broken'}], 'coverage_status': 'complete_for_supplied_scope'})
        result = extract_candidates(self.index('A relates B. ' * 80), ONTOLOGY, {}, llm_client=client,
            model='fixture', run_id='fixture', settings={'min_scope_chars': 1})
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(max(r['depth'] for r in result['requests']), 1)

    def test_sparse_qualifiers_materialize_without_overwriting_explicit_uncertainty(self):
        from extract_triplets.candidate_contract import QUALIFIER_FIELDS, SPARSE_QUALIFIER_WIRE
        from review_agent.repository import ReviewRepository

        raw = []
        for head, tail, qualifiers in [('A', 'B', None), ('C', 'D', {'polarity': 'negative', 'condition': 'under load'}),
                                       ('E', 'F', {'polarity': 'unknown', 'modality': 'unknown'})]:
            item = valid(head, tail, f'{head} relates {tail}.')
            item.pop('qualifier_status')
            if qualifiers is None:
                item.pop('qualifiers')
            else:
                item['qualifiers'] = qualifiers
            raw.append(item)
        client = Client(lambda _: {'triplets': raw, 'coverage_status': 'complete_for_supplied_scope'})
        index = self.index('A relates B. C relates D. E relates F.')
        binding = dict.fromkeys(('ontology_release_id', 'ontology_version', 'profile_hash'), 'fixture')
        result = extract_candidates(index, ONTOLOGY, binding,
                                    llm_client=client, model='fixture', run_id='fixture')
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0]['max_tokens'], 8192)
        self.assertEqual(len(result['candidates']), 3)
        repo = ReviewRepository(self.root / 'review.sqlite3')
        repo.initialize()
        repo.register_v4_run({'run_id': 'fixture', 'source_index_hash': index['index_content_hash'],
                              'source_hash': index['document_version'], 'ontology_hash': binding['ontology_version']},
                             result['candidates'])
        for candidate, polarity in zip(result['candidates'], ('positive', 'negative', 'unknown')):
            item = repo.get_revision(candidate['candidate_id'], 1)
            self.assertEqual(item['extraction_qualifier_wire_version'], SPARSE_QUALIFIER_WIRE)
            triple = item['triple']
            self.assertEqual(set(triple['qualifiers']), set(QUALIFIER_FIELDS))
            self.assertEqual(set(triple['qualifier_status']), set(QUALIFIER_FIELDS))
            self.assertEqual(triple['qualifiers']['polarity'], polarity)
            self.assertEqual(triple['qualifier_status']['polarity'], 'unknown' if polarity == 'unknown' else 'extracted')
            self.assertEqual(triple['qualifier_status']['modality'], 'unknown' if polarity == 'unknown' else 'not_stated')
        self.assertEqual(result['candidates'][1]['triple']['qualifiers']['condition'], 'under load')

    def test_legacy_success_reuse_is_explicit_and_does_not_call_provider(self):
        index = self.index()
        scope = source_scope(index, index['chunks'][0])
        checkpoint = JsonCheckpoint(self.root / 'checkpoints')
        old = Client(lambda _: {'triplets': [valid()], 'coverage_status': 'complete_for_supplied_scope'})
        extract_source_scope(scope, index=index, ontology=ONTOLOGY, llm_client=old, model='fixture',
            settings={'_checkpoint': checkpoint, 'include_output_schema_in_prompt': True,
                      'checkpoint_namespace': 'old', 'max_tokens': 8192})
        new = Client(lambda _: self.fail('successful prior output should be reused'))
        result = extract_source_scope(scope, index=index, ontology=ONTOLOGY, llm_client=new, model='fixture',
            settings={'_checkpoint': checkpoint, 'checkpoint_namespace': 'new', 'reuse_legacy_successes': True,
                      'legacy_checkpoint_namespace': 'old', 'max_tokens': 8192,
                      'request_extra_body': {'chat_template_kwargs': {'enable_thinking': False}}})
        self.assertTrue(result['cached'])
        self.assertTrue(result['legacy_generation_reused'])
        self.assertEqual(new.calls, [])

    def test_slim_audit_keeps_hashes_errors_and_usage(self):
        original = {'request_payload': {'large': 'source'}, 'raw_response': 'response',
                    'scope': {}, 'request_hash': 'hash', 'status': 'failed', 'error': 'timeout', 'usage': {'total_tokens': 42}}
        slim = audit_record('finished', original)
        self.assertNotIn('request_payload', slim)
        self.assertNotIn('raw_response', slim)
        self.assertEqual(slim['raw_response_chars'], 8)
        self.assertEqual(slim['usage']['total_tokens'], 42)
        self.assertEqual(audit_record('finished', original, full_payload=True)['request_payload'], original['request_payload'])

    def test_compact_example_satisfies_the_actual_contract(self):
        text = compact_contract()
        example, _ = json.JSONDecoder().raw_decode(text[text.index('{'):])
        self.assertEqual(schema_errors(example, RESPONSE_SCHEMA), [])
        self.assertLess(len(text), len(json.dumps(RESPONSE_SCHEMA, ensure_ascii=False)) // 2)
        self.assertIn('不得使用time_scope或quantifier作为qualifier_kind', text)

if __name__ == '__main__':
    unittest.main()
