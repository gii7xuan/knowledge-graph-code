import json,unittest,shutil
from uuid import uuid4
from pathlib import Path
from document.hierarchy_index import build_document_index,split_markdown_text,persist_document_index,load_document_index
from document.snapshot import read_snapshot
from document.bound_parent_source import stage,context
from evidence.hierarchical_retriever import document_sentence_evidence,retrieve_more
from evidence.verification import make_evidence_bundle,verify_evidence_bundle


class ParentSourceTests(unittest.TestCase):
    def setUp(self):
        root=Path(__file__).resolve().parents[1]/'outputs'
        folder=(root/('parent-source-test-'+uuid4().hex)).resolve();assert folder.is_relative_to(root.resolve())
        folder.mkdir();self.addCleanup(shutil.rmtree,folder);self.folder=folder
        path=folder/'book.md';path.write_text('# Physics\nA causes B.\nA only causes B under condition C.\n',encoding='utf-8')
        snap=read_snapshot(path,'book');self.parent_text=snap['canonical_text']
        child=build_document_index(split_markdown_text('# Excerpt\nA causes B.\n','excerpt',1800,0))
        child_path=persist_document_index(child,folder/'excerpt.json')
        sentence=next(s for s in child['sentences'] if s['text']=='A causes B.')
        e=document_sentence_evidence(child,sentence);start=self.parent_text.index(e['quote'])
        self.candidate={'candidate_id':'c','revision':1,'document_id':child['document_id'],'document_version':child['document_version'],
            'source_index_hash':child['index_content_hash'],'source_chunk_id':child['chunks'][0]['chunk_id'],
            'triple':{'head':'A','surface_relation':'causes','tail':'B'},'evidence_items':[e],
            'original_source_anchors':[{'parent_path':str(path),'source_group_id':'book','parent_document_version':snap['document_version'],
                'evidence_id':e['evidence_id'],'start':start,'end':start+len(e['quote']),'quote':e['quote']}]}
        self.evidence=e
        samples,assets=stage([{'candidate':self.candidate,'document_index_path':str(child_path)}],folder/'indexes',allowed_source_root=folder)
        self.index_path=samples[0]['document_index_path'];self.index=load_document_index(self.index_path,self.candidate['source_index_hash'],require_verified=True)

    def test_finds_missing_condition_in_parent_and_does_not_inflate_document_count(self):
        found=retrieve_more(self.candidate,self.index,{'scope':'current_chunk','query':'condition C','limit':6},[])
        self.assertTrue(any('condition C' in e['quote'] for e in found['items']))
        checked=verify_evidence_bundle(make_evidence_bundle([self.evidence,*found['items']],[]),self.index,self.candidate)
        self.assertFalse(checked.get('rejected_items'));self.assertEqual(checked['independent_document_count'],1)
        self.assertEqual(self.index['index_content_hash'],self.candidate['source_index_hash'])
        rows,items=context(self.index,self.evidence,0,1)
        self.assertTrue(any('condition C' in e['quote'] for e in items))

    def test_unavailable_scope_and_forged_parent_quote_are_explicit(self):
        found=retrieve_more(self.candidate,self.index,{'scope':'same_section','query':'condition C','limit':6},[])
        self.assertEqual(found['retrieval_scope_status'],'unavailable')
        found=retrieve_more(self.candidate,self.index,{'scope':'current_chunk','query':'condition C','limit':6},[])
        item=found['items'][0];item['quote']='A always causes B.'
        checked=verify_evidence_bundle(make_evidence_bundle([item],[]),self.index,self.candidate)
        self.assertEqual(checked['items'],[]);self.assertTrue(checked['rejected_items'])

    def test_tampered_parent_index_fails_before_retrieval(self):
        path=Path(self.index.parent_binding['parent_index_path']);path.write_text(path.read_text(encoding='utf-8')+' ',encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'parent source index changed'):load_document_index(self.index_path)


if __name__=='__main__':unittest.main()
