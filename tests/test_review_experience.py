"""Annotation learning changes future demonstrations, never current source truth."""
from copy import deepcopy
import json,shutil,unittest
from pathlib import Path
from uuid import uuid4

from review_agent.experience import ExperienceStore,make_case,learn_feedback,learn_annotation,retrieve
from review_agent.contracts import sha256_json


class ExperienceTests(unittest.TestCase):
    def setUp(self):
        root=Path(__file__).resolve().parents[1]/'outputs'
        self.folder=(root/('experience-test-'+uuid4().hex)).resolve();assert self.folder.is_relative_to(root.resolve())
        self.folder.mkdir();self.addCleanup(shutil.rmtree,self.folder)
        self.store=ExperienceStore(self.folder/'experience.sqlite3')
        self.candidate={'candidate_id':'teacher','revision':1,'document_id':'training','ontology_release_id':'ontology',
            'triple':{'head':'实际流体的流动','surface_relation':'不符合','tail':'式(3.9)',
                'qualifiers':{'polarity':'negative'},'qualifier_status':{'polarity':'extracted'}}}
        self.bundle={'evidence_hash':'packet','items':[{'evidence_id':'teacher-evidence','anchor_valid':True,
            'source_anchor_kind':'document_span','quote':'实际流体有机械能损失，不符合式(3.9)。','content_type':'body'}]}
        self.labels={'source_support':'supported','expression_status':'faithful','mapping_status':'unassigned',
            'schema_coverage':'unresolved','knowledge_scope':'general','admission_preference':'include'}

    def case(self,source='gpt_preannotation',annotation_id='a',**overrides):
        return make_case(self.candidate,self.bundle,{**self.labels,**overrides},label_source=source,
            annotation_id=annotation_id,note='关系未映射不等于原句错误。应按原文保留否定关系。',evidence_ids=['teacher-evidence'])

    def query(self):
        candidate=deepcopy(self.candidate);candidate['candidate_id']='new-flow'
        candidate['triple']['tail']='式(7.2)';return candidate

    def test_persistence_idempotency_self_exclusion_and_similar_case_retrieval(self):
        case=self.case();first=self.store.add(case);snapshot=self.store.snapshot()
        self.assertFalse(self.store.add(case)['inserted'])
        reopened=ExperienceStore(self.store.path)
        self.assertEqual(reopened.snapshot(),snapshot)
        self.assertEqual(reopened.lookup(self.candidate)['cases'],[])
        result=reopened.lookup(self.query())
        self.assertEqual(result['cases'][0]['case_id'],first['case_id'])
        self.assertIn('formula_reference',result['cases'][0]['matched_features'])
        self.assertEqual(result['cases'][0]['annotator_labels']['mapping_status'],'unassigned')
        self.assertFalse(result['cases'][0]['human_confirmed'])
        self.assertFalse(result['cases'][0]['formal_mapping_reusable'])

    def test_human_correction_overrides_gpt_while_a_frozen_snapshot_stays_fixed(self):
        self.store.add(self.case(source_support='contradicted'));before=self.store.snapshot()
        self.store.add(self.case('human_confirmed','human1'))
        self.store.add(self.case('gpt_preannotation','newer-ai',source_support='contradicted'))
        current=self.store.lookup(self.query())['cases'][0]
        self.assertTrue(current['human_confirmed']);self.assertEqual(current['annotator_labels']['source_support'],'supported')
        frozen=self.store.lookup(self.query(),snapshot=before)['cases'][0]
        self.assertEqual(frozen['annotator_labels']['source_support'],'contradicted')

    def test_unknown_stays_unknown_and_a_scope_rejection_does_not_make_a_false_fact(self):
        self.store.add(self.case(source_support='unresolved',admission_preference='exclude'))
        row=self.store.lookup(self.query())['cases'][0]
        self.assertEqual(row['annotator_labels']['source_support'],'unresolved')
        self.assertEqual(row['annotator_labels']['admission_preference'],'exclude')
        self.assertNotIn('valid_for_kg',row['annotator_labels'])

    def test_scope_teacher_source_and_byte_limits_are_enforced(self):
        self.store.add(self.case())
        self.assertEqual(self.store.lookup(self.query(),allow_gpt_reference=False)['cases'],[])
        self.assertEqual(self.store.lookup(self.query(),scope={'mode':'restricted','allowed_document_ids':[]})['cases'],[])
        self.assertEqual(self.store.lookup(self.query(),max_bytes=10)['cases'],[])
        config={'memory':{'enabled':False,'experience':{'enabled':True,'store_path':str(self.store.path)}}}
        self.assertEqual(retrieve(config,self.query()),{})

    def test_automatic_model_votes_and_foreign_evidence_cannot_teach_labels(self):
        with self.assertRaisesRegex(ValueError,'supplied annotations'):
            make_case(self.candidate,self.bundle,self.labels,label_source='model_vote',annotation_id='x')
        with self.assertRaisesRegex(ValueError,'verified annotation packet'):
            make_case(self.candidate,self.bundle,self.labels,label_source='gpt_preannotation',annotation_id='x',evidence_ids=['foreign'])

    def test_changed_negation_is_visible_when_using_a_contrastive_example(self):
        self.store.add(self.case());query=self.query();query['triple']['qualifiers']['polarity']='positive';query['triple']['surface_relation']='符合'
        result=self.store.lookup(query)
        self.assertTrue(result['cases'])
        self.assertIn('negation differs',result['cases'][0]['applicability_checks'][0])

    def test_only_resolved_human_annotations_are_published(self):
        config={'memory':{'experience':{'enabled':True,'store_path':str(self.store.path)}}}
        pending={'adjudication_status':'pending'}
        self.assertEqual(learn_annotation(config,self.candidate,{'evidence_bundle':self.bundle},pending)['status'],'awaiting_confirmed_annotation')
        self.assertEqual(self.store.snapshot()['case_count'],0)

    def test_modified_stored_labels_cannot_silently_change_a_frozen_memory(self):
        case=self.case();self.store.add(case)
        with self.store.connect() as connection:
            altered=deepcopy(case);altered['labels']['source_support']='contradicted'
            connection.execute('UPDATE review_experiences SET record_json=?',(json.dumps(altered),))
        with self.assertRaisesRegex(ValueError,'content changed'):self.store.lookup(self.query())

    def test_learning_profile_enables_cases_and_comparison_profiles_keep_them_disabled(self):
        from review_agent.experiment_profiles import build_config
        base={'memory':{'enabled':True,'experience':{'enabled':True}},'planner':{},'budget':{},'case_budget':{}}
        learned=build_config(base,profile='experience_learning')
        self.assertTrue(learned['memory']['enabled']);self.assertEqual(learned['experiment_profile']['partition'],'learning')
        for name in ('diagnostic','agent_resolution','weighted_diagnostic','handoff_revision'):
            config=build_config({**base,'consensus':{'committee_size':3}},profile=name)
            self.assertFalse(config['memory']['enabled'])

    def test_human_modified_head_tail_and_relation_are_saved_as_the_correction(self):
        from types import SimpleNamespace
        original=deepcopy(self.candidate);original['evidence_items']=self.bundle['items']
        revised=deepcopy(original);revised.update(revision=2)
        revised['triple'].update(head='式(3.9)',surface_relation='不适用于',tail='实际流体的流动')
        repository=SimpleNamespace(get_revision=lambda cid,revision:deepcopy(original if revision==1 else revised))
        event={'label_source':'human_confirmed','candidate_id':original['candidate_id'],'revision':1,
            'new_revision':2,'labels':{},'action':'modify','event_id':'human-edit',
            'evidence_ids':['teacher-evidence'],'comment':'Change the representation while retaining the negation.'}
        config={'memory':{'experience':{'enabled':True,'store_path':str(self.store.path)}}}
        learned=learn_feedback(config,repository,event)
        self.assertEqual(learned['status'],'learned')
        with self.store.connect() as connection:
            record=json.loads(connection.execute('SELECT record_json FROM review_experiences').fetchone()[0])
        self.assertEqual(record['expected_revision'],revised['triple'])
        shown=self.store.lookup(self.query())['cases'][0]['suggested_correction']
        self.assertEqual(shown['head'],revised['triple']['head'])
        self.assertEqual(shown['surface_relation'],revised['triple']['surface_relation'])
        self.assertEqual(shown['tail'],revised['triple']['tail'])
        self.assertEqual(record['labels']['admission_preference'],'revise')
        self.assertEqual(record['labels']['source_support'],'unresolved')

    def test_unasked_axes_and_failed_requests_are_not_semantic_abstentions(self):
        from types import SimpleNamespace
        self.store.add(self.case())
        proposal={'candidate':self.candidate,'evidence_bundle':self.bundle,'proposal_digest':'original-packet'}
        votes=[{'voter_id':'uncertain','response_status':'ok','source_support':'unresolved','proposal_digest':'original-packet'},
            {'voter_id':'timed-out','response_status':'timeout','outcome_unknown':True,'proposal_digest':'original-packet'}]
        repository=SimpleNamespace(database_path=self.folder/'review.sqlite3',get_audit=lambda cid,aid:{'rounds':[proposal],'votes':votes})
        result=self.store.record_handoff(repository,self.candidate,'audit',{})
        with self.store.connect() as connection:
            row=connection.execute('SELECT record_json FROM experience_handoffs WHERE episode_id=?',(result['episode_id'],)).fetchone()
        axes=json.loads(row[0])['annotation_comparison']['axes']
        self.assertEqual(axes['source_support']['abstentions'],['uncertain'])
        self.assertEqual(axes['source_support']['not_judged'],['timed-out'])
        self.assertEqual(axes['admission_preference']['abstentions'],[])
        self.assertEqual(axes['admission_preference']['not_judged'],['uncertain','timed-out'])

    def test_feedback_without_audit_uses_verified_packet_for_the_original_revision(self):
        from unittest.mock import Mock
        raw=deepcopy(self.candidate)
        raw['evidence_items']=[{'evidence_id':'teacher-evidence','quote':'unverified raw text'}]
        repository=Mock()
        repository.get_revision.return_value=raw
        repository.get_audit.return_value={'rounds':[{'candidate':raw,'evidence_bundle':self.bundle}]}
        event={'label_source':'human_confirmed','candidate_id':raw['candidate_id'],'revision':1,
            'labels':{'source_support':'supported'},'action':'defer','event_id':'missing-audit'}
        config={'memory':{'experience':{'enabled':True,'store_path':str(self.store.path)}}}
        learned=learn_feedback(config,repository,event)
        repository.get_audit.assert_called_once_with(raw['candidate_id'],revision=1)
        self.assertEqual(learned['status'],'learned')
        self.assertFalse(learn_feedback(config,repository,event)['inserted'])
        with self.store.connect() as c:
            record=json.loads(c.execute('SELECT record_json FROM review_experiences').fetchone()[0])
        self.assertEqual(record['evidence_bundle_hash'],'packet')
        self.assertEqual(record['evidence'][0]['quote'],self.bundle['items'][0]['quote'])
        changed=deepcopy(raw);changed['triple']['tail']='different statement'
        repository.get_audit.return_value={'rounds':[{'candidate':changed,'evidence_bundle':self.bundle}]}
        with self.assertRaisesRegex(ValueError,'verified source context'):
            learn_feedback(config,repository,{**event,'event_id':'mismatched-packet'})

    def test_missing_verified_audit_never_promotes_raw_evidence(self):
        from unittest.mock import Mock
        from review_agent.repository import NotFoundError
        raw=deepcopy(self.candidate);raw['evidence_items']=[{'evidence_id':'raw','quote':'unverified'}]
        repository=Mock();repository.get_revision.return_value=raw
        repository.get_audit.side_effect=NotFoundError('audit not found')
        config={'memory':{'experience':{'enabled':True,'store_path':str(self.store.path)}}}
        event={'label_source':'human_confirmed','candidate_id':raw['candidate_id'],'revision':1,
            'labels':{},'action':'reject','event_id':'no-packet'}
        with self.assertRaisesRegex(ValueError,'verified source context'):learn_feedback(config,repository,event)
        self.assertEqual(self.store.snapshot()['case_count'],0)

    def test_import_requires_the_original_annotation_binding_and_is_repeatable(self):
        from evaluation.experience_learning import build
        binding={'candidate_content_hash':sha256_json(self.candidate),'evidence_hash':'packet'}
        samples=[{'sample_id':'S1','candidate':self.candidate,'reference_binding':binding,'initial_evidence_bundle':self.bundle}]
        annotations={'label_source':'ai_preannotation','annotations':[{'sample_id':'S1','binding':binding,
            'raw_annotation':{'labels':self.labels,'note':'source explanation','supporting_evidence_ids':['teacher-evidence']}}]}
        source=self.folder/'annotations.json';inputs=self.folder/'inputs.json'
        source.write_text(json.dumps(annotations),encoding='utf-8');inputs.write_text(json.dumps(samples),encoding='utf-8')
        first=build(self.store,source,inputs,None);second=build(self.store,source,inputs,None)
        self.assertEqual(first['new_cases'],1);self.assertEqual(second['new_cases'],0)
        annotations['annotations'][0]['binding']={**binding,'candidate_content_hash':'wrong'}
        source.write_text(json.dumps(annotations),encoding='utf-8')
        with self.assertRaises(ValueError):build(self.store,source,inputs,None)
        self.assertEqual(self.store.snapshot()['case_count'],1)


class ExperienceRuntimeTests(unittest.TestCase):
    def setUp(self):
        from tests.test_review_four_axes import FourAxisIntegrationTests
        self.fixture=FourAxisIntegrationTests('runTest');self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)

    def test_future_planner_and_validators_receive_examples_and_handoff_compares_annotation(self):
        from review_agent.runtime import AgentRuntime
        from review_agent.orchestrator import ReviewOrchestrator
        from review_agent.experiment_profiles import build_config
        from review_agent.llm_clients import MockLLMClient
        from review_agent.planner_view import planner_view
        c,prior,old=self.fixture.run_case(version='validator_response_v8')
        repository=self.fixture.fixture.repo;folder=self.fixture.fixture.folder
        audit=repository.get_audit(c['candidate_id'],prior['audit_id']);proposal=audit['rounds'][0]
        config=build_config(self.fixture.fixture.config,profile='experience_learning')
        config['memory']['experience'].update(store_path=str(folder/'experience.sqlite3'),allow_gpt_reference=True)
        config['planner']['allowed_tools']=['inspect_ontology','run_validation','lookup_review_memory','finish_review']
        store=ExperienceStore(folder/'experience.sqlite3')
        labels={'source_support':'supported','expression_status':'faithful','mapping_status':'unassigned','knowledge_scope':'general'}
        original_case=make_case(c,proposal['evidence_bundle'],labels,label_source='gpt_preannotation',annotation_id='original',note='Sources and mapping are separate.')
        store.add(original_case)
        other=deepcopy(c);other['candidate_id']='similar-annotated-case'
        neighbor=make_case(other,proposal['evidence_bundle'],labels,label_source='gpt_preannotation',annotation_id='neighbor',note='A statement can be source-supported with no assigned relation ID.')
        store.add(neighbor)
        seen=[]
        for member in old.validators:
            original=member['client']._callable
            def respond(payload,original=original):
                memory=payload['history_examples']['cases']['annotated_experience']
                self.assertEqual([r['case_id'] for r in memory['cases']],[neighbor['case_id']])
                self.assertIn('CURRENT',payload['annotation_learning_instruction']);seen.append(payload)
                return original(payload)
            member['client']._callable=respond
        def finish(payload):
            cases=payload['learned_review_experience']['cases'];self.assertEqual(cases[0]['case_id'],neighbor['case_id'])
            choice=next(r for r in payload['legal_choices'] if r['tool']=='finish_review')
            return {'choice_id':choice['choice_id'],'parameters':{}}
        planner=MockLLMClient(finish,model_id='planner',model_family='planner')
        orchestrator=ReviewOrchestrator(repository,old.ontology_guard,old.validators,config=config,planner_client=planner)
        result=orchestrator.audit_candidate(c['candidate_id'],c['revision'],self.fixture.fixture.index)
        self.assertEqual(len(seen),3,result)
        self.assertEqual(result['experience_learning']['status'],'annotation_linked',result)
        self.assertFalse(result['experience_learning']['new_truth_label_created'])
        self.assertEqual(store.snapshot()['case_count'],2)
        # The original exact packet comparison is traceable and never modifies its votes.
        linked=store.record_handoff(repository,c,prior['audit_id'],{'recommendation':'manual'})
        with store.connect() as connection:
            row=connection.execute('SELECT record_json FROM experience_handoffs WHERE episode_id=?',(linked['episode_id'],)).fetchone()
        comparison=json.loads(row[0])['annotation_comparison']
        self.assertEqual(comparison['status'],'compared_original_packet')
        self.assertEqual(comparison['axes']['source_support']['annotator_choice'],'supported')
        self.assertFalse(comparison['original_votes_changed'])

    def test_new_human_feedback_is_automatically_available_to_the_next_candidate(self):
        from review_agent.feedback import FeedbackService,submit_feedback
        c,result,old=self.fixture.run_case(version='validator_response_v8')
        repository=self.fixture.fixture.repo;candidate=repository.get_candidate(c['candidate_id'])
        config={'memory':{'enabled':True,'experience':{'enabled':True,'store_path':str(self.fixture.fixture.folder/'feedback-memory.sqlite3')}}}
        payload={'candidate_id':c['candidate_id'],'revision':c['revision'],'audit_id':result['audit_id'],
            'expected_row_version':candidate['row_version'],'idempotency_key':'human-teacher-feedback',
            'action':'defer','reason_code':'SCHEMA_GAP','labels':{'source_support':'supported','valid_for_kg':None},
            'reviewer':'test human','comment':'Source is explicit; missing relation is a mapping task.'}
        feedback=submit_feedback(repository,payload,config=config)
        self.assertEqual(feedback['experience_learning']['status'],'learned',feedback)
        self.assertEqual(feedback['reliability_update']['status'],'recorded',feedback)
        self.assertEqual(feedback['reliability_update']['inserted'],3,feedback)
        from review_agent.reliability_store import build_reliability_snapshot
        reliability=build_reliability_snapshot(repository,old.committee_members())
        self.assertEqual(len(reliability['models']),3)
        self.assertTrue(all(r['axes']=={'source':{'correct':1,'evaluated':1}} for r in reliability['models'].values()))
        store=ExperienceStore(config['memory']['experience']['store_path'])
        query=deepcopy(c);query['candidate_id']='another-candidate'
        cases=store.lookup(query)['cases']
        self.assertTrue(cases[0]['human_confirmed']);self.assertEqual(cases[0]['annotator_labels']['source_support'],'supported')
        self.assertEqual(cases[0]['annotator_labels']['admission_preference'],'unresolved')
        self.assertEqual(FeedbackService(repository,config=config).submit(payload)['experience_learning']['version'],1)
        from unittest.mock import patch
        with patch('review_agent.experience.learn_feedback',side_effect=OSError('store unavailable')):
            with self.assertLogs('review_agent.feedback',level='WARNING') as logged:
                failed=submit_feedback(repository,payload,config=config)
        self.assertIn(c['candidate_id'],logged.output[0])
        self.assertEqual(failed['experience_learning']['status'],'experience_write_failed')
        self.assertTrue(failed['experience_learning']['feedback_committed'])
        retried=submit_feedback(repository,payload,config=config)
        self.assertEqual(retried['event']['event_id'],feedback['event']['event_id'])
        self.assertEqual(retried['experience_learning']['version'],1)
        with repository.transaction(immediate=True) as connection:
            connection.execute('UPDATE review_events SET active=0 WHERE event_id=?',(feedback['event']['event_id'],))
        self.assertEqual(build_reliability_snapshot(repository,old.committee_members())['models'],{})


if __name__=='__main__':unittest.main()
