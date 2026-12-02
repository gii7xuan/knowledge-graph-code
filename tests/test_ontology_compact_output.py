"""Compact extraction keeps evidence contracts and propagates through retries."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ontologyBuild.config import OntologyPipelineConfig, public_config
from ontologyBuild import ontology_candidate as candidate
from ontologyBuild import pipeline
from llm_runtime import fingerprint


class CompactOntologyTests(unittest.TestCase):
    def test_compact_prompt_keeps_six_fields_and_disables_thinking(self):
        requests = []
        def create(**request):
            requests.append(request)
            return SimpleNamespace(choices=[SimpleNamespace(
                finish_reason='stop', message=SimpleNamespace(
                    content=json.dumps(candidate.empty_extraction_result())))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        result = candidate.extract_candidates_from_chunk(
            {'chunk_id': 'one', 'content': '操作系统管理进程。'}, llm_client=client,
            model='fixture', compact_output=True, thinking_mode='disabled', stream_responses=False)
        self.assertEqual(result, candidate.empty_extraction_result())
        request = requests[0]
        self.assertEqual(request['extra_body']['thinking']['type'], 'disabled')
        prompt = request['messages'][1]['content']
        self.assertIn('"ontology_mapping": [],', prompt)
        self.assertNotIn('"mapping_confidence":', prompt)
        self.assertNotIn('"why_uncertain":', prompt)
        self.assertIn('chunk_id: one', prompt)

    def test_split_retry_inherits_compact_contract(self):
        chunk = {'chunk_id': 'one', 'content': '操作系统管理进程。' * 40}
        responses = [(json.dumps(candidate.empty_extraction_result()), 'stop')] * 20
        with patch.object(candidate, '_complete_json_text', side_effect=[
                candidate.OutputTruncatedError('length'), *responses]) as complete, \
                patch.object(candidate, 'wait_before_retry'):
            candidate.extract_candidates_from_chunk(chunk, llm_client=object(), model='fixture',
                compact_output=True, adaptive_retry_chunk_size=180, stream_responses=False)
        self.assertGreater(complete.call_count, 1)
        for call in complete.call_args_list:
            self.assertIn('"ontology_mapping": [],', call.kwargs['messages'][1]['content'])

    def test_config_exposes_output_mode_without_credentials(self):
        config = OntologyPipelineConfig.from_env(environ={'ONTOLOGY_COMPACT_OUTPUT': 'true'})
        self.assertTrue(config.compact_output)
        self.assertTrue(public_config(config)['compact_output'])

    def test_checkpoint_reuse_does_not_count_as_fresh_throughput(self):
        chunks = [{'chunk_id': 'one', 'content': 'source'}]
        payload = candidate.empty_extraction_result()
        config = OntologyPipelineConfig(extraction_engine='mock', model='fixture')
        updates = []
        with patch.object(pipeline, 'JsonCheckpoint'), patch.object(pipeline, 'extract_candidates_from_chunk') as extract:
            _, _, stats = pipeline.extract_with_llm(chunks, config=config, client=object(),
                context_builder=SimpleNamespace(for_chunk=lambda _: {}), module_index={}, run_id='fixture',
                verified_successes={'one': {'payload': payload, 'payload_hash': fingerprint(payload)}},
                progress_callback=updates.append)
        extract.assert_not_called()
        self.assertEqual(stats['resumed_chunks'], 1)
        self.assertIsNone(updates[0]['estimated_remaining_seconds'])

if __name__ == '__main__':
    unittest.main()
