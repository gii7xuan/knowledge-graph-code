"""Excluded teaching material cannot reappear in active context or evidence."""
import unittest

from document.content_filter import allowed_ranges, exclusion_ranges, mask_excluded
from document.hierarchy_index import build_document_index, split_markdown_text
from extract_triplets.pipeline_v4 import source_scope


class ContentFilterTests(unittest.TestCase):
    def test_heading_block_excludes_children_and_returns_to_body(self):
        text = '# Chapter\nKeep definition.\n## Exercises\nQUESTION_SECRET\n### Answer\nANSWER_SECRET\n## Body\nKeep rule.\n'
        ranges = exclusion_ranges(text, {'heading_blocks': [{'pattern': 'Exercises', 'reason': 'exercise', 'expected_count': 1}]})
        active = mask_excluded(text, ranges)
        self.assertEqual(len(text), len(active))
        self.assertEqual([i for i, c in enumerate(text) if c == '\n'], [i for i, c in enumerate(active) if c == '\n'])
        self.assertNotIn('QUESTION_SECRET', active)
        self.assertNotIn('ANSWER_SECRET', active)
        self.assertIn('Keep rule.', active)

    def test_flat_appendix_headings_use_an_explicit_end_boundary(self):
        text = '## Answers\n## Chapter 1\nSECRET\n## Terms\nKEEP\n'
        ranges = exclusion_ranges(text, {'heading_blocks': [{'pattern': 'Answers', 'reason': 'answer', 'end_heading': 'Terms'}]})
        active = mask_excluded(text, ranges)
        self.assertNotIn('SECRET', active)
        self.assertIn('KEEP', active)

    def test_inline_example_does_not_swallow_following_general_theory(self):
        text = '# Section\nRule.\n【例 1-1】\nEXAMPLE_SECRET\n【解】\nSOLUTION_SECRET\nGeneral principle.\n# Next\nEnd.\n'
        ranges = exclusion_ranges(text, {'inline_blocks': [{'start_pattern': r'^【例 \d+-\d+】',
            'reason': 'example', 'expected_count': 1, 'end_before_by_label': {'【例 1-1】': 'General principle.'}}]})
        active = mask_excluded(text, ranges)
        self.assertIn('General principle.', active)
        self.assertNotIn('EXAMPLE_SECRET', active)
        self.assertNotIn('SOLUTION_SECRET', active)
        index = build_document_index(split_markdown_text(active, 'filtered', 70, 10))
        for chunk in index['chunks']:
            scope = source_scope(index, chunk)
            context = index['source_snapshot']['canonical_text'][scope['context_start']:scope['context_end']]
            self.assertNotIn('SECRET', context)
        self.assertFalse(any('SECRET' in s['text'] for s in index['sentences']))

    def test_overlap_is_masked_once_and_allowed_coverage_is_exact(self):
        text = '0123456789'
        ranges = [{'start': 2, 'end': 6}, {'start': 4, 'end': 8}]
        self.assertEqual('01      89', mask_excluded(text, ranges))
        self.assertEqual([{'start': 0, 'end': 2}, {'start': 8, 'end': 10}], allowed_ranges(len(text), ranges))
        with self.assertRaises(ValueError):
            mask_excluded(text, [{'start': 0, 'end': 11}])

    def test_ambiguous_or_missing_markers_fail_before_masking(self):
        with self.assertRaises(ValueError):
            exclusion_ranges('# A\n', {'heading_blocks': [{'pattern': 'Missing', 'reason': 'question', 'expected_count': 1}]})
        with self.assertRaises(ValueError):
            exclusion_ranges('【例 1-1】\nEnd.\nEnd.\n', {'inline_blocks': [{'start_pattern': r'^【例 \d+-\d+】',
                'reason': 'example', 'end_before_by_label': {'【例 1-1】': 'End.'}}]})


if __name__ == '__main__':
    unittest.main()
