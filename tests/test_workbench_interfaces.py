"""Workbench API contracts use isolated files/SQLite and never call models or Neo4j."""
import hashlib
import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.request
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import workbench_app as app
from workbench_catalog import BookCatalog, UploadTooLarge, UPLOAD_LIMIT
from review_agent.repository import ReviewRepository, ConflictError, NotFoundError
from review_agent.service import ReviewService
from review_agent.contracts import fact_key_for


class WorkbenchInterfaces(unittest.TestCase):
    def setUp(self):
        test_root = app.ROOT / 'runs' / '_test_workbench_interfaces'
        test_root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=test_root)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = ReviewRepository(self.root / 'review.sqlite3')
        self.repo.initialize()
        self.service = ReviewService(self.repo, config={'consensus': {'committee_size': 3, 'required_votes': 2, 'minimum_distinct_families': 2}})
        self.catalog = BookCatalog(self.root, self.root / 'mdfiles', self.service)

    def handler(self, path, payload=None, raw=None, content_type='application/json'):
        h = app.WorkbenchHandler.__new__(app.WorkbenchHandler)
        h.path = path
        h.send_json = Mock()
        h.read_payload = Mock(return_value=payload or {})
        raw = json.dumps(payload).encode() if raw is None and payload is not None else raw or b''
        h.headers = {'Content-Type': content_type, 'Content-Length': str(len(raw))}
        h.rfile = io.BytesIO(raw)
        return h

    def run_manifest(self, run_id, **extra):
        manifest = {'run_id': run_id, **extra}
        with self.repo.connect() as c:
            c.execute('INSERT INTO runs(run_id,schema_version,mode,manifest_json,created_at) VALUES(?,?,?,?,?)', (run_id, 'v3', 'shadow', json.dumps(manifest), '2026-12-03T01:00:00Z'))
        return manifest

    def test_json_upload_and_inventory_include_all_books_not_only_active(self):
        with patch.object(app, 'book_catalog', return_value=self.catalog):
            h = self.handler('/api/books/upload', {'filename': 'one.md', 'content': '# 第一本\n原文'})
            h.do_POST()
        self.assertEqual(h.send_json.call_args.args[1], 201)
        self.catalog.upload('two.markdown', '# 第二本')
        active = self.catalog.path_for('one')
        result = self.catalog.list_books(active)
        self.assertEqual(result['summary']['total_books'], 2)
        self.assertEqual(sum(b['is_active_corpus'] for b in result['books']), 1)
        self.assertTrue(all(b['ontology']['status'] == 'unbuilt' for b in result['books']))
        self.assertEqual((self.root / 'mdfiles/one.md').read_text(encoding='utf-8'), '# 第一本\n原文')

    def test_upload_rejects_paths_extensions_invalid_encoding_and_duplicates(self):
        for name in ('../bad.md', 'C:\\bad.md', '/bad.md', 'bad.txt', 'CON.md'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.catalog.upload(name, '# 内容')
        with self.assertRaises(ValueError):
            self.catalog.upload('bad.md', b'\xff\xfe')
        with self.assertRaises(UploadTooLarge):
            self.catalog.upload('huge.md', b'a' * (UPLOAD_LIMIT + 1))
        self.catalog.upload('same.md', '# 保留内容')
        with self.assertRaises(ConflictError):
            self.catalog.upload('same.md', '# 不得覆盖')
        self.assertEqual((self.root / 'mdfiles/same.md').read_text(encoding='utf-8'), '# 保留内容')

    def test_multipart_multiple_files_and_size_http_status(self):
        body = b''
        for name in ('a.md', 'b.markdown'):
            body += f'--boundary\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: text/markdown\r\n\r\n# Book\r\n'.encode()
        body += b'--boundary--\r\n'
        h = self.handler('/api/books/upload', raw=body, content_type='multipart/form-data; boundary=boundary')
        with patch.object(app, 'book_catalog', return_value=self.catalog):
            h.do_POST()
        self.assertEqual(h.send_json.call_args.args[1], 201)
        self.assertEqual(len(h.send_json.call_args.args[0]['books']), 2)
        h = self.handler('/api/books/upload', raw=b'')
        h.headers['Content-Length'] = str(UPLOAD_LIMIT * 6)
        h.do_POST()
        self.assertEqual(h.send_json.call_args.args[1], 413)

    def multipart_import(self, files, fields=None):
        body = b''
        for name, content in files:
            body += f'--boundary\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: text/markdown\r\n\r\n'.encode() + content.encode('utf-8') + b'\r\n'
        for key, value in (fields or {}).items():
            body += f'--boundary\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode() + value.encode('utf-8') + b'\r\n'
        return body + b'--boundary--\r\n'

    def test_import_preview_writes_nothing_and_merge_creates_one_book_with_provenance(self):
        files = [('network_part2.md', '# 第二章\n后段正文。'), ('network_part1.md', '---\ntitle: 网络协议导入示例\n---\n# 第一章\n前段正文。')]
        body = self.multipart_import(files)
        preview = self.handler('/api/books/import-preview', raw=body, content_type='multipart/form-data; boundary=boundary')
        with patch.object(app, 'book_catalog', return_value=self.catalog):
            preview.do_POST()
        plan = preview.send_json.call_args.args[0]
        self.assertEqual(plan['title'], '网络协议导入示例')
        self.assertEqual(plan['files'][0]['filename'], 'network_part1.md')
        self.assertFalse(self.catalog.paths())
        fields = {'merge': '1', 'title': '网络协议（导入）', 'order': json.dumps([row['id'] for row in plan['files']]), 'join_mode': 'paragraph'}
        request = self.handler('/api/books/upload', raw=self.multipart_import(files, fields), content_type='multipart/form-data; boundary=boundary')
        with patch.object(app, 'book_catalog', return_value=self.catalog):
            request.do_POST()
        result, status = request.send_json.call_args.args
        self.assertEqual(status, 201)
        self.assertEqual(len(result['books']), 1)
        self.assertEqual(len(self.catalog.paths()), 1)
        path = self.catalog.path_for(result['book']['book_id'])
        text = path.read_text(encoding='utf-8')
        self.assertLess(text.index('前段正文'), text.index('后段正文'))
        self.assertEqual(self.catalog.list_books()['books'][0]['title'], '网络协议（导入）')
        manifest = json.loads(path.with_suffix('.import.json').read_text(encoding='utf-8'))
        self.assertEqual(len(manifest['files']), 2)
        self.assertTrue(all(text[row['start']:row['end']] == dict(files)[row['filename']] for row in manifest['files']))

    def test_import_rejects_stale_order_and_existing_logical_title_without_partial_files(self):
        files = [('book_part1.md', b'# Book\nA'), ('book_part2.md', b'# Chapter 2\nB')]
        from workbench_import import analyse_import
        plan, _ = analyse_import(files)
        with self.assertRaises(ValueError):
            self.catalog.import_book(files, title='New', order=[plan['files'][0]['id'], 'stale'])
        self.assertFalse(self.catalog.paths())
        self.catalog.import_book(files, title='New')
        with self.assertRaises(ConflictError):
            self.catalog.import_book(files, title='New')
        self.assertEqual(len(self.catalog.paths()), 1)

    def test_import_metadata_write_failure_rolls_back_the_new_merged_file(self):
        with patch('workbench_catalog.json.dumps', side_effect=OSError('fixture disk error')):
            with self.assertRaises(OSError):
                self.catalog.import_book([('book.md', b'# Test Book\nOriginal')], title='Test Book')
        self.assertFalse(self.catalog.paths())

    def test_health_checks_sqlite_without_leaking_credentials(self):
        model = {'api_key': 'PRIVATE_TEST_KEY', 'base_url': 'https://model.test', 'model': 'fixture'}
        with patch.object(app, 'get_default_service', return_value=self.service), patch.object(app, 'default_model_record', return_value=model), patch.dict(app.os.environ, {'NEO4J_URI': '', 'NEO4J_USER': '', 'NEO4J_PASSWORD': ''}):
            result = app.health_status()
        self.assertTrue(result['ready'])
        self.assertEqual(result['sqlite']['status'], 'ready')
        self.assertNotIn('PRIVATE_TEST_KEY', json.dumps(result))

    def test_audit_start_reports_billing_pause_without_queuing_and_can_retry_after_probe(self):
        from review_agent.request_execution import service_key

        self.run_manifest('run_audit')
        client = Mock(model_id='fixture-model', base_url='https://fixture.invalid/v1')
        voter = {'id': 'seat', 'model_id': 'fixture-model', 'client': client}
        key = service_key(voter)
        self.repo.pause_model_service(key, {'http_status': 402, 'error_code': 'INSUFFICIENT_BALANCE'})
        client.complete_json.return_value = SimpleNamespace(returned_model_id='fixture-model',
            response_id='probe-fixture', input_tokens=8, output_tokens=6)
        with patch.object(app, 'get_default_service', return_value=self.service), patch('review_agent.cli._configured_validators', return_value=[voter]):
            start = self.handler('/api/triplets/audit-jobs', {'run_id': 'run_audit'})
            start.do_POST()
            body, status = start.send_json.call_args.args
            self.assertEqual(status, 503)
            self.assertEqual(body['reason_codes'], ['AUDIT_MODELS_PAUSED'])
            self.assertEqual(body['paused_models'][0]['http_status'], 402)
            self.assertIsNone(self.service.active_job()['job'])
            client.complete_json.assert_not_called()

            check = self.handler('/api/triplets/audit-models/check', {})
            billing_error = RuntimeError('fixture billing failure')
            billing_error.status_code = 402
            client.complete_json.side_effect = billing_error
            check.do_POST()
            body, status = check.send_json.call_args.args
            self.assertEqual(status, 503)
            self.assertEqual(body['paused_models'][0]['http_status'], 402)
            self.assertIsNotNone(self.repo.service_pause(key))

            client.complete_json.side_effect = None
            check.send_json.reset_mock()
            check.do_POST()
            check.send_json.assert_called_once_with({'checked': ['fixture-model']})
            self.assertIsNone(self.repo.service_pause(key))
            self.assertEqual(client.complete_json.call_args.args[0]['task_type'], 'service_availability_probe')
            start.do_POST()
            body, status = start.send_json.call_args.args
            self.assertEqual(status, 202)
            self.assertEqual(body['status'], 'queued')

    def test_resume_requeues_the_same_audit_task(self):
        from review_agent.jobs import JobRunner

        self.run_manifest('run_resume')
        job = self.repo.create_job('audit', {'run_id': 'run_resume'})
        with self.repo.connect() as connection:
            connection.execute("UPDATE jobs SET status='paused' WHERE job_id=?", (job['job_id'],))
        self.assertFalse(self.service.job(job['job_id'])['running'])
        process_job = Mock(return_value={'status': 'completed', 'completed': 1})
        runner = JobRunner(self.repo, process_job, max_workers=1)
        self.addCleanup(runner.shutdown)
        self.service.job_runner = runner
        request = self.handler(f"/api/triplets/audit-jobs/{job['job_id']}/resume", {})
        with patch.object(app, 'get_default_service', return_value=self.service):
            request.do_POST()
        result, status = request.send_json.call_args.args
        self.assertEqual(status, 202)
        self.assertEqual(result['job_id'], job['job_id'])
        self.assertEqual(result['status'], 'queued')
        runner.pool.submit(lambda: None).result(timeout=5)
        self.assertEqual(self.repo.get_job(job['job_id'])['status'], 'completed')
        self.assertEqual(process_job.call_args.args[0]['_job_id'], job['job_id'])

    def test_concurrent_first_requests_initialize_only_one_service(self):
        import review_agent.service as module
        def create():
            time.sleep(.03)
            return self.service
        with patch.object(module, '_default_service', None), patch.object(module, '_create_default_service', side_effect=create) as factory:
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: module.get_default_service(), range(16)))
        factory.assert_called_once()
        self.assertTrue(all(result is self.service for result in results))

    def test_ontology_never_uses_another_books_global_release(self):
        self.catalog.upload('one.md', '# 一本书')
        with patch('workbench_catalog.ReleaseCatalog') as cls:
            cls.return_value.history.return_value = []
            cls.return_value.current.return_value = SimpleNamespace(manifest={'release_id': 'global_other_book'})
            result = self.catalog.ontology('one')
        self.assertEqual(result['status'], 'unbuilt')
        self.assertIsNone(result['current_release_id'])
        self.assertEqual(result['global_current_release_id'], 'global_other_book')
        with self.assertRaises(NotFoundError):
            self.catalog.ontology('one', '../../other')

    def test_book_ontology_version_selection_is_bound_to_its_manifest(self):
        self.catalog.upload('one.md', '# 一本书')
        folder = self.root / 'runs/ontology/build1'
        folder.mkdir(parents=True)
        (folder / 'manifest.json').write_text(json.dumps({'markdown_path': str(self.root / 'mdfiles/one.md'), 'ontology_release_id': 'release_a', 'finished_at': '2026-12-01T00:00:00Z'}))
        schema = {'classes': {'A': {'id': 'A', 'label': '实体', 'description': '定义'}}, 'object_properties': {'r': {'id': 'r', 'label': '关系', 'domain': ['A'], 'range': ['A']}}}
        with patch('workbench_catalog.load_release', return_value=SimpleNamespace(ontology=schema)), patch('workbench_catalog.ReleaseCatalog.history', return_value=[{'ontology_release_id': 'release_a', 'published_at': '2026-12-02T00:00:00Z'}]):
            result = self.catalog.ontology('one', 'release_a')
        self.assertEqual(result['status'], 'published')
        self.assertEqual(result['schema']['classes'][0]['name'], '实体')
        self.assertEqual(result['schema']['relations'][0]['property_kind'], 'object')
        self.assertEqual(result['releases'][0]['published_at'], '2026-12-02T00:00:00Z')

    def test_book_id_resolves_path_and_rejects_mismatch(self):
        self.catalog.upload('one.md', '# One')
        with patch.object(app, 'book_catalog', return_value=self.catalog), patch.object(app, 'local_markdown_path', return_value=self.root / 'mdfiles/other.md'):
            with patch.object(app, 'ROOT', self.root):
                self.assertEqual(app.bind_book_payload({'book_id': 'one'})['markdown_path'], 'mdfiles/one.md')
                with self.assertRaises(ValueError):
                    app.bind_book_payload({'book_id': 'one', 'markdown_path': 'mdfiles/other.md'})

    def test_book_ontology_build_can_use_a_registered_book_outside_the_active_experiment(self):
        self.catalog.upload('active.md', '# Filtered experiment')
        self.catalog.upload('other.md', '# Independent book')
        self.catalog.upload('archive.md', '# Archived source')
        active = self.root / 'mdfiles/active.md'
        other = self.root / 'mdfiles/other.md'
        config_dir = self.root / 'config'
        config_dir.mkdir()
        (config_dir / 'active_corpus.json').write_text(json.dumps({
            'model_input': 'mdfiles/active.md', 'source_manifest': 'source.json'}), encoding='utf-8')
        (self.root / 'source.json').write_text(json.dumps({'merged_path': 'mdfiles/active.md',
            'merged_sha256': hashlib.sha256(active.read_bytes()).hexdigest()}), encoding='utf-8')
        self.catalog.entries = [{'book_id': 'active', 'markdown_path': 'mdfiles/active.md',
                                 'aliases': ['mdfiles/archive.md']}]
        with (patch.object(app, 'ROOT', self.root), patch.object(app, 'MDFILES_DIR', other.parent),
              patch.object(app, 'book_catalog', return_value=self.catalog), patch.object(app, 'ontology_job', {}),
              patch.object(app, 'resolve_model_config', return_value={}),
              patch('ontologyBuild.pipeline.PROJECT_ROOT', self.root),
              patch('ontologyBuild.pipeline.create_run_dir', side_effect=RuntimeError('fixture reached pipeline')) as create_run,
              patch.object(app.threading, 'Thread') as thread):
            for payload in ({'markdown_path': 'mdfiles/other.md', 'book_source': str(other)},
                            {'book_id': 'archive', 'markdown_path': 'mdfiles/archive.md'}):
                request = self.handler('/api/ontology/build-run', payload)
                request.do_POST()
                self.assertEqual(request.send_json.call_args.args[1], 400)
            thread.assert_not_called()

            request = self.handler('/api/ontology/build-run', {
                'book_id': 'other', 'markdown_path': 'mdfiles/other.md'})
            request.do_POST()
            job = request.send_json.call_args.args[0]
            self.assertTrue(job['running'])
            self.assertEqual(job['markdown_path'], 'mdfiles/other.md')
            worker = thread.call_args.kwargs
            worker['target'](*worker['args'], **worker['kwargs'])
            create_run.assert_called_once()
            self.assertEqual(app.ontology_job['error'], 'fixture reached pipeline')

    def test_ontology_resume_starts_only_with_a_stopped_book_run_and_receipt(self):
        self.catalog.upload('one.md', '# Book')
        book_path = self.root / 'mdfiles/one.md'
        run_id = '20261207_110946_f06b8942'
        previous = self.root / 'runs' / 'ontology' / run_id
        previous.mkdir(parents=True)
        manifest = previous / 'manifest.json'
        receipt = previous / 'resume_successes.json'
        payload = {'book_id': 'one', 'resume_from_run_id': run_id}
        with (patch.object(app, 'ROOT', self.root), patch.object(app, 'MDFILES_DIR', book_path.parent),
              patch.object(app, 'book_catalog', return_value=self.catalog), patch.object(app, 'ontology_job', {}),
              patch.object(app, 'resolve_model_config', return_value={}), patch.object(app.threading, 'Thread') as thread):
            manifest.write_text(json.dumps({'status': 'running', 'markdown_path': str(book_path)}), encoding='utf-8')
            with self.assertRaises(ValueError):
                app.start_ontology_build(payload)
            manifest.write_text(json.dumps({'status': 'interrupted', 'markdown_path': str(book_path)}), encoding='utf-8')
            with self.assertRaises(ValueError):
                app.start_ontology_build(payload)
            thread.assert_not_called()
            receipt.write_text('{}', encoding='utf-8')
            app.start_ontology_build(payload)
            self.assertEqual(thread.call_args.kwargs['kwargs']['resume_successes_path'], receipt)

    def test_extraction_option_defaults_and_validation(self):
        options = app.extraction_options({})
        self.assertEqual(options['chunk_size'], 600)
        self.assertFalse(options['enable_thinking'])
        self.assertTrue(options['stream'])
        for values in ({'chunk_size': 0}, {'split_depth': 3}, {'max_output_tokens': -1}):
            with self.assertRaises(ValueError):
                app.extraction_options(values)

    def test_stop_keeps_checkpoint_and_escalates_to_kill_only_on_timeout(self):
        process = Mock()
        process.poll.side_effect = [None, -9]
        process.wait.side_effect = [subprocess.TimeoutExpired('fixture', 5), -9]
        job = {'process': process, 'started_at': '2026-12-03T00:00:00Z', 'markdown_path': self.root / 'mdfiles/one.md', 'output_stem': 'one', 'outputs': {k: self.root / k for k in ('accepted', 'rejected', 'log')}}
        with patch.object(app, 'ROOT', self.root), patch.object(app, 'triplet_job', job):
            result = app.stop_triplet_extraction()
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(result['status'], 'stopped')
        self.assertFalse(result['running'])

    def test_active_audit_job_restores_running_job_before_newer_finished_job(self):
        self.run_manifest('run_a')
        old = self.repo.create_job('audit', {'run_id': 'run_a'})
        new = self.repo.create_job('audit', {'run_id': 'run_a', 'force': True})
        with self.repo.connect() as c:
            c.execute("UPDATE jobs SET status='completed' WHERE job_id=?", (new['job_id'],))
        result = self.service.active_job()
        self.assertEqual(result['job_id'], old['job_id'])
        self.assertTrue(result['running'])
        self.assertEqual(result['committee_policy']['committee_size'], 3)
        self.assertEqual(self.service.active_job('unknown'), {'job': None, 'running': False})

    def test_audit_projection_uses_selected_revision_votes_and_short_reasons(self):
        audit = {'rounds': [{'round_id': 1, 'proposal_digest': 'old'}, {'round_id': 2, 'proposal_digest': 'new', 'evidence_bundle': {'items': []}}], 'votes': [{'round_id': 1, 'proposal_digest': 'old', 'rationale': '历史票'}, {'round_id': 2, 'proposal_digest': 'new', 'model_id': 'fixture', 'rationale': '当前判断依据' * 30, 'admission_recommendation': 'accept'}]}
        with patch.object(self.repo, 'get_audit', return_value=audit), patch.object(self.repo, 'latest_decision', return_value={'selected_round_id': 2, 'selected_proposal_digest': 'new'}):
            result = self.service.audit('fixture')
        self.assertTrue(result['authoritative_selection'])
        self.assertEqual(len(result['committee_votes']), 1)
        self.assertLessEqual(len(result['committee_votes'][0]['summary_reason']), 90)

    def test_historical_audit_does_not_inherit_a_new_revisions_authority(self):
        audit = {'audit_id': 'old', 'revision': 1, 'rounds': [{'round_id': 1, 'proposal_digest': 'same'}], 'votes': [{'round_id': 1, 'proposal_digest': 'same', 'verdict': 'valid', 'input_tokens': 10, 'output_tokens': 20}]}
        decision = {'audit_id': 'new', 'revision': 2, 'selected_round_id': 1, 'selected_proposal_digest': 'same'}
        with patch.object(self.repo, 'get_audit', return_value=audit), patch.object(self.repo, 'latest_decision', return_value=decision):
            result = self.service.audit('fixture')
        self.assertFalse(result['authoritative_selection'])
        self.assertEqual(result['committee_votes'][0]['verdict'], 'accept')
        self.assertEqual(result['committee_votes'][0]['tokens'], 30)

    def test_unbuilt_book_cannot_start_extraction_with_another_global_ontology(self):
        self.catalog.upload('one.md', '# One')
        model = {'api_key': 'fixture', 'base_url': 'https://fixture.invalid', 'model': 'fixture'}
        with patch.object(app, 'ROOT', self.root), patch.object(app, 'MDFILES_DIR', self.root / 'mdfiles'), patch.object(app, 'book_catalog', return_value=self.catalog), patch.object(app, 'resolve_model_config', return_value=model), patch.object(app.subprocess, 'Popen') as popen:
            with self.assertRaisesRegex(ValueError, '尚未发布本体'):
                app.start_triplet_extraction({'book_id': 'one'})
        popen.assert_not_called()

    def test_active_route_is_not_interpreted_as_job_id(self):
        h = self.handler('/api/triplets/audit-jobs/active')
        with patch.object(app, 'get_default_service', return_value=self.service):
            h.do_GET()
        h.send_json.assert_called_once_with({'job': None, 'running': False})

    def test_book_filter_does_not_include_another_books_runs(self):
        self.catalog.upload('one.md', '# One')
        self.catalog.upload('two.md', '# Two')
        self.run_manifest('run_a', markdown_path='mdfiles/one.md')
        self.run_manifest('run_b', markdown_path='mdfiles/two.md')
        with patch.object(app, 'book_catalog', return_value=self.catalog):
            self.assertEqual([r['run_id'] for r in app.workbench_runs({'book_id': ['one']})], ['run_a'])

    def logical_catalog(self):
        sources = ('networks/original.md', 'networks/parts/part_001.md', 'networks_v2/network.md', 'systems.md')
        for source in sources:
            path = self.root / 'mdfiles' / source
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('# Fixture\nBook content', encoding='utf-8')
        entries = [
            {'book_id': 'networks', 'title': '计算机网络', 'markdown_path': 'mdfiles/networks_v2/network.md', 'aliases': ['mdfiles/networks/original.md', 'mdfiles/networks/parts/part_001.md'], 'document_ids': ['networks']},
            {'book_id': 'systems', 'title': '操作系统', 'markdown_path': 'mdfiles/systems.md', 'document_ids': ['operating_systems']},
        ]
        folder = self.root / 'config'
        folder.mkdir(exist_ok=True)
        (folder / 'workbench_books.json').write_text(json.dumps({'books': entries}), encoding='utf-8')
        return BookCatalog(self.root, self.root / 'mdfiles', self.service)

    def test_logical_books_group_parts_backups_and_versions_without_deleting_sources(self):
        catalog = self.logical_catalog()
        result = catalog.list_books()
        self.assertEqual(result['summary']['total_books'], 2)
        self.assertEqual({b['title'] for b in result['books']}, {'计算机网络', '操作系统'})
        self.assertTrue((self.root / 'mdfiles/networks/parts/part_001.md').is_file())
        self.assertEqual(catalog.path_for('networks/original'), catalog.path_for('networks'))
        catalog.upload('new_book.md', '# New Book')
        self.assertEqual(catalog.list_books()['summary']['total_books'], 3)

    def test_book_list_does_not_validate_entire_release_and_counts_refresh_after_file_changes(self):
        catalog = self.logical_catalog()
        frozen = self.root / 'runs/v3/old_run/ontology/release'
        frozen.mkdir(parents=True)
        (frozen / 'release_manifest.json').write_text('{}')
        snapshot = frozen / 'ontology_snapshot.json'
        snapshot.write_text(json.dumps({'classes': {'A': {}, 'B': {}}, 'object_properties': {'r': {}}, 'data_properties': {'p': {}}}))
        self.run_manifest('old_run', document_id='operating_systems', ontology_release_id='release_old', ontology_release_path=str(frozen))
        with patch('workbench_catalog.load_release', side_effect=AssertionError('full release validation')):
            book = next(b for b in catalog.list_books()['books'] if b['book_id'] == 'systems')
            self.assertEqual(book['ontology']['class_count'], 2)
            self.assertEqual(book['ontology']['relation_count'], 1)
            self.assertEqual(book['ontology']['attribute_count'], 1)
            snapshot.write_text(json.dumps({'classes': {'A': {}, 'B': {}, 'C': {}}}))
            book = next(b for b in catalog.list_books()['books'] if b['book_id'] == 'systems')
            self.assertEqual(book['ontology']['class_count'], 3)
            with self.assertRaisesRegex(AssertionError, 'full release validation'):
                catalog.ontology('systems')

    def test_queue_loads_one_batch_without_audit_history_or_individual_candidate_reads(self):
        self.run_manifest('queue')
        item = {'schema_version': 'triple_review_v3', 'run_id': 'queue', 'candidate_id': 'q1', 'revision': 1,
            'document_id': 'doc', 'document_version': 'v1', 'ontology_version': 'o1', 'domain': 'demo', 'fact_namespace': 'demo',
            'source_chunk_id': 'chunk', 'section_id': 'section', 'triple': {'head': 'A', 'surface_relation': 'relates', 'relation_id': 'R', 'tail': 'B', 'tail_kind': 'entity', 'qualifiers': {'polarity': 'positive'}}, 'evidence_quotes': ['source quote']}
        item['fact_key'] = fact_key_for(item, 'demo')
        self.repo.add_candidate(item)
        with patch.object(self.repo, 'get_audit', side_effect=AssertionError('audit loaded')), patch.object(self.repo, 'get_candidate', side_effect=AssertionError('individual candidate loaded')), patch.object(self.repo, 'latest_decision', side_effect=AssertionError('individual decision loaded')):
            result = self.service.queue_items('queue')
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['triple']['head'], 'A')
        self.assertNotIn('audit_summary', result['items'][0])
        self.assertNotIn('evidence_quotes', result['items'][0])
        self.assertEqual(self.repo.list_candidates('queue')[0], self.repo.get_candidate('q1'))
        with patch.object(self.service, 'items', return_value={'items': [{**item, 'audit_summary': {'evidence_bundle': {'items': ['bound evidence']}}}]}) as enrich:
            detail = self.service.candidate('q1', include_review=True)
        enrich.assert_called_once_with('queue', candidate_id='q1', page_size=1)
        self.assertEqual(detail['candidate']['audit_summary']['evidence_bundle']['items'], ['bound evidence'])

    def test_registered_document_identity_connects_historical_runs_and_frozen_ontology(self):
        catalog = self.logical_catalog()
        frozen = self.root / 'runs/v3/old_run/ontology/release'
        frozen.mkdir(parents=True)
        (frozen / 'release_manifest.json').write_text('{}')
        run = self.run_manifest('old_run', document_id='operating_systems', ontology_release_id='release_old', ontology_release_path=str(frozen))
        self.assertTrue(catalog.matches(run, catalog.path_for('systems')))
        self.assertFalse(catalog.matches(run, catalog.path_for('networks')))
        release = SimpleNamespace(ontology={'classes': {}}, manifest={'release_id': 'release_old'})
        with patch('workbench_catalog.load_release', return_value=release):
            result = catalog.ontology('systems')
        self.assertEqual(result['status'], 'published')
        self.assertEqual(result['release_path'], 'runs/v3/old_run/ontology/release')

    def test_book_experiment_publication_uses_the_bound_filtered_source_and_local_release(self):
        catalog = self.logical_catalog()
        experiment = self.root / 'outputs/book_experiments/systems_fixture'
        preparation = experiment / 'preparation'
        preparation.mkdir(parents=True)
        source = experiment / 'source' / 'filtered.md'
        run = self.root / 'runs/ontology/fixture'
        frozen = run / 'releases/release_fixture'
        frozen.mkdir(parents=True)
        (frozen / 'release_manifest.json').write_text('{}', encoding='utf-8')
        (frozen / 'ontology_snapshot.json').write_text(json.dumps({'classes': {'Device': {}}}), encoding='utf-8')
        (experiment / 'status.json').write_text(json.dumps({'book_id': 'systems', 'ontology_run_id': 'fixture',
                                                            'stage': 'triple_extraction', 'status': 'running'}), encoding='utf-8')
        (preparation / 'source_manifest.json').write_text(json.dumps({'merged_path': str(source), 'merged_sha256': 'bound'}), encoding='utf-8')
        manifest = {'status': 'succeeded', 'markdown_path': str(source), 'input_snapshot': {'markdown': {'sha256': 'bound'}},
                    'ontology_release_id': 'release_fixture', 'ontology_release_path': str(frozen)}
        (run / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')

        books = {book['book_id']: book['ontology'] for book in catalog.list_books()['books']}
        self.assertEqual(books['systems']['class_count'], 1)
        self.assertEqual(books['systems']['status'], 'published')
        self.assertEqual(books['networks']['status'], 'unbuilt')
        release = SimpleNamespace(ontology={'classes': {}}, manifest={'release_id': 'release_fixture'})
        with patch('workbench_catalog.load_release', return_value=release) as load:
            self.assertEqual(catalog.ontology('systems')['current_release_id'], 'release_fixture')
        load.assert_called_once_with(frozen)

        manifest['input_snapshot']['markdown']['sha256'] = 'other_source'
        (run / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        self.assertEqual(catalog.ontology_summary(catalog.path_for('systems'))['status'], 'unbuilt')

    def test_book_experiment_extraction_progress_is_visible_before_shared_run_registration(self):
        catalog = self.logical_catalog()
        experiment = self.root / 'outputs/book_experiments/systems_fixture'
        pending = self.root / 'runs/v3/run_book_fixture.pending'
        experiment.mkdir(parents=True)
        pending.mkdir(parents=True)
        report = {'book_id': 'systems', 'extraction_run_id': 'run_book_fixture',
                  'stage': 'triple_extraction', 'status': 'running'}
        (experiment / 'status.json').write_text(json.dumps(report), encoding='utf-8')
        receipt = {'book_id': 'systems', 'run_id': 'run_book_fixture', 'status': 'running',
                   'progress': {'completed_chunks': 20, 'total_chunks': 80, 'candidate_count': 120, 'elapsed_seconds': 90}}
        (pending / 'status.json').write_text(json.dumps(receipt), encoding='utf-8')

        books = {book['book_id']: book['extraction'] for book in catalog.list_books()['books']}
        self.assertEqual(books['systems'], {'status': 'running', 'running': True, 'latest_run_id': 'run_book_fixture',
                                           'chunks_done': 20, 'chunks_total': 80, 'triplet_count': 120})
        self.assertEqual(books['networks']['status'], 'idle')
        with patch.object(app, 'ROOT', self.root), patch.object(app, 'triplet_job', None):
            job = app.triplet_monitor_status('systems')
            self.assertTrue(job['running'])
            self.assertFalse(job['can_stop'])
            self.assertEqual(job['elapsed_sec'], 90)
            self.assertEqual(app.triplet_monitor_status('networks')['status'], 'idle')

            final = self.root / 'runs/v3/run_book_fixture'
            final.mkdir()
            (final / 'manifest.json').write_text(json.dumps({'book_id': 'systems', 'run_id': 'run_book_fixture',
                'extraction_status': 'completed_for_selected_policy', 'extraction_candidate_count': 240,
                'chunk_accounting': {'raw_chunk_count': 80, 'effective_chunk_count': 64, 'executed_scope_count': 68,
                                     'completed_effective_chunks': 64}}), encoding='utf-8')
            completed = app.triplet_monitor_status('systems')
            self.assertEqual(completed['status'], 'completed')
            self.assertEqual(completed['counts']['candidates'], 240)
            self.assertEqual(completed['progress']['chunks_done'], 64)
            self.assertEqual(completed['progress']['chunks_total'], 64)
            book = next(item for item in catalog.list_books()['books'] if item['book_id'] == 'systems')
            self.assertEqual(book['chunk_count_source'], 'actual')
            self.assertEqual(book['raw_chunk_count'], 80)
            self.assertEqual(book['extraction']['effective_chunk_count'], 64)
            self.assertEqual(book['extraction']['executed_scope_count'], 68)

    def test_global_paging_can_cross_a_run_boundary_without_duplicates(self):
        service = Mock()
        service.repository.count_candidates.return_value = 3
        def items(run_id, page, page_size, **filters):
            rows = [{'candidate_id': run_id + str(i), 'revision': 1} for i in range(3)]
            return {'items': rows[(page - 1)*page_size:page*page_size]}
        service.items.side_effect = items
        with patch.object(app, 'get_default_service', return_value=service), patch.object(app, 'workbench_runs', return_value=[{'run_id': 'a'}, {'run_id': 'b'}]):
            result = app.workbench_items({'page': ['2'], 'page_size': ['2'], 'decision_filter': ['manual_review']})
        self.assertEqual(result['total'], 6)
        self.assertEqual([r['candidate_id'] for r in result['items']], ['a2', 'b0'])
        self.assertTrue(all(call.kwargs['decision_filter'] == 'manual_review' for call in service.items.call_args_list))

    def test_book_extraction_uses_its_own_source_when_an_experiment_is_active(self):
        catalog = self.logical_catalog()
        path = catalog.path_for('systems')
        active = catalog.path_for('networks')
        release = SimpleNamespace(path=self.root / 'release', binding=lambda: {'ontology_release_id': 'release_a'})
        process = Mock()
        process.poll.return_value = None
        model = {'api_key': 'fixture', 'base_url': 'https://fixture.invalid', 'model': 'fixture'}
        with (patch.object(app, 'ROOT', self.root), patch.object(app, 'MDFILES_DIR', self.root / 'mdfiles'),
              patch.object(app, 'WORKBENCH_RUN_DIR', self.root / 'runs/workbench'), patch.object(app, 'triplet_job', None),
              patch.object(app, 'book_catalog', return_value=catalog), patch.object(catalog, 'ontology', return_value={'current_release_id': 'release_a'}),
              patch('document.corpus_registry.active_corpus_path', return_value=active), patch.object(app, 'resolve_model_config', return_value=model),
              patch.object(app, 'select_release', return_value=release), patch.object(app.subprocess, 'Popen', return_value=process) as popen):
            with self.assertRaises(ValueError):
                app.start_triplet_extraction({'markdown_path': catalog.relative(path)})
            job = app.start_triplet_extraction({'book_id': 'systems', 'markdown_path': catalog.relative(path)})
        self.assertTrue(job['running'])
        self.assertEqual(job['book_id'], 'systems')
        self.assertEqual(popen.call_args.kwargs['env']['KG_WORKBENCH_FULL_BOOK_EXTRACTION'], 'true')

    def test_extraction_options_reach_the_subprocess_environment(self):
        model = {'api_key': 'fixture', 'base_url': 'https://fixture.invalid', 'model': 'fixture'}
        process = Mock()
        process.poll.return_value = None
        release = SimpleNamespace(path=self.root / 'release', binding=lambda: {'ontology_release_id': 'release_a'})
        with patch.object(app, 'ROOT', self.root), patch.object(app, 'WORKBENCH_RUN_DIR', self.root / 'runs/workbench'), patch.object(app, 'triplet_job', None), patch.object(app, 'safe_markdown_path', return_value=self.root / 'mdfiles/one.md'), patch.object(app, 'resolve_model_config', return_value=model), patch.object(app, 'select_release', return_value=release), patch.object(app.subprocess, 'Popen', return_value=process) as popen:
            job = app.start_triplet_extraction({'markdown_path': 'mdfiles/one.md', 'chunk_size': 900, 'max_output_tokens': 2048, 'split_depth': 1, 'stream': False, 'partial_keep': False, 'enable_thinking': False})
            self.assertEqual(job['status'], 'starting')
            pending = self.root / 'runs' / 'v3' / (job['run_id'] + '.pending')
            pending.mkdir(parents=True)
            (pending / 'status.json').write_text(json.dumps({'status': 'interrupted_or_failed',
                'failure': {'reason_code': 'MODEL_TLS_CERTIFICATE', 'message': 'fixture'}}))
            process.poll.return_value = 1
            failed = app.triplet_status()
            self.assertEqual(failed['status'], 'failed')
            self.assertEqual(failed['failure']['reason_code'], 'MODEL_TLS_CERTIFICATE')
        env = popen.call_args.kwargs['env']
        for key, expected in {'TRIPLET_CHUNK_SIZE': '900', 'EXTRACTION_MAX_OUTPUT_TOKENS': '2048', 'EXTRACTION_SPLIT_DEPTH': '1', 'EXTRACTION_STREAM': 'false', 'EXTRACTION_PARTIAL_KEEP': 'false', 'KG_ENABLE_THINKING': 'false', 'KG_EXTRACTION_FAIL_FAST_MODEL_ERRORS': 'true'}.items():
            self.assertEqual(env[key], expected)

    def test_http_upload_list_health_and_ontology_contracts(self):
        # Run the actual HTTP handler against an isolated repository; no worker/model is started.
        server = ThreadingHTTPServer(('127.0.0.1', 0), app.WorkbenchHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        with patch.object(app, 'ROOT', self.root), patch.object(app, 'MDFILES_DIR', self.root / 'mdfiles'), patch.object(app, 'get_default_service', return_value=self.service), patch.object(app, 'ontology_job', {'exists': False, 'running': False}), patch.object(app, 'triplet_job', None), patch.object(app, 'active_corpus_path', return_value=None), patch.object(app.WorkbenchHandler, 'log_message'):
            worker.start()
            origin = 'http://127.0.0.1:' + str(server.server_port)
            try:
                request = urllib.request.Request(origin + '/api/books/upload', data=json.dumps({'filename': 'http.md', 'content': '# HTTP Fixture'}).encode(), headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(request, timeout=10) as response:
                    self.assertEqual(response.status, 201)
                    self.assertEqual(json.load(response)['book']['book_id'], 'http')
                for path, expected in (('/api/books', 'books'), ('/api/health', 'sqlite'), ('/api/books/http/ontology', 'schema'), ('/api/triplets/audit-jobs/active', 'running')):
                    with urllib.request.urlopen(origin + path, timeout=10) as response:
                        self.assertEqual(response.status, 200)
                        self.assertIn(expected, json.load(response))
            finally:
                server.shutdown()
                server.server_close()
                worker.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
