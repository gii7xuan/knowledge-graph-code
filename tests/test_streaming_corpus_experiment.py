from copy import deepcopy
from contextlib import closing, contextmanager, nullcontext
import json
from pathlib import Path
import shutil
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from document.hierarchy_index import build_document_index, persist_document_index, split_markdown_text
from evaluation import full_corpus_experiment as full
from evaluation import streaming_corpus_experiment as stream
from ontologyBuild.domain_context import empty_ontology
from review_agent.llm_clients import LLMResponse, OpenAICompatibleClient


def item(identity, kind, label, **values):
    return {'item_id': identity, 'kind': kind, 'label': label, 'variants': [{
        'definition_candidate': label + ' is defined by the source.', 'parent_candidate': None,
        'domain_candidate': None, 'range_candidate': None, 'range_datatype': None, **values}]}


def decision(identity, action='add', existing_id=None, status='machine_approved'):
    return {'item_id': identity, 'status': status, 'variant_index': 0, 'action': action, 'existing_id': existing_id}


class RegistrationTests(unittest.TestCase):
    def test_additions_keep_old_ids_and_do_not_mutate_base(self):
        base = empty_ontology('fixture')
        base['classes']['C'] = {'id': 'C', 'label': 'Old', 'definition': 'Old definition.'}
        before = deepcopy(base)
        items = [item('n', 'class', 'New'), item('r', 'object_property', 'links', domain_candidate='Old', range_candidate='New')]
        after, accepted, deferred = stream.compile_registration(base, items, [decision('n'), decision('r')])
        self.assertEqual(before, base)
        self.assertEqual(before['classes']['C'], after['classes']['C'])
        self.assertEqual(2, len(after['classes']))
        self.assertEqual(1, len(after['object_properties']))
        self.assertEqual(2, len(accepted)); self.assertFalse(deferred)

    def test_existing_definition_is_not_overwritten_and_datatype_reuse_works(self):
        base = empty_ontology('fixture')
        base['classes']['C'] = {'id': 'C', 'label': 'Old', 'definition': 'Existing definition.'}
        base['data_properties']['D'] = {'id': 'D', 'label': 'count', 'domain': ['C'], 'datatype': 'integer'}
        items = [item('c', 'class', 'Old'), item('d', 'data_property', 'count')]
        after, accepted, deferred = stream.compile_registration(base, items,
            [decision('c', 'complete_definition', 'C'), decision('d', 'reuse', 'D')])
        self.assertEqual('Existing definition.', after['classes']['C']['definition'])
        self.assertEqual('D', accepted[0]['target'])
        self.assertEqual(1, len(deferred))

    def test_missing_dependencies_do_not_publish_a_broken_schema(self):
        base = empty_ontology('fixture')
        items = [item('c', 'class', 'Child', parent_candidate='Missing'),
                 item('r', 'object_property', 'relates', domain_candidate='Child', range_candidate='Child')]
        after, accepted, deferred = stream.compile_registration(base, items, [decision('c'), decision('r')])
        self.assertEqual(base, after)
        self.assertFalse(accepted); self.assertTrue(deferred)

    def test_unreviewed_initial_construction_requires_an_explicit_policy(self):
        base = empty_ontology('fixture');items = [item('n', 'class', 'New', definition_candidate=None)]
        decisions = [decision('n', status='structure_candidate')]
        after, _, _ = stream.compile_registration(base, items, decisions)
        self.assertFalse(after['classes'])
        after, accepted, _ = stream.compile_registration(base, items, decisions, unreviewed_construction=True)
        self.assertEqual(1, len(after['classes']))
        self.assertIsNone(next(iter(after['classes'].values()))['definition'])
        self.assertEqual(1, len(accepted))

    def test_invalid_parent_does_not_discard_unrelated_valid_source_items(self):
        base=empty_ontology('fixture')
        items=[item('good','class','Good'),item('bad','class','Bad',parent_candidate='Missing'),
               item('prop','object_property','bad relation',domain_candidate='Bad',range_candidate='Good')]
        after,accepted,deferred=stream.compile_registration(base,items,[decision(i['item_id']) for i in items])
        self.assertEqual(['Good'],[node['label'] for node in after['classes'].values()])
        self.assertEqual(['good'],[row['item_id'] for row in accepted])
        self.assertEqual(2,len(deferred))


class StreamingIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / 'outputs' / ('stream-corpus-test-' + uuid4().hex)
        (self.root / 'outputs').mkdir(parents=True);(self.root / 'mdfiles').mkdir()
        self.addCleanup(shutil.rmtree, self.root)

    def test_standard_resume_entrypoint_honors_the_streaming_plan(self):
        directory=self.root/'outputs/resume';directory.mkdir()
        full.write(directory/'streaming_execution_plan.json',{'initial_ontology_review':'structural_only'})
        with patch.object(full,'exclusive_run',return_value=nullcontext()),patch.object(stream,'StreamingExperiment') as streaming,patch.object(full,'Experiment') as batch:
            full.main(['run','--output',str(directory)])
        streaming.return_value.run_stream.assert_called_once()
        self.assertFalse(batch.called)

    def _run_two_sources(self, review_enabled, *, pipeline=False, fail_second_construction=False,
                         stop_after_second_construction=False, three_workers=False, fail_second_extraction=False):
        source = self.root / 'mdfiles/active.md'
        text = '# One\nAlpha是指一种对象。\n# Two\nBeta是指另一种对象。\n'
        if three_workers:
            text += '# Three\nGamma是指第三种对象。\n'
        source.write_bytes(text.encode('utf-8'))
        index = build_document_index(split_markdown_text(text, 'active', 600, 80))
        prep = self.root / 'prepared';prep.mkdir()
        persist_document_index(index, prep / 'source_index.json')
        scopes = [{'source_chunk_id': c['chunk_id'], 'core_start': c['core_start'], 'core_end': c['core_end']} for c in index['chunks']]
        self.assertEqual(3 if three_workers else 2, len(scopes))
        manifest = {'merged_path': str(source), 'merged_sha256': index['document_version'], 'source_index_hash': index['index_content_hash'], 'selected_scopes': len(scopes), 'domain': 'fixture'}
        full.write(prep / 'source_manifest.json', manifest);full.write(prep / 'scope_manifest.json', scopes)
        full.write(self.root / 'config/active_corpus.json', {'source_manifest': str(prep / 'source_manifest.json'), 'model_input': str(source)})
        events = []
        alpha_extracting, beta_constructing = threading.Event(), threading.Event()
        beta_extracting, gamma_constructing = threading.Event(), threading.Event()
        quotes={'Alpha':'Alpha是指一种对象。','Beta':'Beta是指另一种对象。','Gamma':'Gamma是指第三种对象。'}
        class Client:
            model_id='Qwen';base_url='https://43.143.151.41:3000/v1'
            def complete_json(self, payload, **kwargs):
                if 'source_prompt' in payload:
                    user = payload['source_prompt'];label = 'Gamma' if 'Gamma是指' in user else 'Beta' if 'Beta是指' in user else 'Alpha'
                    quote = quotes[label]
                    chunk_id = user.split('chunk_id:', 1)[1].splitlines()[0].strip()
                    value = {k: [] for k in ['candidate_classes','candidate_object_properties','candidate_datatype_properties','candidate_constraints','ontology_mapping','uncertain_candidates']}
                    value['candidate_classes'] = [{'name':label,'normalized_name':label,'parent_candidate':None,'definition_candidate':quote,
                        'status':'new_candidate','matched_existing_class':None,'evidence':[{'chunk_id':chunk_id,'text':quote}], 'confidence':.9,'reason':'source'}]
                    events.append(('construct', label))
                    if pipeline and label == 'Beta':
                        if not alpha_extracting.wait(5):
                            raise AssertionError('Construction did not overlap the previous extraction')
                        beta_constructing.set()
                    if three_workers and label == 'Gamma':
                        if not beta_extracting.wait(5):
                            raise AssertionError('Third request did not overlap both extractions')
                        gamma_constructing.set()
                    if fail_second_construction and label == 'Beta':
                        raise TimeoutError('no construction result')
                    if stop_after_second_construction and label == 'Beta':
                        engine.budget.stop('offline_test_stop')
                else:
                    label = 'Gamma' if 'Gamma是指' in payload['core_text'] else 'Beta' if 'Beta是指' in payload['core_text'] else 'Alpha'
                    quote = quotes[label]
                    value = {'triplets':[{'head':label,'surface_relation':'定义为','tail':'对象','evidence_quotes':[quote]}], 'coverage_status':'complete_for_supplied_scope'}
                    events.append(('extract', label))
                    if pipeline and label == 'Alpha':
                        alpha_extracting.set()
                        if not (gamma_constructing if three_workers else beta_constructing).wait(5):
                            raise AssertionError('Extraction blocked the next construction')
                    if three_workers and label == 'Beta':
                        beta_extracting.set()
                        if not gamma_constructing.wait(5):
                            raise AssertionError('Second extraction blocked the third construction')
                    if fail_second_extraction and label == 'Beta':
                        raise TimeoutError('uncertain triple extraction result')
                return LLMResponse(json.dumps(value,ensure_ascii=False),input_tokens=1,output_tokens=1,returned_model_id='Qwen',finish_reason='stop')
        client=Client();deepseek=Client();deepseek.base_url='https://api.deepseek.com'
        builder=client
        if pipeline:
            builder=OpenAICompatibleClient(api_key='offline-fixture',base_url=client.base_url,
                model_id='Qwen',model_family='Qwen',timeout_seconds=180,stream_responses=True)
            # Exercise the real global metering wrapper without any network I/O.
            builder._complete_json=client.complete_json
        voters=[{'id':str(n),'model_id':name,'model_family':name,'client':deepseek if n==2 else client} for n,name in enumerate(['Qwen','Gemma','deepseek-flash'])]
        config={'case_budget':{'llm_calls':64},'budget':{},'planner':{},'consensus':{},'memory':{}}
        def reviewed(cid, revision, document, **kwargs):
            events.append(('agent',cid));return {'status':'needs_human'}
        with patch.object(full,'ROOT',self.root),patch.object(full,'configuration',return_value=config),patch.object(full,'services',return_value=(voters,client,client,builder)),patch('review_agent.batch.versions_for',return_value={}),patch('review_agent.orchestrator.ReviewOrchestrator') as agent:
            agent.return_value.audit_candidate.side_effect=reviewed
            output=self.root/'outputs/run';full.prepare(output,prep/'source_manifest.json')
            options={'initial_ontology_review':'structural_only','extension_independent_review':True,'triple_review_enabled':review_enabled}
            if pipeline:
                options.update(scheduling='bounded_pipeline_v1', extraction_workers=3 if three_workers else 2, throughput_window_sources=len(scopes),
                               initial_ontology_failure_policy='record_gap_continue')
            full.write(output/'streaming_execution_plan.json', options)
            engine=stream.StreamingExperiment(output)
            if review_enabled:
                engine.run_stream()
            else:
                with patch.object(engine,'review_candidates',side_effect=AssertionError('review dispatched while paused')),patch.object(engine,'reconcile_impact',side_effect=AssertionError('impact reconciliation ran while paused')):
                    engine.run_stream()
            self.assertEqual(len(scopes) if review_enabled else 0,agent.return_value.audit_candidate.call_count)
        if review_enabled:
            first_agent=next(i for i,e in enumerate(events) if e[0]=='agent')
            second_construct=events.index(('construct','Beta'))
            self.assertLess(first_agent,second_construct)
        self.assertEqual([('construct','Alpha'),('extract','Alpha')],events[:2])
        self.assertEqual(1 if stop_after_second_construction or fail_second_extraction else len(scopes),full.read(output/'status.json')['candidate_count'])
        projection=full.read(output/'status.json')
        release_root=Path(projection['review_workspace']['release_root']) if review_enabled else output/'releases'
        release=ReleaseCatalog(release_root).current()
        report=full.read(release.path/'validation_report.json')
        self.assertEqual('not_run',report['domain_semantic_review']['status'])
        self.assertTrue(all(e[0] in {'construct','extract','agent'} for e in events))
        return output,events,config,(voters,client,client,builder)

    def test_first_source_reaches_agent_before_second_source_construction(self):
        self._run_two_sources(True)

    def test_bounded_pipeline_overlaps_and_preserves_each_release_on_resume(self):
        with patch.object(stream,'load_release',wraps=stream.load_release) as loader:
            output,events,config,services=self._run_two_sources(False,pipeline=True)
            self.assertEqual(0,loader.call_count)  # Verified current release reused in preparation.
        bindings=[full.read(path) for path in (output/'stream_units').glob('*/extraction_release_binding.json')]
        self.assertEqual(2,len({b['ontology_release_id'] for b in bindings}))
        sizes=sorted(len(stream.load_release(b['ontology_release_path']).ontology['classes']) for b in bindings)
        self.assertEqual([1,2],sizes)
        report=full.read(output/'pipeline_throughput.json')
        self.assertEqual(2,report['first_window']['complete_response_sources'])
        self.assertEqual(2,report['peak_concurrent_provider_requests'])
        self.assertEqual({'completed':4},report['request_states'])
        before=list(events)
        with patch.object(full,'ROOT',self.root),patch.object(full,'configuration',return_value=config),patch.object(full,'services',return_value=services):
            engine=stream.StreamingExperiment(output)
            with patch.object(engine,'review_candidates',side_effect=AssertionError('review resumed')),patch.object(engine,'reconcile_impact',side_effect=AssertionError('impact resumed')):
                engine.run_stream()
        self.assertEqual(before,events)
        self.assertEqual(2,full.read(output/'status.json')['candidate_count'])

    def test_three_workers_meter_all_three_overlapping_requests_and_keep_versions(self):
        output,_,_,_=self._run_two_sources(False,pipeline=True,three_workers=True)
        report=full.read(output/'pipeline_throughput.json')
        self.assertEqual(3,report['peak_concurrent_provider_requests'])
        self.assertEqual({'completed':6},report['request_states'])
        self.assertEqual(3,report['complete_response_sources'])
        sizes=sorted(len(stream.load_release(full.read(p)['ontology_release_path']).ontology['classes'])
                     for p in (output/'stream_units').glob('*/extraction_release_binding.json'))
        self.assertEqual([1,2,3],sizes)

    def test_candidate_export_batches_updates_and_force_flushes_at_shutdown(self):
        from evaluation.corpus_pipeline import CandidateExport
        directory=self.root/'export';directory.mkdir()
        full.write(directory/'extracted_candidates.json',[{'old':True}])
        engine=SimpleNamespace(directory=directory,streaming_options={'candidate_export_every_sources':3,
            'candidate_export_interval_seconds':3600},state={},all_candidates=Mock(return_value=[{'new':True}]))
        export=CandidateExport(engine)
        export.completed(2);self.assertFalse(export.flush());engine.all_candidates.assert_not_called()
        export.completed();self.assertTrue(export.flush());self.assertEqual(1,engine.all_candidates.call_count)
        self.assertFalse(export.flush());self.assertEqual([{'new':True}],full.read(export.path))
        engine.all_candidates.return_value=[{'final':True}]
        self.assertTrue(export.flush(force=True))
        self.assertEqual([{'final':True}],full.read(export.path))

    def test_bulk_candidate_read_keeps_revision_one_order_and_uses_one_connection(self):
        connection=sqlite3.connect(':memory:');connection.row_factory=sqlite3.Row
        self.addCleanup(connection.close)
        connection.executescript('CREATE TABLE candidates(candidate_id TEXT,created_at TEXT); '
                                'CREATE TABLE candidate_revisions(candidate_id TEXT,revision INTEGER,candidate_json TEXT);')
        for cid,created in [('b','1'),('a','1'),('c','0')]:
            connection.execute('INSERT INTO candidates VALUES(?,?)',(cid,created))
            for revision in [1,2]:
                connection.execute('INSERT INTO candidate_revisions VALUES(?,?,?)',(cid,revision,json.dumps({'id':cid,'revision':revision})))
        calls=[]
        class Repository:
            @contextmanager
            def connect(self):
                calls.append(1);yield connection
        engine=stream.StreamingExperiment.__new__(stream.StreamingExperiment);engine.repository=Repository()
        self.assertEqual([{'id':cid,'revision':1} for cid in ['c','a','b']],engine.all_candidates())
        self.assertEqual(1,len(calls))
        connection.execute("DELETE FROM candidate_revisions WHERE candidate_id='b' AND revision=1")
        from review_agent.repository import NotFoundError
        with self.assertRaises(NotFoundError):engine.all_candidates()

    def test_initial_construction_failure_records_a_gap_without_human_handoff(self):
        output,_,_,_=self._run_two_sources(False,pipeline=True,fail_second_construction=True)
        sources=[full.read(path) for path in (output/'ontology_sources').glob('*.json')]
        failed=next(row for row in sources if row['status']=='unavailable')
        self.assertFalse(failed['human_review_required'])
        self.assertFalse(failed['automatic_resend'])
        self.assertFalse(any(row['status']=='needs_human' for row in sources))
        self.assertTrue(full.read(output/'status.json')['source_coverage_gaps_present'])
        # An old failure is reclassified without contacting the provider again.
        raw_scope=full.read(output/'scope_manifest.json')[1]
        path=output/'ontology_sources'/(full.digest(raw_scope)+'.json')
        old=full.read(path);old['status']='needs_human';full.write(path,old)
        engine=stream.StreamingExperiment.__new__(stream.StreamingExperiment)
        engine.directory=output;engine.initial_ontology_direct_use=True
        restored=engine.construct_one(raw_scope,None)
        self.assertEqual('unavailable',restored['status'])
        self.assertFalse(restored['human_review_required'])

    def test_pipeline_stop_settles_dispatched_calls_and_resume_keeps_finished_results(self):
        output,events,config,services=self._run_two_sources(False,pipeline=True,stop_after_second_construction=True)
        self.assertEqual('budget_or_operator_stopped_incomplete',full.read(output/'status.json')['status'])
        with closing(sqlite3.connect(output/'provider_account.sqlite3')) as connection:
            self.assertEqual(0,connection.execute("SELECT count(*) FROM requests WHERE state='running'").fetchone()[0])
            connection.execute("DELETE FROM settings WHERE key='stop' AND value='offline_test_stop'")
            connection.commit()
        before=list(events)
        with patch.object(full,'ROOT',self.root),patch.object(full,'configuration',return_value=config),patch.object(full,'services',return_value=services):
            stream.StreamingExperiment(output).run_stream()
        self.assertEqual([('extract','Beta')],events[len(before):])
        self.assertEqual(2,full.read(output/'status.json')['candidate_count'])

    def test_review_pause_continues_extraction_and_resume_reuses_sources(self):
        output,events,config,services=self._run_two_sources(False)
        status=full.read(output/'status.json')
        self.assertEqual('construction_extraction_completed_review_paused',status['status'])
        self.assertEqual(2,status['pending_review_sources'])
        self.assertEqual([('construct','Alpha'),('extract','Alpha'),('construct','Beta'),('extract','Beta')],events)
        before=list(events)
        full.write(output/'streaming_execution_plan.json',{'initial_ontology_review':'structural_only','extension_independent_review':True,'triple_review_enabled':True})
        with patch.object(full,'ROOT',self.root),patch.object(full,'configuration',return_value=config),patch.object(full,'services',return_value=services),patch('review_agent.batch.versions_for',return_value={}),patch('review_agent.orchestrator.ReviewOrchestrator') as agent:
            agent.return_value.audit_candidate.return_value={'status':'needs_human'}
            stream.StreamingExperiment(output).run_stream()
            self.assertEqual(2,agent.return_value.audit_candidate.call_count)
        self.assertEqual(before,events)
        self.assertEqual('processed_all_selected_scopes_and_candidates',full.read(output/'status.json')['status'])

    def test_schema_change_only_requeues_actual_dependencies(self):
        before=empty_ontology('fixture')
        before['classes']={'C':{'id':'C','label':'First','definition':'First old definition.'},
                           'D':{'id':'D','label':'Other','definition':'Other definition.'}}
        after=deepcopy(before);after['classes']['C']['definition']='First completed definition.'
        connection=sqlite3.connect(':memory:');connection.row_factory=sqlite3.Row
        self.addCleanup(connection.close)
        connection.executescript('CREATE TABLE candidates(candidate_id TEXT,current_revision INTEGER,human_status TEXT,pending_extension_id TEXT); CREATE TABLE candidate_revisions(candidate_id TEXT,revision INTEGER,candidate_json TEXT);')
        for cid,kind in [('affected','C'),('unrelated','D')]:
            candidate={'candidate_id':cid,'revision':1,'ontology_release_id':'old','ontology_release_path':'old_path',
                       'triple':{'head':cid,'tail':cid,'surface_relation':'unmapped','relation_id':None,
                                 'head_type':kind,'tail_type':kind,'mapping_status':'unassigned'}}
            connection.execute('INSERT INTO candidates VALUES(?,1,\'pending\',NULL)',(cid,))
            connection.execute('INSERT INTO candidate_revisions VALUES(?,1,?)',(cid,json.dumps(candidate)))
        jobs=[]
        class Repository:
            @contextmanager
            def connect(self):yield connection
            def create_job(self,kind,payload):jobs.append((kind,payload))
        engine=stream.StreamingExperiment.__new__(stream.StreamingExperiment)
        engine.repository=Repository();engine.event=lambda *args:None
        old=SimpleNamespace(ontology=before)
        new=SimpleNamespace(ontology=after,manifest={'release_id':'new'})
        with patch.object(stream,'load_release',return_value=old),patch('evaluation.ontology_handoff.rebind_current') as rebind:
            engine.reconcile_impact(new)
        self.assertEqual(['affected'],[c.args[1] for c in rebind.call_args_list])
        self.assertEqual(['affected'],jobs[0][1]['candidate_ids'])
        jobs.clear()
        with patch.object(stream,'load_release',return_value=old),patch('evaluation.ontology_handoff.rebind_current') as rebind:
            engine.reconcile_impact(SimpleNamespace(ontology=before,manifest={'release_id':'new_but_equivalent'}))
        self.assertFalse(rebind.called)
        self.assertFalse(jobs)


from ontologyBuild.release_catalog import ReleaseCatalog

if __name__ == '__main__':
    unittest.main()
