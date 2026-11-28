from copy import deepcopy
import json
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

from evaluation import authorized_corpus_recovery as authorized
from evaluation import corpus_recovery as recovery
from evaluation import full_corpus_experiment as full
from evaluation.streaming_corpus_experiment import StreamingExperiment
from extract_triplets.candidate_contract import normalize_candidate
from ontologyBuild.ontology_candidate import empty_extraction_result
from ontologyBuild.release_service import load_release
from review_agent.llm_clients import LLMResponse
from review_agent.repository import ValidationError


class AuthorizedRecoveryTests(unittest.TestCase):
    def fixture(self, **kwargs):
        from tests import test_streaming_corpus_experiment as fixtures
        case=fixtures.StreamingIntegrationTests(methodName='test_first_source_reaches_agent_before_second_source_construction')
        case.setUp();self.addCleanup(case.doCleanups)
        output,events,config,services=case._run_two_sources(False,pipeline=True,**kwargs)
        return case,output,events,config,services

    def engine(self, case,output,config,services):
        with patch.object(full,'ROOT',case.root),patch.object(full,'configuration',return_value=config),patch.object(full,'services',return_value=services):
            return StreamingExperiment(output)

    def test_authorized_ontology_replay_preserves_original_unknown_and_applies_once(self):
        case,output,events,config,services=self.fixture(fail_second_construction=True)
        engine=self.engine(case,output,config,services)
        plan=recovery.prepare(output);self.assertEqual(1,plan['unresolved_count']);job=plan['unresolved_requests'][0]
        engine.budget.authorize_explicit_recovery('grant',[job['original_request_id']],authorization='Explicit fixture approval')
        value=empty_extraction_result();quote='Beta是指另一种对象。'
        value['candidate_classes']=[{'name':'Beta','normalized_name':'Beta','parent_candidate':None,'definition_candidate':quote,
            'status':'new_candidate','matched_existing_class':None,'evidence':[{'chunk_id':job['scope']['source_chunk_id'],'text':quote}],
            'confidence':.9,'reason':'source'}]
        services[-1]._complete_json=lambda *a,**k:LLMResponse(json.dumps(value,ensure_ascii=False),input_tokens=1,output_tokens=1,finish_reason='stop')
        calls_before=engine.budget.snapshot()['provider_requests']
        binding_path=Path(job['unit_directory'])/'extraction_release_binding.json';binding_before=binding_path.read_bytes()
        with engine.budget.installed():
            outcome=authorized.replay_unknown(engine,job,'grant')
            self.assertEqual('response_saved',outcome['status'])
            first=authorized.apply_unknown(engine,job,outcome)
            second=authorized.apply_unknown(engine,job,authorized.replay_unknown(engine,job,'grant'))
        self.assertEqual('applied',first['status']);self.assertEqual(first,second)
        self.assertEqual(calls_before+1,engine.budget.snapshot()['provider_requests'])
        self.assertEqual(1,engine.budget.snapshot()['unknown_result_requests'])
        self.assertEqual(binding_before,binding_path.read_bytes())

    def test_triple_recovery_appends_without_overwriting_old_candidate_or_replaying(self):
        case,output,events,config,services=self.fixture(fail_second_extraction=True)
        engine=self.engine(case,output,config,services)
        job=recovery.prepare(output)['unresolved_requests'][0]
        engine.budget.authorize_explicit_recovery('grant',[job['original_request_id']],authorization='Explicit fixture approval')
        unit=Path(job['unit_directory']);binding=full.read(unit/'extraction_release_binding.json');release=load_release(binding['ontology_release_path'])
        manifest=engine.repository.get_run('full_'+unit.name);quote='Beta是指另一种对象。'
        raw={'head':'Existing','surface_relation':'定义为','tail':'对象','evidence_quotes':[quote]}
        old=normalize_candidate(raw,index=engine.index,scope=job['scope'],ontology=release.ontology,release_binding=binding,
            run_id=manifest['run_id'],ordinal=0,prompt_hash='old',require_semantic_context=True)
        authorized.RecoveryIntake(engine.repository).register_v4_run(manifest,[old])
        with engine.repository.connect() as connection:
            connection.execute('UPDATE candidates SET row_version=7 WHERE candidate_id=?',(old['candidate_id'],))
        before=engine.repository.get_revision(old['candidate_id'],1)
        services[-1]._complete_json=lambda *a,**k:LLMResponse(json.dumps({'triplets':[raw,{**raw,'head':'New'}],
            'coverage_status':'complete_for_supplied_scope'},ensure_ascii=False),input_tokens=1,output_tokens=1,finish_reason='stop')
        calls=engine.budget.snapshot()['provider_requests']
        with engine.budget.installed():
            outcome=authorized.replay_unknown(engine,job,'grant')
            self.assertEqual('applied',authorized.apply_unknown(engine,job,outcome)['status'])
            authorized.apply_unknown(engine,job,authorized.replay_unknown(engine,job,'grant'))
        self.assertEqual(calls+1,engine.budget.snapshot()['provider_requests'])
        self.assertEqual(3,len(engine.all_candidates()))
        self.assertEqual(before,engine.repository.get_revision(old['candidate_id'],1))
        with engine.repository.connect() as connection:
            self.assertEqual(7,connection.execute('SELECT row_version FROM candidates WHERE candidate_id=?',(old['candidate_id'],)).fetchone()[0])
            self.assertEqual(0,connection.execute('SELECT count(*) FROM audit_runs').fetchone()[0])
        self.assertEqual(binding,full.read(unit/'extraction_release_binding.json'))
        with self.assertRaises(ValidationError):
            authorized.RecoveryIntake(engine.repository).register_v4_run({**manifest,'ontology_hash':'wrong'},[])

    def test_unknown_replacement_is_retained_without_another_attempt(self):
        case,output,events,config,services=self.fixture(fail_second_extraction=True)
        engine=self.engine(case,output,config,services);job=recovery.prepare(output)['unresolved_requests'][0]
        engine.budget.authorize_explicit_recovery('grant',[job['original_request_id']],authorization='Explicit fixture approval')
        calls=engine.budget.snapshot()['provider_requests']
        with engine.budget.installed():
            first=authorized.replay_unknown(engine,job,'grant')
            second=authorized.replay_unknown(engine,job,'grant')
        self.assertEqual(first,second);self.assertEqual('replacement_unresolved',first['status'])
        self.assertEqual(calls+1,engine.budget.snapshot()['provider_requests'])
        self.assertEqual(2,engine.budget.snapshot()['unknown_result_requests'])

    def test_complete_child_intervals_cover_a_truncated_parent_but_gaps_do_not(self):
        scope={'source_chunk_id':'c','core_start':0,'core_end':600}
        def response(start,end,status='complete_for_supplied_scope'):
            return {'coverage_status':status,'attempts':[{'scope':{**scope,'core_start':start,'core_end':end}}]}
        self.assertTrue(authorized.complete_scope_coverage([response(0,600,'truncated'),response(0,300),response(300,600)],scope))
        self.assertFalse(authorized.complete_scope_coverage([response(0,299),response(300,600)],scope))
        self.assertFalse(authorized.complete_scope_coverage([response(0,600,'partial')],scope))

    def test_full_authorized_queue_resumes_without_model_replays_or_review(self):
        case,output,events,config,services=self.fixture(fail_second_construction=True,fail_second_extraction=True)
        engine=self.engine(case,output,config,services);plan=recovery.prepare(output)
        self.assertEqual(2,plan['unresolved_count'])
        identities=[job['original_request_id'] for job in plan['unresolved_requests']]
        engine.budget.authorize_explicit_recovery('grant',identities,authorization='Explicit fixture approval')
        name='evaluation/authorized_corpus_recovery.py';target=case.root/name;target.parent.mkdir(parents=True,exist_ok=True)
        data=Path(authorized.__file__).read_bytes();target.write_bytes(data)
        full.write(output/'code_fingerprints.json',{name:hashlib.sha256(data).hexdigest()})
        quote='Beta是指另一种对象。';chunk=plan['unresolved_requests'][0]['scope']['source_chunk_id']
        def send(payload,**kwargs):
            if 'source_prompt' in payload:
                value=empty_extraction_result();value['candidate_classes']=[{'name':'Beta','normalized_name':'Beta',
                    'parent_candidate':None,'definition_candidate':quote,'status':'new_candidate','matched_existing_class':None,
                    'evidence':[{'chunk_id':chunk,'text':quote}],'confidence':.9,'reason':'source'}]
            else:
                value={'triplets':[{'head':'Beta','surface_relation':'定义为','tail':'对象','evidence_quotes':[quote]}],
                    'coverage_status':'complete_for_supplied_scope'}
            return LLMResponse(json.dumps(value,ensure_ascii=False),input_tokens=1,output_tokens=1,finish_reason='stop')
        services[-1]._complete_json=send
        calls=engine.budget.snapshot()['provider_requests']
        with patch.object(full,'ROOT',case.root),patch.object(full,'configuration',return_value=config),patch.object(full,'services',return_value=services):
            first=authorized.run(output,'grant',max_jobs=1)
            self.assertEqual('authorized_recovery_batch_completed',first['status'])
            self.assertEqual(1,first['applied_jobs'])
            second=authorized.run(output,'grant',start_job=1,max_jobs=1)
            self.assertEqual('authorized_recovery_finished_review_paused',second['status'])
            repeated=authorized.run(output,'grant')
        self.assertEqual(2,second['applied_jobs']);self.assertEqual(2,repeated['applied_jobs'])
        self.assertEqual(calls+2,engine.budget.snapshot()['provider_requests'])
        self.assertEqual(2,engine.budget.snapshot()['unknown_result_requests'])
        self.assertEqual(2,len(engine.all_candidates()))
        self.assertFalse(full.read(output/'status.json')['source_coverage_gaps_present'])


if __name__=='__main__':unittest.main()
