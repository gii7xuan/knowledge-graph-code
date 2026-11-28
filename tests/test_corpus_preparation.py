"""Checks for source preservation and complete scopes, without model clients."""
import json
from pathlib import Path
import shutil
import unittest
from uuid import uuid4

from evaluation.prepare_corpus import assemble, prepare, selected_span


class CorpusPreparationTests(unittest.TestCase):
    def setUp(self):
        self.root = (Path(__file__).resolve().parents[1] / 'outputs' / ('corpus-test-' + uuid4().hex)).resolve()
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root)

    def sources(self):
        a, b = self.root / 'a.md', self.root / 'b.md'
        a.write_bytes('# Cover\nmetadata\n## Chapter\nA source sen'.encode('utf-8'))
        b.write_bytes('tence.\nSecond sentence.\n## References\nreferences\n'.encode('utf-8'))
        return a, b

    def test_seam_rejoins_mid_sentence_and_retains_part_provenance(self):
        parts = self.sources()
        text, records, seams = assemble(parts, [''])
        self.assertIn('A source sentence.', text)
        for path, record in zip(parts, records):
            self.assertEqual(path.read_bytes().decode('utf-8'), text[record['start']:record['end']])
        self.assertEqual(seams[0]['start'], seams[0]['end'])
        with self.assertRaises(ValueError):
            assemble([parts[0], parts[0]], [''])

    def test_freezes_all_selected_text_without_sampling_or_production_writes(self):
        parts = self.sources()
        result = prepare({'ordered_parts': [str(p) for p in parts], 'joiners': [''],
                          'source_directory': 'sources', 'output_directory': 'report', 'document_id': 'example',
                          'domain': 'caller', 'scope_policy': {'start_heading': 'Chapter', 'end_heading_exclusive': 'References'},
                          'chunk_size': 20, 'chunk_overlap': 4}, self.root)
        scopes = json.loads((self.root / 'report/scope_manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(result['included_characters'], sum(s['core_end'] - s['core_start'] for s in scopes))
        self.assertEqual('caller', result['domain'])
        self.assertTrue(result['source_coverage_verified'])
        self.assertEqual(0, result['model_requests'])
        self.assertFalse(result['production_database_written'])
        with self.assertRaises(ValueError):
            prepare({'ordered_parts': [str(p) for p in parts], 'joiners': [''],
                     'source_directory': 'sources', 'output_directory': 'report', 'document_id': 'example'}, self.root)

    def test_ambiguous_or_reversed_boundaries_are_rejected(self):
        source = '# A\n```text\n# A\n```\n# B\n'
        self.assertEqual((0, source.index('# B')), selected_span(source, 'A', 'B'))
        with self.assertRaises(ValueError):
            selected_span('# A\n# A\n', 'A')
        with self.assertRaises(ValueError):
            selected_span('# A\n# B\n', 'B', 'A')

    def test_transport_newlines_have_explicit_canonical_offsets(self):
        source = self.root / 'windows.md'
        source.write_bytes(b'\xef\xbb\xbf# A\r\nText\r\n')
        text, records, _ = assemble([source], [])
        self.assertEqual('# A\nText\n', text)
        self.assertEqual(len(text), records[0]['end'])
        self.assertEqual(len(text), records[0]['canonical_characters'])
        self.assertEqual('canonical_unicode_code_points', records[0]['offset_basis'])


if __name__ == '__main__':
    unittest.main()
