import unittest

from ontologyBuild.auto_publish import auto_lint_and_enrich_ontology
from ontologyBuild.ontology_normalizer import export_formal_schema, merge_duplicate_candidates, normalize_candidate_data


class OntologyNormalizerDeduplicationTests(unittest.TestCase):
    def test_publication_counts_distinct_chunks_and_keeps_required_parents(self):
        def candidate(name, *chunks, **extra):
            return {'name': name, 'candidate_id': name, 'validation_status': 'passed',
                    'evidence': [{'chunk_id': chunk, 'text': name} for chunk in chunks], **extra}

        base = {'classes': {'Entity': {'label': '通用实体'}},
                'object_properties': {'rel': {'label': '关联', 'domain': ['Entity'], 'range': ['Entity']}}}
        normalized = normalize_candidate_data(base, {
            'candidate_classes': [
                candidate('索引结构', 'a', parent_candidate='数据结构'),
                candidate('索引结构', 'a', 'b'),
                candidate('数据结构', 'a', parent_candidate='存储结构'),
                candidate('存储结构', 'a', parent_candidate='Entity'),
                candidate('缓冲区', 'c', 'd'),
                candidate('图 1-2', 'a', 'b'),
            ],
            'candidate_object_properties': [
                candidate('包括', 'a', domain_candidate='Entity', range_candidate='索引结构'),
                candidate('含有', 'b', 'b', domain_candidate='Entity', range_candidate='索引结构'),
                candidate('导致', 'a', domain_candidate='Entity', range_candidate='Entity'),
            ],
            'candidate_datatype_properties': [
                candidate('数量', 'a', 'b', domain_candidate='Entity', range_datatype='integer'),
            ],
        }, {}, allow_new_concepts=True)
        schema, report = auto_lint_and_enrich_ontology(export_formal_schema(
            base, normalized['candidates'], pruning_options={'max_published_classes': 2, 'max_published_relations': 2},
        ))
        classes = {row['label']: row for row in schema['classes'].values()}
        self.assertEqual(set(classes), {'通用实体', '索引结构', '数据结构', '存储结构'})
        self.assertEqual(classes['索引结构']['support_chunk_ids'], ['a', 'b'])
        self.assertEqual(classes['索引结构']['support_count'], 3)
        self.assertEqual(classes['索引结构']['parents'], [classes['数据结构']['id']])
        self.assertEqual(classes['数据结构']['parents'], [classes['存储结构']['id']])
        relations = {row['label']: row for row in schema['object_properties'].values()}
        self.assertEqual(set(relations), {'关联', '包含'})
        self.assertEqual(relations['包含']['support_chunk_count'], 2)
        self.assertEqual(set(relations['包含']['aliases']), {'包括', '含有'})
        self.assertEqual([row['label'] for row in schema['concept_vocabulary'].values()], ['缓冲区'])
        reasons = report['candidate_export_stats']['excluded_by_reason']
        self.assertEqual(reasons, {'instance_like_excluded': 1, 'demoted_to_vocabulary_cap': 1,
                                   'pruned_low_support_relation': 1, 'pruned_relation_cap': 1})

    def test_empty_base_can_publish_low_frequency_terms_as_vocabulary(self):
        schema, report = auto_lint_and_enrich_ontology(export_formal_schema({}, {'candidate_classes': [
            {'name': '索引', 'validation_status': 'passed', 'evidence': [{'chunk_id': 'one'}]},
        ]}))
        self.assertEqual(set(schema['classes']), {'Thing'})
        self.assertEqual(report['quality_metrics']['vocabulary_concept_count'], 1)

    def test_object_properties_keep_distinct_domain_range_pairs(self):
        candidates = {
            "candidate_object_properties": [
                {"name": "包括", "domain_candidate": "火炮", "range_candidate": "身管"},
                {"name": "包括", "domain_candidate": "火炮", "range_candidate": "炮闩"},
                {"name": "包括", "domain_candidate": "火炮", "range_candidate": "身管"},
            ]
        }
        result = merge_duplicate_candidates(candidates)["candidate_object_properties"]
        self.assertEqual(len(result), 2)
        self.assertEqual(
            {(item["domain_candidate"], item["range_candidate"]) for item in result},
            {("火炮", "身管"), ("火炮", "炮闩")},
        )
        self.assertEqual(len(result[0]["merged_duplicates"]), 1)

    def test_datatype_properties_keep_the_same_name_for_different_domains(self):
        candidates = {
            "candidate_datatype_properties": [
                {"name": "速度", "domain_candidate": "弹丸", "range_datatype": "float"},
                {"name": "速度", "domain_candidate": "自动机", "range_datatype": "float"},
            ]
        }
        result = merge_duplicate_candidates(candidates)["candidate_datatype_properties"]
        self.assertEqual(len(result), 2)


if __name__ == "__main__":
    unittest.main()
