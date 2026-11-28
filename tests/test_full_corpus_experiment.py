import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from document.hierarchy_index import build_document_index, persist_document_index, split_markdown_text
from evaluation import full_corpus_experiment as pipeline
from review_agent.llm_clients import LLMResponse


class FullCorpusTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / 'outputs' / ('full-corpus-test-' + uuid4().hex)
        (self.root / 'outputs').mkdir(parents=True)
        (self.root / 'mdfiles').mkdir()
        self.addCleanup(shutil.rmtree, self.root)

    def test_bootstrap_release_triple_intake_and_agent_stage_are_connected_offline(self):
        source = self.root / 'mdfiles/active.md'
        source.write_bytes('# 来源\n队列是指当前来源定义的一类结构。\n'.encode('utf-8'))
        index = build_document_index(split_markdown_text(source.read_text(encoding='utf-8'), 'active', 600, 80))
        prepared = self.root / 'prepared'
        prepared.mkdir()
        persist_document_index(index, prepared / 'source_index.json')
        scopes = [{'source_chunk_id': c['chunk_id'], 'core_start': c['core_start'], 'core_end': c['core_end']} for c in index['chunks']]
        manifest = {'merged_path': str(source), 'merged_sha256': index['document_version'], 'source_index_hash': index['index_content_hash'], 'selected_scopes': len(scopes), 'domain': 'fixture'}
        pipeline.write(prepared / 'source_manifest.json', manifest)
        pipeline.write(prepared / 'scope_manifest.json', scopes)
        pipeline.write(self.root / 'config/active_corpus.json', {'source_manifest': str(prepared / 'source_manifest.json'), 'model_input': str(source)})
        calls = []
        class FakeClient:
            def __init__(self, model, family, url):
                self.model_id, self.model_family, self.base_url = model, family, url
            def complete_json(self, payload, **kwargs):
                calls.append((self.model_id, payload))
                if 'source_prompt' in payload:
                    prompt = payload['source_prompt'];chunk_id = prompt.split('chunk_id:', 1)[1].splitlines()[0].strip()
                    result = {k: [] for k in ['candidate_classes', 'candidate_object_properties', 'candidate_datatype_properties', 'candidate_constraints', 'ontology_mapping', 'uncertain_candidates']}
                    result['candidate_classes'] = [{'name': '队列', 'normalized_name': '队列', 'parent_candidate': None,
                        'definition_candidate': '队列是指当前来源定义的一类结构。', 'status': 'new_candidate', 'matched_existing_class': None,
                        'evidence': [{'chunk_id': chunk_id, 'text': '队列是指当前来源定义的一类结构。'}], 'confidence': 0.9, 'reason': 'explicit source'}]
                elif 'items' in payload:
                    result = {'items': [{'item_id': i['item_id'], 'verdict': 'approve', 'variant_index': 0, 'reason': 'explicit source'} for i in payload['items']]}
                else:
                    result = {'triplets': [{'head': '队列', 'surface_relation': '定义为', 'tail': '一类结构',
                        'evidence_quotes': ['队列是指当前来源定义的一类结构。']}], 'coverage_status': 'complete_for_supplied_scope'}
                return LLMResponse(json.dumps(result, ensure_ascii=False), input_tokens=1, output_tokens=1, returned_model_id=self.model_id, finish_reason='stop')
        clients = [FakeClient('Qwen', 'qwen', 'https://43.143.151.41:3000/v1'), FakeClient('Gemma', 'gemma', 'https://43.143.151.41:3000/v1'), FakeClient('deepseek-flash', 'deepseek', 'https://api.deepseek.com')]
        voters = [{'id': str(n), 'model_id': c.model_id, 'model_family': c.model_family, 'client': c} for n, c in enumerate(clients)]
        config = {'case_budget': {'llm_calls': 64}, 'budget': {}, 'planner': {}, 'consensus': {}, 'memory': {}}
        with patch.object(pipeline, 'ROOT', self.root), patch.object(pipeline, 'configuration', return_value=config), patch.object(pipeline, 'services', return_value=(voters, clients[0], clients[0], clients[0])), patch('review_agent.batch.versions_for', return_value={}), patch('review_agent.orchestrator.ReviewOrchestrator') as agent:
            agent.return_value.audit_candidate.return_value = {'status': 'needs_human'}
            output = self.root / 'outputs/run'
            pipeline.prepare(output, prepared / 'source_manifest.json')
            experiment = pipeline.Experiment(output)
            experiment.run()
            self.assertEqual(1, agent.return_value.audit_candidate.call_count)
        status = pipeline.read(output / 'status.json')
        self.assertEqual('processed_all_selected_scopes_and_candidates', status['status'])
        self.assertEqual(1, len([p for p in (output / 'releases').glob('release_*') if p.is_dir()]))
        self.assertEqual(1, status['candidate_count'])
        self.assertEqual(5, len(calls))  # one builder, three independent judges, one extraction
        self.assertFalse(status['accuracy_measured'])

    def test_sdk_adapter_keeps_response_identity_and_does_not_change_model(self):
        client = SimpleNamespace(model_id='expected', complete_json=lambda *a, **k: LLMResponse('{}', input_tokens=2, output_tokens=3, returned_model_id='actual', response_id='response', finish_reason='stop'))
        adapter = pipeline.SDKAdapter(client)
        response = adapter.create(model='expected', messages=[{'role': 'system', 'content': 's'}, {'role': 'user', 'content': '{}'}])
        self.assertEqual('actual', response.model)
        self.assertEqual(5, response.usage.total_tokens)
        with self.assertRaises(ValueError):
            adapter.create(model='other', messages=[])

    def test_review_client_stays_inside_the_shared_meter(self):
        from evaluation.full_corpus_budget import CorpusBudget
        from review_agent.llm_clients import OpenAICompatibleClient
        underlying = OpenAICompatibleClient(api_key='fixture', base_url='https://provider.test', model_id='offline', model_family='fixture')
        client = pipeline.InProcessCorpusClient(underlying)
        self.assertNotIsInstance(client, OpenAICompatibleClient)
        client.client_request_id = 'receipt'
        self.assertEqual('receipt', underlying.client_request_id)
        budget = CorpusBudget(self.root / 'meter', request_limit=2, token_limit=100000, allowed_destinations=['https://provider.test'])
        with patch.object(OpenAICompatibleClient, 'complete_json', return_value=LLMResponse('{}', input_tokens=2, output_tokens=3)) as provider:
            with budget.installed():
                client.complete_json({'candidate_id': 'case'})
                client.complete_json({'candidate_id': 'case'})
        self.assertEqual(1, provider.call_count)
        self.assertEqual(1, budget.snapshot()['provider_requests'])

    def test_locked_progress_does_not_stop_remaining_scopes_or_resend_saved_handoff(self):
        from evaluation.full_corpus_budget import digest
        experiment = pipeline.Experiment.__new__(pipeline.Experiment)
        experiment.directory = self.root / 'outputs/run'
        experiment.directory.mkdir()
        experiment.index = build_document_index(split_markdown_text('# A\nFirst definition.\n# B\nSecond definition.\n', 'fixture'))
        experiment.text = experiment.index['source_snapshot']['canonical_text']
        experiment.scopes = [{'source_chunk_id': c['chunk_id'], 'core_start': c['core_start'], 'core_end': c['core_end']} for c in experiment.index['chunks']]
        self.assertEqual(2, len(experiment.scopes))
        source = experiment.directory / 'source_manifest.json'
        pipeline.write(source, {'domain': 'fixture'})
        experiment.protocol = {'source_manifest': str(source)}
        experiment.builder = SimpleNamespace(model_id='offline')
        experiment.budget = SimpleNamespace(check=lambda: None, snapshot=lambda: {'provider_requests': 1})
        experiment.state = {'status': 'running', 'stage_status': {}}
        first = experiment.directory / 'ontology_sources' / (digest(experiment.scopes[0]) + '.json')
        pipeline.write(first, {'status': 'needs_human', 'automatic_resend': False})
        before = first.read_bytes()
        real_write = pipeline.write
        def locked_status(path, value):
            if Path(path) == experiment.directory / 'status.json':
                raise PermissionError('status held open by a reader')
            return real_write(path, value)
        with patch.object(pipeline, 'write', side_effect=locked_status), patch('ontologyBuild.ontology_candidate.extract_candidates_from_chunk', return_value={'candidate_classes': []}) as extract:
            experiment.construct_ontology()
        self.assertEqual(1, extract.call_count)
        self.assertEqual(before, first.read_bytes())
        self.assertEqual(2, experiment.state['completed_in_stage'])
        self.assertEqual(2, len(list((experiment.directory / 'ontology_sources').glob('*.json'))))
        snapshots = list((experiment.directory / 'progress_snapshots').glob('*.json'))
        self.assertTrue(snapshots)
        self.assertEqual(2, max(pipeline.read(p).get('completed_in_stage', 0) for p in snapshots))


if __name__ == '__main__':
    unittest.main()
