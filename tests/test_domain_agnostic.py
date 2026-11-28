"""Domain independence and source fidelity; all clients are offline fixtures."""
import builtins
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from document.hierarchy_index import build_document_index,split_markdown_text
from evidence.units import classify_quote,source_blocks,can_support
from ontologyBuild.config import OntologyPipelineConfig,public_config
from ontologyBuild.directory_guided_builder import (build_module_index,clean_term,generate_candidates,
    content_chunks,property_literal,quantity_candidates,read_markdown)
from ontologyBuild.candidate_quality import is_fragment_name
from ontologyBuild.domain_context import empty_ontology,domain_of
from ontologyBuild.ontology_normalizer import is_instance_like,canonical_relation_name

ROOT=Path(__file__).resolve().parents[1]


class DomainNeutralTests(unittest.TestCase):
    def folder(self):
        folder=(ROOT/'outputs'/('domain-neutral-test-'+uuid4().hex)).resolve();folder.mkdir(parents=True)
        def cleanup():
            assert folder.parent==(ROOT/'outputs').resolve() and folder.name.startswith('domain-neutral-test-')
            shutil.rmtree(folder)
        self.addCleanup(cleanup)
        return folder

    def test_modules_follow_actual_headings_in_unrelated_domains(self):
        for doc,title in [('a','算法与数据结构'),('b','细胞与代谢'),('c','契约与义务')]:
            chunks=split_markdown_text('# '+title+'\n来源正文。',doc)
            modules=build_module_index(chunks)
            self.assertEqual('文档知识本体',modules['ontology_name'])
            self.assertTrue(all(title in m['name'] for m in modules['modules']))
            self.assertTrue(all(not m['keywords'] for m in modules['modules']))
            self.assertTrue(all(c['directory_role']=='module_partition' for c in modules['chunks'].values()))

    def test_explicit_module_hints_are_scoped_to_the_call(self):
        chunks=split_markdown_text('# Shared Topic\nA source definition.','source')
        custom=build_module_index(chunks,ontology_name='Caller title',module_rules=[{'name':'Caller group','keywords':['Shared']}])
        self.assertEqual('Caller group',custom['modules'][0]['name'])
        self.assertEqual('Caller title',custom['ontology_name'])
        self.assertNotEqual('Caller group',build_module_index(chunks)['modules'][0]['name'])

    def test_letters_digits_and_symbols_are_not_instance_or_fragment_proof(self):
        for term in ['IPv6','CD4','RFC 9110','3D模型','维生素B12','std::map<Key, Value>','forward error correction','set_value','包含关系','自由基','测量对象']:
            self.assertFalse(is_instance_like(term),term)
            self.assertFalse(is_fragment_name(term,from_body=True),term)
            self.assertEqual(term,clean_term(term))
        self.assertTrue(is_instance_like('编号: sample-12'))

    def test_relation_labels_do_not_acquire_a_default_domain_interpretation(self):
        for label in ['包括','包含','决定','contains','binds']:
            self.assertEqual(label,canonical_relation_name(label))

    def test_explicit_values_determine_types_and_missing_values_stay_unknown(self):
        for text,name,kind in [('队列的容量为16。','容量','integer'),('样本的标识为"AB-12"。','标识','string'),
                               ('实验的状态为true。','状态','boolean'),('记录的日期为2026-11-23。','日期','date'),
                               ('测量对象的数值为2.5。','数值','float')]:
            self.assertEqual(kind,property_literal(text,name)[0])
            self.assertIn(name,[n for n,_ in quantity_candidates(text)])
        self.assertEqual((None,None),property_literal('对象的速度影响测量结果。','速度'))
        chunks=split_markdown_text('# 对象属性\n对象的速度影响测量结果。','measurement')
        generated=generate_candidates(chunks,build_module_index(chunks))
        row=next(x for x in generated['candidate_datatype_properties'] if x['name']=='速度')
        self.assertIsNone(row['range_datatype'])

    def test_all_chunks_and_appendices_survive_without_first_chapter_cutoff(self):
        chunks=[{'chunk_id':str(i),'breadcrumb_path':heading} for i,heading in enumerate(
            ['第一章 基础','第一章 基础 > 第一节','第一章 基础 > 第二节','第二章 应用','参考文献','附录 > 数据表'])]
        self.assertEqual(['0','1','2','3','5'],[c['chunk_id'] for c in content_chunks(chunks)])

    def test_source_readers_preserve_identifiers_fences_and_spacing(self):
        folder=self.folder();p=folder/'source.md';source='# Definitions\n```text\n# not a section\nfoo_bar = A < B\n```\n'
        p.write_bytes(source.encode('utf-8'))
        from ontologyBuild.ontology_candidate import read_markdown as read_candidates
        self.assertEqual(source,read_markdown(p));self.assertEqual(source,read_candidates(p))

    def test_structured_evidence_is_complete_and_exactly_located(self):
        source='# Source\nA scoped example follows.\n```text\n# not a heading\nfoo_bar = 2\n\nreturn foo_bar\n```\nOutside the example.\n'
        index=build_document_index(split_markdown_text(source,'structured'))
        blocks=source_blocks(index);code=[b for b in blocks if b['block_type']=='code']
        self.assertEqual(1,len(code))
        self.assertEqual(source[code[0]['document_start']:code[0]['document_end']],code[0]['text'])
        self.assertIn('return foo_bar',code[0]['text'])
        self.assertTrue(can_support({'anchor_valid':True,'quote':code[0]['text']}))
        self.assertFalse(can_support({'anchor_valid':True,'quote':'```text\nreturn foo_bar'}))
        self.assertEqual('code_fragment',classify_quote('```')['block_type'])

    def test_partial_structured_evidence_links_to_a_new_full_block(self):
        from evidence.hierarchical_retriever import document_sentence_evidence
        from evidence.verification import make_evidence_bundle
        from extract_triplets.candidate_contract import normalize_candidate
        from extract_triplets.pipeline_v4 import source_scope
        from evidence.units import enrich_bundle
        source='# Source\nA scoped example.\n```text\nfoo_bar = 2\nreturn foo_bar\n```\n'
        index=build_document_index(split_markdown_text(source,'code_scope'))
        chunk=index['chunks'][0];start=source.index('foo_bar = 2');end=start+len('foo_bar = 2')
        item=document_sentence_evidence(index,{'document_start':start,'document_end':end,'text':source[start:end],
            'section_id':chunk['section_id'],'sentence_id':None},'test_fragment')
        candidate=normalize_candidate({'head':'foo_bar','surface_relation':'has value in example','tail':'2'},index=index,
            scope=source_scope(index,chunk),ontology=empty_ontology(),release_binding={},run_id='test',ordinal=0,prompt_hash='test')
        result=enrich_bundle(make_evidence_bundle([item],[]),index,candidate)
        fragment=next(e for e in result['items'] if e['evidence_id']==item['evidence_id'])
        self.assertEqual(source[start:end],fragment['quote'])
        self.assertEqual('code_fragment',fragment['block_type']);self.assertFalse(can_support(fragment))
        full=next(e for e in result['items'] if e['block_type']=='code')
        self.assertNotEqual(fragment['evidence_id'],full['evidence_id'])
        self.assertEqual(source[full['start']:full['end']],full['quote'])

    def test_appendix_content_is_eligible_in_any_language(self):
        from ontologyBuild.document_preprocessor import classify_chunk
        for heading in ['附录','附录 > 数据表','Appendix A > Declarations']:
            self.assertEqual('include',classify_chunk({'breadcrumb_path':heading,'content':'来源中的有效定义。'})[0])

    def test_configuration_has_no_default_subject_and_records_explicit_metadata(self):
        self.assertEqual('mock',OntologyPipelineConfig('mock').extraction_engine)
        from_env=OntologyPipelineConfig.from_env({'ONTOLOGY_EXTRACTION_ENGINE':'mock'})
        self.assertEqual('',from_env.domain);self.assertFalse(from_env.module_rules)
        config=OntologyPipelineConfig.from_env({'ONTOLOGY_EXTRACTION_ENGINE':'mock','ONTOLOGY_DOMAIN':'corpus_a',
            'ONTOLOGY_NAME':'Caller title','ONTOLOGY_MODULE_RULES':'[{"name":"Topic","keywords":["Heading"]}]'})
        self.assertEqual('corpus_a',public_config(config)['domain'])
        self.assertEqual('Topic',public_config(config)['module_rules'][0]['name'])
        with self.assertRaises(ValueError):OntologyPipelineConfig.from_env({'ONTOLOGY_MODULE_RULES':'[{"name":"invalid"}]'})

    def test_importing_bootstrap_does_not_create_files_or_preload_classes(self):
        original_open=builtins.open
        def guarded_open(path,mode='r',*args,**kwargs):
            if any(m in mode for m in ('w','a','x','+')):raise AssertionError('import attempted a write')
            return original_open(path,mode,*args,**kwargs)
        spec=importlib.util.spec_from_file_location('domain_neutral_bootstrap',ROOT/'ontology/build_ontology.py')
        module=importlib.util.module_from_spec(spec)
        with patch('builtins.open',guarded_open):spec.loader.exec_module(module)
        self.assertEqual(empty_ontology(),module.build_draft())
        self.assertEqual('new',module.build_draft(empty_ontology(),domain='new')['domain'])
        base={'domain':'custom','classes':{'C':{'id':'C','label':'Caller class'}},'object_properties':{},'data_properties':{}}
        before=deepcopy(base);self.assertEqual(base,module.build_draft(base));self.assertEqual(before,base)
        with self.assertRaises(ValueError):module.build_draft(base,domain='other')

    def test_ontology_pipeline_in_unrelated_domains_uses_only_current_source(self):
        from ontologyBuild import pipeline
        folder=self.folder()
        for subject,term in [('computing','二叉树'),('biology','细胞'),('economics','净现值')]:
            source=folder/(subject+'.md');source.write_bytes(('# '+term+'\n'+term+'是指本文明确讨论的一类概念。\n').encode('utf-8'))
            config=OntologyPipelineConfig.from_env({'ONTOLOGY_EXTRACTION_ENGINE':'mock','ONTOLOGY_MODEL':'offline',
                'ONTOLOGY_BASE_POLICY':'draft','ONTOLOGY_DOMAIN':subject})
            with patch.object(pipeline,'RUNS_DIR',folder/subject),patch.object(pipeline,'CURRENT_POINTER_PATH',folder/(subject+'-current.json')):
                manifest=pipeline.run_ontology_pipeline(source,config,base_ontology_path=folder/'missing.json',write_compatibility=False)
            base=json.loads(Path(manifest['input_snapshot']['ontology']['path']).read_text(encoding='utf-8'))
            self.assertEqual(subject,domain_of(base))
            self.assertEqual(1,manifest['candidate_counts']['candidate_classes'])
            self.assertEqual(subject,manifest['config']['domain'])

    def test_standalone_consistency_checker_consumes_only_explicit_caller_data(self):
        import subprocess,sys
        folder=self.folder();source=folder/'input.json';output=folder/'report.json'
        source.write_bytes(json.dumps({'triples':[],'ontology':empty_ontology('caller_domain')}).encode('utf-8'))
        result=subprocess.run([sys.executable,'-X','utf8','-B','-m','ontologyBuild.consistency_checker',
            '--input',str(source),'--output',str(output)],cwd=ROOT,capture_output=True,text=True,encoding='utf-8')
        self.assertEqual(0,result.returncode,result.stderr)
        self.assertEqual(0,json.loads(output.read_text(encoding='utf-8'))['summary']['total_triples'])

    def test_triple_prompt_takes_domain_and_schema_from_the_current_ontology(self):
        from extract_triplets.pipeline_v4 import extract_source_scope,source_scope
        calls=[]
        def create(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"triplets":[],"coverage_status":"complete"}'),finish_reason='stop')],usage=None)
        client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        for domain in ['computing','biology','custom']:
            index=build_document_index(split_markdown_text('# 来源\n本文定义对象。',domain))
            extract_source_scope(source_scope(index,index['chunks'][0]),index=index,ontology=empty_ontology(domain),llm_client=client,model='offline',settings={'request_attempts':1})
            payload=json.loads(calls[-1]['messages'][1]['content'])
            self.assertEqual(domain,payload['domain'])
            self.assertFalse(payload['subontology']['class_list'])


if __name__=='__main__':unittest.main()
