"""Lean source packets retain exact anchors and checked ontology constraints."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from review_agent.contracts import sha256_json
from review_agent.evidence_selection import (POLICY,initial,select,needs_more_source)
from review_agent.input_delivery import LEAN_POLICY,project,unpack
from review_agent.ontology_context import (LEAN_VERSION,COMPACT_VERSION,policy_for,select_context,ContextBudgetError)
from review_agent.ontology_guard import OntologyGuard,load_snapshot
from tests.test_admission_graph_sync import AdmissionFixture


class LeanEvidenceTests(unittest.TestCase):
    def fixture(self,text=None,quote=None):
        folder=Path(__file__).resolve().parents[1]/'runs/_test_lean_review'/uuid4().hex
        f=AdmissionFixture(folder,text=text);self.addCleanup(shutil.rmtree,folder)
        c=f.candidate(evidence_quote=quote)
        return f,c

    def test_small_initial_packet_preserves_original_span_and_filters_headings(self):
        f,c=self.fixture(text='# 文件目录\nA connects B. A is a device. B is a device.\n# Contents\n')
        bundle=initial(c,f.index)
        self.assertLessEqual(len(bundle['items']),4)
        self.assertLessEqual(sum(len(e['quote']) for e in bundle['items']),2400)
        self.assertTrue(all(len(e['quote'])<=400 and e['anchor_valid'] for e in bundle['items']))
        self.assertTrue({e['evidence_id'] for e in c['evidence_items']}<={e['evidence_id'] for e in bundle['items']})
        self.assertFalse(any(e['quote'].lstrip().startswith('#') for e in bundle['items']))
        self.assertTrue(any('connects' in e['quote'] for e in bundle['items']))

    def test_long_prose_splits_only_at_sentence_boundaries_with_new_exact_ids(self):
        quote=('If the switch is enabled, A connects B and preserves the condition. '*5).strip()
        quote+=' '+('This definition keeps the original direction and qualifier unchanged. '*5).strip()
        f,c=self.fixture(text=quote,quote=quote)
        bundle=initial(c,f.index)
        self.assertNotIn('selection_error',bundle,bundle)
        pieces=sorted([e for e in bundle['items'] if e.get('split_from_evidence_id')],key=lambda e:e['start'])
        self.assertGreater(len(pieces),1)
        self.assertEqual(''.join(e['quote'] for e in pieces),quote)
        self.assertTrue(all(len(e['quote'])<=400 and e['anchor_valid'] for e in pieces))
        self.assertFalse({e['evidence_id'] for e in c['evidence_items']} & {e['evidence_id'] for e in pieces})
        text=f.index['source_snapshot']['canonical_text']
        self.assertTrue(all(text[e['start']:e['end']]==e['quote'] for e in pieces))

    def test_oversize_atomic_formula_is_not_cut_into_false_support(self):
        quote='$$'+('x+y='*120)+'0$$'
        f,c=self.fixture(text=quote,quote=quote)
        bundle=initial(c,f.index)
        self.assertEqual(bundle['items'],[])
        self.assertEqual(bundle['selection_error']['code'],'REQUIRED_EVIDENCE_EXCEEDS_BOUND')
        self.assertFalse(bundle['selection_report']['source_text_truncated'])

    def test_protected_evidence_cannot_be_evicted_to_make_a_small_packet(self):
        f,c=self.fixture()
        bundle=initial(c,f.index)
        old={e['evidence_id'] for e in bundle['items']}
        again=select(c,f.index,bundle,protected_ids=old,initial=False)
        self.assertTrue(old<={e['evidence_id'] for e in again['items']})
        impossible=select(c,f.index,bundle,protected_ids=old|{'missing_counter'},initial=False)
        self.assertEqual(impossible['items'],[])
        self.assertIn('missing_counter',impossible['selection_error']['evidence_ids'])

    def test_model_projection_is_three_fields_and_cannot_modify_frozen_local_provenance(self):
        f,c=self.fixture();bundle=initial(c,f.index)
        payload={'candidate':c,'evidence':bundle['items'],'allowed_evidence_ids':[e['evidence_id'] for e in bundle['items']]}
        before=deepcopy(payload)
        wire=unpack(project(payload,LEAN_POLICY))
        self.assertTrue(all(set(e)=={'evidence_id','section','quote'} for e in wire['evidence']))
        self.assertEqual([e['quote'] for e in wire['evidence']],[e['quote'] for e in bundle['items']])
        self.assertEqual(payload,before)
        self.assertEqual(unpack(project({'evidence':[{'evidence_id':'big','quote':'x'*4500}]},LEAN_POLICY))['evidence'][0]['quote'],'x'*4500)
        with self.assertRaises(ValueError):project({'evidence':[{'evidence_id':'big','quote':'x'*4501}]},LEAN_POLICY)

    def test_only_explicit_semantic_evidence_insufficiency_requests_more_source(self):
        self.assertFalse(needs_more_source([{'response_status':'output_incomplete','requested_context':{'scope':'same_section'}}]))
        self.assertFalse(needs_more_source([{'response_status':'ok','dimensions':{'mapping':{'status':'unassigned'}}}]))
        self.assertTrue(needs_more_source([{'response_status':'ok','dimensions':{'evidence_sufficiency':{'status':'unknown'}}}]))

    def test_long_identifier_pool_and_shared_claim_expression_are_lossless(self):
        from review_agent.input_delivery import pack
        identity='class_'+('abcdef'*9)
        source={'rows':[{'type':identity,'allowed':[identity]} for _ in range(12)]}
        wire=pack(source,pool_short_strings=True)
        self.assertEqual(unpack(wire),source)
        self.assertLess(len(json.dumps(wire)),len(json.dumps(source)))
        expression={'head':'A','surface_relation':'connects','tail':'B','qualifiers':{'condition':'if enabled'}}
        payload={'evidence':[],'claim_review_context':{'candidate_hash':'hash','targets':[
            {'check':c,'claim_id':c,'expression':expression,'question':c+' question'} for c in ('source','mapping')]}}
        result=unpack(project(payload,LEAN_POLICY))['claim_review_context']
        self.assertEqual(result['shared_expression'],expression)
        self.assertEqual([t['question'] for t in result['targets']],['source question','mapping question'])
        self.assertFalse(any('claim_id' in t or 'expression' in t for t in result['targets']))

    def test_new_projection_preserves_ids_and_legacy_policy_remains_replayable(self):
        from review_agent.input_delivery import (LEGACY_LEAN_POLICY,LEGACY_LEAN_VERSION,
            LEAN_VERSION,policy_for as delivery_policy,enabled)
        identity='object_property_'+('abcdef'*9)
        payload={'evidence':[],'rows':[{'id':identity,'label':str(i)} for i in range(12)]}
        wire=project(payload,LEAN_POLICY)
        self.assertEqual(wire,payload)
        legacy=project(payload,LEGACY_LEAN_POLICY)
        self.assertIn('shared_values',legacy)
        self.assertEqual(unpack(legacy),payload)
        config={'validator_contract_version':'validator_response_v8','review_input_delivery':LEGACY_LEAN_VERSION}
        self.assertEqual(delivery_policy(config),LEGACY_LEAN_POLICY)
        self.assertEqual(delivery_policy({**config,'review_input_delivery':LEAN_VERSION}),LEAN_POLICY)
        self.assertTrue(enabled({'review_input_policy':LEGACY_LEAN_POLICY,
            'review_input_policy_hash':sha256_json(LEGACY_LEAN_POLICY)}))
        with self.assertRaises(ValueError):project({'evidence':[{'evidence_id':'E','quote':'x'*3001}]},LEGACY_LEAN_POLICY)
        from review_agent.dispute_review import input_budget_status
        proposal={'review_input_policy':LEAN_POLICY,'evidence_bundle':{'items':[{'quote':'x'*4000}]}}
        self.assertFalse(input_budget_status(proposal,{})['exceeded'])
        proposal['review_input_policy']=LEGACY_LEAN_POLICY
        self.assertTrue(input_budget_status(proposal,{})['exceeded'])


class LeanOntologyTests(unittest.TestCase):
    def test_large_ancestor_graph_uses_exact_verified_paths_and_complete_direct_definitions(self):
        classes={'C0':{'id':'C0','label':'root','definition':'Root class.'}}
        for i in range(1,32):
            classes['C'+str(i)]={'id':'C'+str(i),'label':'class'+str(i),'definition':'A complete class definition.',
                'parents':['C'+str(i-1)]}
        schema={'classes':classes,'object_properties':{'R':{'id':'R','label':'connects',
            'definition':'A complete connection definition.','domain':['C0'],'range':['C0'],
            'provenance':{'text':'construction metadata'*1000},'examples':['Semantic example must survive.']}},
            'application_profile':{'constraint_semantics':'allowed_any'}}
        guard=OntologyGuard(load_snapshot(schema))
        c={'triple':{'head':'A','tail':'B','head_type':'C31','tail_type':'C31','relation_id':'R','tail_kind':'entity'},
           'ontology_version':guard.snapshot.ontology_version}
        old=policy_for({'ontology_context_version':COMPACT_VERSION,'ontology_context':{'max_classes':24}})
        with self.assertRaises(ContextBudgetError):select_context(guard,c,{'items':[]},old)
        policy=policy_for({'ontology_context_version':LEAN_VERSION})
        packet=select_context(guard,c,{'items':[]},policy)
        self.assertEqual({r['id'] for r in packet['classes']},{'C0','C31'})
        self.assertEqual(packet['properties'][0]['definition'],schema['object_properties']['R']['definition'])
        from review_agent.ontology_context import review_record
        self.assertEqual(review_record(schema['object_properties']['R'],lean=True)['examples'],
                         schema['object_properties']['R']['examples'])
        self.assertNotIn('provenance',packet['properties'][0])
        for proof in packet['hierarchy_checks']:
            self.assertEqual(proof['status'],'subclass')
            self.assertEqual(proof['path'],guard.hierarchy_path('C31','C0'))
            self.assertTrue(all(b in guard.parents[a] for a,b in zip(proof['path'],proof['path'][1:])))
        self.assertEqual(packet['hierarchy_source_hash'],sha256_json({k:sorted(v) for k,v in guard.parents.items()}))
        self.assertLessEqual(len(json.dumps(packet,ensure_ascii=False)),8000)
        self.assertIn('provenance',schema['object_properties']['R'])

    def test_union_keeps_the_full_constraint_list_and_one_complete_positive_witness(self):
        classes={f'C{i}':{'id':f'C{i}','label':f'class{i}','definition':f'Full definition {i}.'} for i in range(50)}
        schema={'classes':classes,'object_properties':{'R':{'id':'R','label':'connects',
            'definition':'Full relation meaning.','domain':list(classes),'range':list(classes)}},
            'application_profile':{'constraint_semantics':'allowed_any'}}
        guard=OntologyGuard(load_snapshot(schema))
        c={'triple':{'head':'A','tail':'B','head_type':'C49','tail_type':'C49','relation_id':'R'},
           'ontology_version':guard.snapshot.ontology_version}
        packet=select_context(guard,c,{'items':[]},policy_for({'ontology_context_version':LEAN_VERSION}))
        self.assertEqual(packet['properties'][0]['domain'],list(classes))
        self.assertEqual(packet['properties'][0]['range'],list(classes))
        self.assertEqual({v['id'] for v in packet['classes']},{'C49'})
        self.assertTrue(all(p['allowed_type']=='C49' and p['checked_allowed_count']==50 for p in packet['hierarchy_checks']))
        strict=deepcopy(schema)
        strict['object_properties']['R']['domain_semantics']='all'
        strict_guard=OntologyGuard(load_snapshot(strict))
        with self.assertRaises(ContextBudgetError):
            select_context(strict_guard,{**c,'ontology_version':strict_guard.snapshot.ontology_version},
                {'items':[]},policy_for({'ontology_context_version':LEAN_VERSION}))
        with self.assertRaisesRegex(ValueError,'candidate-bound ontology'):
            select_context(strict_guard,c,{'items':[]},policy_for({'ontology_context_version':LEAN_VERSION}))


class LeanIntegrationTests(unittest.TestCase):
    def test_planner_handoff_verifies_the_full_seed_then_applies_the_frozen_bound(self):
        from review_agent.orchestrator import ReviewOrchestrator
        from review_agent.runtime import AgentRuntime
        from review_agent.input_delivery import LEAN_VERSION as delivery_version
        from review_agent.evidence_selection import VERSION as evidence_version
        f,c=LeanEvidenceTests.fixture(self)
        seed=initial(c,f.index);before=deepcopy(seed)
        config={'mode':'shadow','validator_contract_version':'validator_response_v8',
            'validator_prompt_version':'triple_validator_v8_compact_v7','review_input_delivery':delivery_version,
            'review_evidence_selection':evidence_version,'ontology_context_version':LEAN_VERSION,
            'planner':{'enabled':False},'consensus':{'committee_size':3,'required_votes':3,'minimum_distinct_families':3}}
        owner=ReviewOrchestrator(f.repo,OntologyGuard(load_snapshot(f.release.ontology)),[],config=config)
        runtime=AgentRuntime(owner)
        runtime.initialize(c['candidate_id'],1,f.index,{'initial_evidence_bundle':seed})
        self.assertEqual(seed,before)
        self.assertEqual({e['evidence_id'] for e in seed['items']},{e['evidence_id'] for e in runtime.state.bundle['items']})
        altered=deepcopy(seed);altered['selection_report']['quote_chars']+=1
        with self.assertRaisesRegex(ValueError,'bounded evidence handoff'):
            AgentRuntime(owner).initialize(c['candidate_id'],1,f.index,{'initial_evidence_bundle':altered})

    def test_real_validator_path_uses_three_small_packets_and_does_not_retrieve_for_mapping(self):
        from review_agent.orchestrator import ReviewOrchestrator
        from review_agent.llm_clients import MockLLMClient
        from review_agent.response_contract_v7 import CHECK_NAMES
        from review_agent.input_delivery import LEAN_VERSION as delivery_version
        from review_agent.evidence_selection import VERSION as evidence_version
        f,c=LeanEvidenceTests.fixture(self)
        def respond(wire):
            payload=unpack(wire);eid=payload['allowed_evidence_ids'][0]
            dims={n:{'status':'pass','evidence_ids':[eid],'note':'MOCK checked source','issue_code':None} for n in CHECK_NAMES}
            dims['triple_support']['status']='supported';dims['knowledge_scope']['status']='general'
            dims['mapping'].update(status='unassigned',relation_id=None,competing_relation_ids=[])
            return {'dimensions':dims,'expression_findings':[],
                'evidence_assessments':[{'evidence_id':e,'role':'support' if e==eid else 'context','note':'MOCK role'} for e in payload['allowed_evidence_ids']],
                'primary_evidence_ids':[eid],'counterevidence_reviewed_ids':[],
                'requested_context':None,'suggested_revision':None}
        voters=[{'id':s,'model_id':s,'model_family':s,'client':MockLLMClient(respond,model_id=s,model_family=s)} for s in 'abc']
        config={'mode':'shadow','validator_contract_version':'validator_response_v8',
            'validator_prompt_version':'triple_validator_v8_compact_v7','review_input_delivery':delivery_version,
            'review_evidence_selection':evidence_version,'ontology_context_version':LEAN_VERSION,
            'mapping_preflight':{'enabled':True},'planner':{'enabled':False},
            'consensus':{'committee_size':3,'required_votes':3,'minimum_distinct_families':3,'max_rounds':2},
            'budget':{'max_llm_calls_per_candidate':3,'max_retries_per_request':0,'total_timeout_seconds':60}}
        owner=ReviewOrchestrator(f.repo,OntologyGuard(load_snapshot(f.release.ontology)),voters,config=config)
        with patch('review_agent.orchestrator.retrieve_more',side_effect=AssertionError('mapping uncertainty must not trigger source retrieval')):
            result=owner.audit_candidate(c['candidate_id'],1,f.index)
        audit=f.repo.get_audit(c['candidate_id'],result['audit_id'])
        self.assertEqual([len(v['client'].calls) for v in voters],[1,1,1])
        self.assertTrue(all(v['response_status']=='ok' for v in audit['votes']),audit['votes'])
        self.assertEqual(len(audit['rounds']),1)
        self.assertEqual(audit['rounds'][0]['evidence_selection_policy'],POLICY)
        for voter in voters:
            payload=unpack(voter['client'].calls[0])
            self.assertTrue(all(set(e)=={'evidence_id','section','quote'} for e in payload['evidence']))
            self.assertLessEqual(sum(len(e['quote']) for e in payload['evidence']),2400)


if __name__=='__main__':unittest.main()
