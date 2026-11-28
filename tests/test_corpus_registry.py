import hashlib
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from document.corpus_registry import active_corpus_path, ensure_model_source


class CorpusRegistryTests(unittest.TestCase):
    def setUp(self):
        self.root = (Path(__file__).resolve().parents[1] / 'outputs' / ('registry-test-' + uuid4().hex)).resolve()
        (self.root / 'mdfiles').mkdir(parents=True)
        (self.root / 'config').mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.active, self.original = self.root / 'mdfiles/active.md', self.root / 'mdfiles/original.md'
        self.active.write_bytes(b'allowed source')
        self.original.write_bytes(b'excluded material')

    def bind(self):
        manifest = self.root / 'manifest.json'
        manifest.write_text(json.dumps({'merged_path': str(self.active), 'merged_sha256': hashlib.sha256(self.active.read_bytes()).hexdigest()}), encoding='utf-8')
        (self.root / 'config/active_corpus.json').write_text(json.dumps({'source_manifest': str(manifest), 'model_input': str(self.active)}), encoding='utf-8')

    def test_unconfigured_workspaces_remain_unrestricted(self):
        self.assertIsNone(active_corpus_path(self.root))
        self.assertEqual(self.original, ensure_model_source(self.original, self.root))

    def test_bound_workspace_rejects_unfiltered_book_and_detects_changes(self):
        self.bind()
        self.assertEqual(self.active, ensure_model_source(self.active, self.root))
        with self.assertRaises(ValueError):
            ensure_model_source(self.original, self.root)
        self.active.write_bytes(b'changed source')
        with self.assertRaises(ValueError):
            active_corpus_path(self.root)

    def test_both_workbench_lists_only_show_the_prepared_source(self):
        import workbench_app as workbench
        import ontology_build_app as ontology
        self.bind()
        for module in [workbench, ontology]:
            with patch.object(module, 'ROOT', self.root), patch.object(module, 'MDFILES_DIR', self.root / 'mdfiles'):
                self.assertEqual(['mdfiles/active.md'], module.list_markdown_files())
        with patch.object(workbench, 'ROOT', self.root), patch.object(workbench, 'MDFILES_DIR', self.root / 'mdfiles'):
            with self.assertRaises(ValueError):
                workbench.safe_markdown_path('mdfiles/original.md')


if __name__ == '__main__':
    unittest.main()
