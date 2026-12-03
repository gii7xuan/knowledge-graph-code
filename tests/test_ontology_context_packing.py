"""Keep mandatory semantics complete while budgeting optional recall and preflight."""
from copy import deepcopy
import json
import unittest

from review_agent.contracts import sha256_json
from review_agent.ontology_context import (COMPACT_VERSION,ContextBudgetError,policy_for,
                                         review_record,select_context)
from review_agent.mapping_preflight import prepare,model_view
from review_agent.ontology_guard import OntologyGuard,load_snapshot
from tests import test_mapping_preflight as fixtures


class OntologyContextPackingTests(unittest.TestCase):
    def setUp(self):
        f=fixtures.MappingPreflightTests('runTest');f.setUp();self.addCleanup(f.doCleanups)
        self.f=f
        self.config={'ontology_context_version':COMPACT_VERSION,'ontology_context':{
            'top_k_properties':3,'max_properties':10,'max_classes':24,'max_chars':20000}}

    def packet(self,settings=None):
        guard=OntologyGuard(load_snapshot(self.f.schema))
        self.f.candidate['ontology_version']=guard.snapshot.ontology_version
        policy=policy_for(settings or self.config)
        context=select_context(guard,self.f.candidate,self.f.bundle,policy)
        return guard,policy,context

    def add_extras(self,size=1800):
        for i in range(8):
            self.f.schema['object_properties']['extra'+str(i)]={'id':'extra'+str(i),'label':'弹丸阻力'+str(i),
                'definition':'弹丸阻力'+('x'*size),'domain':['gun'],'range':['force']}

    def test_projection_keeps_all_constraints_languages_and_unknown_semantics(self):
        row={'id':'r','label':'r','definition':'full definition','description':'full definition',
             'definition_source':'construction provenance','support_count':99,'aliases':['alias'],
             'definitions':[{'language':'en','value':'complete English definition'}],
             'domain':['a','b'],'range':['c'],'domain_semantics':'all','range_semantics':'any',
             'domain_expressions':[{'intersectionOf':['a','b']}],'datatypes':['integer','decimal'],
             'auto_review_blocked':True,'future_semantic_constraint':{'required':True}}
        before=deepcopy(row);projected=review_record(row)
        for key in row.keys()-{'definition_source','support_count','description'}:self.assertEqual(projected[key],row[key])
        self.assertNotIn('definition_source',projected);self.assertNotIn('support_count',projected)
        self.assertNotIn('description',projected);self.assertEqual(row,before)
        row['description']='different substantive definition'
        self.assertEqual(review_record(row)['description'],row['description'])
        hierarchy={'id':'c','parents':['a'],'parent':'different-parent','subclasses':['child']}
        self.assertEqual(review_record(hierarchy,parents=['a'])['parent'],'different-parent')
        self.assertEqual(review_record(hierarchy,parents=['a'])['subclasses'],['child'])

    def test_required_competitors_and_ancestor_closure_survive_tighter_recall(self):
        self.add_extras()
        self.f.candidate['triple']['surface_relation']='受到阻力'
        for item in self.f.schema['classes'].values():item.update(support_count=100,definition_source='build-only')
        before=deepcopy(self.f.schema)
        guard,policy,context=self.packet()
        context,report=prepare(guard,self.f.candidate,self.f.bundle,context,policy,self.f.policy)
        self.assertTrue({'drag','drag_competing'}<={p['id'] for p in context['properties']})
        self.assertEqual({c['id'] for c in context['classes']},{'root','device','gun','force'})
        self.assertEqual(next(p for p in context['properties'] if p['id']=='drag')['domain_semantics'],'all')
        self.assertLessEqual(len(context['properties']),5)  # Two required plus three optional.
        self.assertLessEqual(len(json.dumps(context,ensure_ascii=False))+len(json.dumps(model_view(report),ensure_ascii=False)),20000)
        self.assertTrue(report['judgment_ready']);self.assertFalse(report['global_gap_confirmed'])
        self.assertEqual(before,self.f.schema)
        self.assertFalse(any('support_count' in c for c in context['classes']))

    def test_actual_preflight_size_reduces_extras_beyond_initial_reservation(self):
        self.add_extras(size=5000)
        self.config['ontology_context']['max_chars']=16000
        self.f.candidate['triple']['semantic_context']={'entity_mentions':{'head':{'canonical_entity':'unconfirmed-alias'}}}
        guard,policy,baseline=self.packet()
        baseline,base_report=prepare(guard,self.f.candidate,self.f.bundle,baseline,policy,self.f.policy)
        used=len(json.dumps(baseline,ensure_ascii=False))+len(json.dumps(model_view(base_report),ensure_ascii=False))
        # Grow actual preflight material just beyond the combined budget while
        # leaving enough space once a large optional definition is removed.
        growth=max(1000,16000-used+500)
        self.f.candidate['triple']['semantic_context']['entity_mentions']['head']['canonical_entity']+='a'*growth
        guard,policy,initial=self.packet()
        context,report=prepare(guard,self.f.candidate,self.f.bundle,initial,policy,self.f.policy)
        self.assertLess(context['retrieval']['optional_char_budget'],initial['retrieval']['optional_char_budget'])
        self.assertLess(len(context['properties']),len(initial['properties']))
        self.assertLessEqual(len(json.dumps(context,ensure_ascii=False))+len(json.dumps(model_view(report),ensure_ascii=False)),16000)
        self.assertTrue(report['entities']['head']['aliases_are_unconfirmed'])

    def test_intrinsic_class_overflow_is_diagnosed_not_silently_trimmed(self):
        for i in range(30):self.f.schema['classes']['class'+str(i)]={'id':'class'+str(i),'label':'constraint'+str(i),'definition':'complete'}
        self.f.schema['object_properties']['drag']['domain']=['class'+str(i) for i in range(30)]
        with self.assertRaises(ContextBudgetError) as caught:self.packet()
        details=caught.exception.budget_details
        self.assertGreater(details['classes'],24)
        self.assertLess(details['context_chars'],20000)
        self.assertEqual(details['limits']['max_classes'],24)

    def test_definition_cannot_be_truncated_to_fit_or_implicitly_reclassified_optional(self):
        self.f.schema['object_properties']['drag']['definition']='meaning '*4000
        with self.assertRaises(ContextBudgetError) as caught:self.packet()
        self.assertGreater(caught.exception.budget_details['context_chars'],20000)
        self.assertEqual(self.f.schema['object_properties']['drag']['definition'],'meaning '*4000)

    def test_required_context_plus_preflight_overflow_still_stops(self):
        self.config['ontology_context']['max_chars']=8000
        self.f.candidate['triple']['semantic_context']={'entity_mentions':{'head':{'canonical_entity':'a'*10000}}}
        guard,policy,context=self.packet()
        with self.assertRaises(ContextBudgetError) as caught:
            prepare(guard,self.f.candidate,self.f.bundle,context,policy,self.f.policy)
        self.assertEqual(caught.exception.budget_details['stage'],'mapping_preflight')
        self.assertGreater(caught.exception.budget_details['preflight_chars'],8000)

    def test_legacy_selection_and_catalog_binding_are_preserved(self):
        guard,_,compact=self.packet()
        old=select_context(guard,self.f.candidate,self.f.bundle,policy_for({}))
        self.assertEqual(old['version'],'review_ontology_context_v1')
        self.assertNotIn('optional_char_budget',old['retrieval'])
        self.assertEqual(compact['source_catalog_hash'],old['source_catalog_hash'])
        with self.assertRaisesRegex(ValueError,'requires ontology context v2'):
            select_context(guard,self.f.candidate,self.f.bundle,policy_for({}),optional_char_budget=0)
        self.assertEqual(sha256_json(old),sha256_json(select_context(guard,self.f.candidate,self.f.bundle,policy_for({}))))


class FrozenCompactContextTests(unittest.TestCase):
    def test_full_v8_proposal_validates_and_recovers_original_frozen_context(self):
        from unittest.mock import patch
        from tests import test_field_spec as integration
        from review_agent.llm_clients import LLMResponse
        from review_agent.validators import _judge_validator_once,validator_payload
        from review_agent.validator_contracts import prompt_for
        from review_agent.contracts import proposal_digest
        from review_agent.ontology_context import frozen_context
        fixture=integration.FieldSpecIntegrationTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        _,_,owner,audit,old=fixture.run_case(frequency=False)
        owner.config.update(ontology_context_version=COMPACT_VERSION,
            ontology_context={'top_k_properties':3,'max_properties':10,'max_classes':24,'max_chars':20000},
            validator_prompt_version='triple_validator_v8_compact_v7')
        candidate,bundle=old['candidate'],old['evidence_bundle']
        p=owner._proposal('offline_context_test',candidate,owner.ontology_guard.check(candidate),bundle,1,{})
        voter=owner.validators[0]
        raw=deepcopy(audit['votes'][0]['raw_response'])
        with patch.object(voter['client'],'complete_json',return_value=LLMResponse(raw)) as call:
            vote=_judge_validator_once(voter,p)
        self.assertEqual(vote['response_status'],'ok',vote)
        self.assertEqual(call.call_count,1)
        self.assertEqual(validator_payload(p,voter)['ontology_context']['version'],COMPACT_VERSION)
        self.assertEqual(frozen_context(old),old['ontology_context'])
        self.assertEqual(frozen_context(p),p['ontology_context'])
        self.assertNotEqual(p['ontology_context_policy_hash'],old['ontology_context_policy_hash'])
        self.assertTrue(prompt_for(old));self.assertTrue(prompt_for(p))
        tampered=deepcopy(p)
        tampered['ontology_context_policy']['optional_context_fraction']=0.99
        tampered['ontology_context_policy_hash']=sha256_json(tampered['ontology_context_policy'])
        tampered['ontology_context']['policy_hash']=tampered['ontology_context_policy_hash']
        tampered['ontology_context_hash']=sha256_json(tampered['ontology_context'])
        tampered['proposal_digest']=proposal_digest(tampered)
        with self.assertRaisesRegex(ValueError,'compact ontology policy mismatch'):frozen_context(tampered)


if __name__=='__main__':unittest.main()
