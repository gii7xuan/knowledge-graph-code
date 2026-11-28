from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from evaluation import corpus_recovery as recovery
from evaluation import full_corpus_experiment as full
from evaluation.streaming_corpus_experiment import StreamingExperiment
from ontologyBuild.ontology_candidate import empty_extraction_result
from ontologyBuild.release_catalog import ReleaseCatalog


def valid_class(label='Alpha'):
    return {'name':label,'normalized_name':label,'parent_candidate':None,'definition_candidate':label+' definition',
        'status':'new_candidate','matched_existing_class':None,'evidence':[{'chunk_id':'c','text':label}],
        'confidence':.9,'reason':'source'}


class RecoveryTests(unittest.TestCase):
    def test_budget_or_operator_stop_is_not_cached_as_a_source_failure(self):
        from document.hierarchy_index import build_document_index,split_markdown_text
        from evaluation.full_corpus_budget import CorpusBudgetStopped
        from extract_triplets.pipeline_v4 import extract_source_scope,source_scope
        from ontologyBuild.ontology_candidate import extract_candidates_from_chunk
        from ontologyBuild.domain_context import empty_ontology
        index=build_document_index(split_markdown_text('Alpha is a device.','fixture',600,80))
        chunk=index['chunks'][0];scope=source_scope(index,chunk)
        create=Mock(side_effect=CorpusBudgetStopped('operator_stop_file'))
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with self.assertRaises(CorpusBudgetStopped):
            extract_source_scope(scope,index=index,ontology=empty_ontology('fixture'),llm_client=client,model='offline')
        self.assertEqual(1,create.call_count)
        create.reset_mock()
        with self.assertRaises(CorpusBudgetStopped):
            extract_candidates_from_chunk(chunk,retry_count=1,ontology_context={},llm_client=client,model='offline')
        self.assertEqual(1,create.call_count)

    def test_salvage_keeps_original_valid_items_without_filling_invalid_mappings(self):
        value=empty_extraction_result();value['candidate_classes']=[valid_class()]
        value['ontology_mapping']=[{'text_mention':'Alpha','mapped_to':None,'mapped_type':'class',
            'mapping_confidence':.9,'evidence':[{'chunk_id':'c','text':'Alpha'}]}]
        before=deepcopy(value)
        kept,rejected=recovery.salvage_ontology(value)
        self.assertEqual(before,value)
        self.assertEqual(value['candidate_classes'],kept['candidate_classes'])
        self.assertEqual([],kept['ontology_mapping'])
        self.assertEqual(1,len(rejected));self.assertFalse(rejected[0]['affects_core_items'])

    def test_invalid_core_record_remains_an_explicit_gap(self):
        value=empty_extraction_result();bad=valid_class('Bad');bad['confidence']=2.0
        value['candidate_classes']=[valid_class(),bad]
        kept,rejected=recovery.salvage_ontology(value)
        self.assertEqual([valid_class()],kept['candidate_classes'])
        self.assertTrue(rejected[0]['affects_core_items'])

    def test_split_covers_exact_original_core_without_gaps(self):
        engine=SimpleNamespace(index={'sentences':[],'by_chunk_id':{'c':{'chunk_id':'c','section_id':'s'}}})
        scopes=recovery.split_scope(engine,{'source_chunk_id':'c','core_start':100,'core_end':600})
        self.assertEqual(100,scopes[0]['core_start']);self.assertEqual(600,scopes[-1]['core_end'])
        self.assertEqual(scopes[0]['core_end'],scopes[1]['core_start'])

    def test_complete_bad_output_recovers_locally_and_preserves_candidate_bindings(self):
        from tests import test_streaming_corpus_experiment as fixtures
        case=fixtures.StreamingIntegrationTests(methodName='test_first_source_reaches_agent_before_second_source_construction')
        case.setUp();self.addCleanup(case.doCleanups)
        from ontologyBuild import ontology_candidate
        original=ontology_candidate.normalize_extraction_result
        def simulate_old_schema_rejection(value,chunk):
            if value['candidate_classes'][0]['name']=='Beta':
                raise ValueError('synthetic old whole-response rejection')
            return original(value,chunk)
        with patch.object(ontology_candidate,'normalize_extraction_result',side_effect=simulate_old_schema_rejection):
            output,events,config,services=case._run_two_sources(False,pipeline=True)
        plan=recovery.prepare(output)
        self.assertEqual(1,plan['known_count']);self.assertEqual(0,plan['unresolved_count'])
        before=list(events)
        bindings={str(p):full.read(p) for p in (output/'stream_units').glob('*/extraction_release_binding.json')}
        with patch.object(full,'ROOT',case.root),patch.object(full,'configuration',return_value=config),patch.object(full,'services',return_value=services):
            engine=StreamingExperiment(output)
            result=recovery.repair_known_ontology(engine,plan['known_failed_outputs'][0])
            self.assertEqual('recovered',result['status'])
            recovery.apply_ontology(engine,plan['known_failed_outputs'][0],result)
            recovery.apply_ontology(engine,plan['known_failed_outputs'][0],result)
        self.assertEqual(before,events)
        self.assertEqual(2,len(ReleaseCatalog(output/'releases').current().ontology['classes']))
        self.assertEqual(bindings,{str(p):full.read(p) for p in (output/'stream_units').glob('*/extraction_release_binding.json')})
        self.assertEqual(2,len(engine.all_candidates()))


if __name__=='__main__':unittest.main()
