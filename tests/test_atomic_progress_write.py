"""Progress writes survive transient Windows locks without corrupting checkpoints."""
import json
import os
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from llm_runtime import atomic_write_json


class AtomicProgressTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / 'runs' / ('atomic-progress-' + uuid4().hex)
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root)
        self.target = self.root / 'status.json'
        self.target.write_text('{"completed": 10}', encoding='utf-8')

    def test_transient_reader_lock_retries_only_replace(self):
        replace = os.replace
        calls = []
        def locked_once(source, target):
            calls.append(source)
            if len(calls) == 1:
                self.assertEqual(json.loads(self.target.read_text()), {'completed': 10})
                raise PermissionError('sharing violation')
            return replace(source, target)
        with patch('llm_runtime.os.replace', side_effect=locked_once), patch('llm_runtime.time.sleep') as sleep:
            atomic_write_json(self.target, {'completed': 11})
        self.assertEqual(json.loads(self.target.read_text()), {'completed': 11})
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(list(self.root.glob('*.tmp')), [])

    def test_persistent_denial_preserves_previous_status(self):
        with patch('llm_runtime.os.replace', side_effect=PermissionError('denied')) as replace, \
                patch('llm_runtime.time.sleep'):
            with self.assertRaises(PermissionError):
                atomic_write_json(self.target, {'completed': 11}, replace_attempts=3)
        self.assertEqual(replace.call_count, 3)
        self.assertEqual(json.loads(self.target.read_text()), {'completed': 10})
        self.assertEqual(list(self.root.glob('*.tmp')), [])

    def test_distinct_writes_use_distinct_temporary_files(self):
        replace = os.replace
        with patch('llm_runtime.os.replace', wraps=replace) as traced:
            atomic_write_json(self.target, {'completed': 11})
            atomic_write_json(self.target, {'completed': 12})
        self.assertNotEqual(traced.call_args_list[0].args[0], traced.call_args_list[1].args[0])

if __name__ == '__main__':
    unittest.main()
