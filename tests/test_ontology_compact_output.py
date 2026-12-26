"""Compact extraction keeps evidence contracts and propagates through retries."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ontologyBuild.config import OntologyPipelineConfig, public_config
from ontologyBuild import ontology_candidate as candidate
from ontologyBuild import pipeline
from ontologyBuild.document_preprocessor import classify_chunk
from llm_runtime import fingerprint


class CompactOntologyTests(unittest.TestCase):
    def test_math_filter_uses_display_math_without_counting_inline_prose(self):
        formula = r'\frac{W}{W+1}' * 20
        for content, expected in (
            ('误差随参数变化 $' + formula + '$。', ('include', 'body')),
            (f'代入上式。\n\\begin{{align}}\n{formula}\n\\end{{align}}', ('exclude', 'math_derivation')),
            ('这个量用于衡量误差。\n$$' + formula + '$$', ('include', 'body')),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(classify_chunk({'content': content, 'breadcrumb_path': '推导'}), expected)

    def test_chunk_filters_use_heading_ancestry_and_keep_definitions(self):
        cases = [
            ('第3章 事务 > 3.5 课后习题 > 选择题', '选择正确的选项。', 'exercise_section'),
            ('Chapter > Bibliography > Textbooks', 'Publication details.', 'reference_or_index'),
            ('调度算法', '~~~python\n' + '    print("item")\n' * 8 + '~~~', 'code_listing'),
            ('调度算法 > 推导', '代入上式。\n$$' + r'\frac{n}{n+1}' * 12 + '$$', 'math_derivation'),
            ('调度算法 > 例题', '响应时间是指从提交请求到首次响应的时间。\n$$' + r'\frac{n}{n+1}' * 12 + '$$', 'body'),
            ('调度算法 > 示例代码', '轮转法是指按时间片依次调度。\n```py\n' + '    print("item")\n' * 8 + '```', 'body'),
        ]
        for title, text, reason in cases:
            with self.subTest(title=title, reason=reason):
                self.assertEqual(classify_chunk({'breadcrumb_path': title, 'content': text}),
                                 ('include' if reason == 'body' else 'exclude', reason))

    def test_default_prompt_requests_only_three_candidate_arrays(self):
        requests = []
        def create(**request):
            requests.append(request)
            return SimpleNamespace(choices=[SimpleNamespace(
                finish_reason='stop', message=SimpleNamespace(
                    content='{}'))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        result = candidate.extract_candidates_from_chunk(
            {'chunk_id': 'one', 'content': '操作系统管理进程。'}, llm_client=client,
            model='fixture', thinking_mode='disabled', stream_responses=False)
        self.assertEqual(result, candidate.empty_extraction_result())
        request = requests[0]
        self.assertEqual(request['extra_body']['thinking']['type'], 'disabled')
        prompt = request['messages'][1]['content']
        for section in ('classes', 'object_properties', 'datatype_properties'):
            self.assertIn(f'"{section}":', prompt)
        for removed in (*candidate.RESULT_FIELDS, 'confidence', 'reason', 'unit', 'example_value', 'chunk_id'):
            self.assertNotIn(f'"{removed}"', prompt)
            self.assertNotIn(removed, request['messages'][0]['content'])

    def test_hydration_uses_full_index_and_preserves_internal_format(self):
        from ontologyBuild.business_validate import validate_business_rules
        from ontologyBuild.ontology_candidate_schema import validate_candidate_data, validate_compact_format_data

        chunk = {'chunk_id': 'source', 'content': '进程由操作系统调度，进程编号为整数。线程执行任务。'}
        wire = {'classes': [{'name': '执行进程', 'evidence': ' 进程由操作系统调度 '},
                            {'name': '线程', 'evidence': ['线程执行任务', '', '线程执行任务']}],
                'object_properties': [{'name': '调度', 'evidence': ['进程由操作系统调度']}],
                'datatype_properties': [{'name': '进程编号', 'datatype': 'integer', 'evidence': '进程编号为整数'}]}
        full_context = {'class_list': [{'id': 'Process', 'label': '进程'}],
                        'object_property_list': [{'id': 'Schedule', 'label': '调度'}],
                        'datatype_property_list': [{'id': 'Pid', 'label': '进程编号'}],
                        'synonym_mapping': {'Process': ['执行进程']}}
        self.assertTrue(validate_compact_format_data(wire).valid)
        result = candidate.normalize_extraction_result(wire, chunk, {}, candidate.build_compact_ontology_indexes(full_context))
        process, thread = result['candidate_classes']
        self.assertEqual((process['status'], process['matched_existing_class']), ('existing', 'Process'))
        self.assertEqual((thread['status'], thread['matched_existing_class']), ('new_candidate', None))
        self.assertIsNone(thread['parent_candidate'])
        self.assertEqual(thread['evidence'], [{'chunk_id': 'source', 'text': '线程执行任务'}])
        dtype = result['candidate_datatype_properties'][0]
        self.assertEqual((dtype['range_datatype'], dtype['unit'], dtype['example_value']), ('integer', None, None))
        self.assertEqual(result['candidate_object_properties'][0]['matched_existing_property'], 'Schedule')
        self.assertEqual(set(result), set(candidate.RESULT_FIELDS))
        report = validate_business_rules(validate_candidate_data(result), {'source': chunk['content']}, {
            'classes': {'Process', '进程'}, 'object_properties': {'Schedule', '调度'},
            'datatype_properties': {'Pid', '进程编号'},
        })
        self.assertTrue(report.valid, report)

    def test_unexpected_model_field_requests_schema_repair(self):
        invalid = {'classes': [{'name': '进程', 'evidence': ['进程'], 'confidence': 0.9}]}
        with patch.object(candidate, '_complete_json_text', side_effect=[
            (json.dumps(invalid), 'stop'), ('{"classes":[]}', 'stop'),
        ]) as complete:
            result = candidate.extract_candidates_from_chunk({'chunk_id': 'a', 'content': '进程'},
                llm_client=object(), model='fixture', retry_count=2)
        self.assertEqual(result, candidate.empty_extraction_result())
        self.assertIn('$.classes[0].confidence', complete.call_args.kwargs['messages'][1]['content'])

    def test_split_retry_inherits_compact_contract(self):
        chunk = {'chunk_id': 'one', 'content': '操作系统管理进程。' * 40}
        wire = {'classes': [{'name': '进程', 'evidence': '操作系统管理进程。'}]}
        responses = [(json.dumps(wire), 'stop')] * 20
        with patch.object(candidate, '_complete_json_text', side_effect=[
                candidate.OutputTruncatedError('length'), *responses]) as complete, \
                patch.object(candidate, 'wait_before_retry'):
            result = candidate.extract_candidates_from_chunk(chunk, llm_client=object(), model='fixture',
                compact_output=True, adaptive_retry_chunk_size=180, stream_responses=False,
                full_ontology_indexes={'classes': {'进程': 'Process'}})
        self.assertGreater(complete.call_count, 1)
        for call in complete.call_args_list:
            self.assertIn('"classes":', call.kwargs['messages'][1]['content'])
        self.assertTrue(result['candidate_classes'])
        self.assertEqual({row['matched_existing_class'] for row in result['candidate_classes']}, {'Process'})

    def test_config_exposes_output_mode_without_credentials(self):
        config = OntologyPipelineConfig.from_env(environ={})
        self.assertTrue(config.compact_output)
        self.assertTrue(public_config(config)['compact_output'])
        self.assertFalse(OntologyPipelineConfig.from_env(environ={'ONTOLOGY_COMPACT_OUTPUT': 'false'}).compact_output)

    def test_checkpoint_reuse_does_not_count_as_fresh_throughput(self):
        chunks = [{'chunk_id': 'one', 'content': 'source'}]
        payload = candidate.empty_extraction_result()
        config = OntologyPipelineConfig(extraction_engine='mock', model='fixture')
        updates = []
        with patch.object(pipeline, 'JsonCheckpoint'), patch.object(pipeline, 'extract_candidates_from_chunk') as extract:
            def unexpected_context(_):
                self.fail('verified checkpoints must bypass per-chunk context construction')
            _, _, stats = pipeline.extract_with_llm(chunks, config=config, client=object(),
                context_builder=SimpleNamespace(for_chunk=unexpected_context), module_index={}, run_id='fixture',
                verified_successes={'one': {'payload': payload, 'payload_hash': fingerprint(payload)}},
                progress_callback=updates.append)
        extract.assert_not_called()
        self.assertEqual(stats['resumed_chunks'], 1)
        self.assertIsNone(updates[0]['estimated_remaining_seconds'])

if __name__ == '__main__':
    unittest.main()
