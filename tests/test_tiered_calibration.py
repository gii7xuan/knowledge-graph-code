import copy
import json
import unittest
from pathlib import Path
from uuid import uuid4
from confidence.calibrator import TripleCalibrator
from confidence.policy_dataset import split_rows, evaluate_routes
from scripts.build_risk_policy import build_policy
from scripts.score_calibrator_dataset import score_rows


def calibration_row(label=1, probability=.99):
    return {'label':label,'document_id':'calibration_doc','candidate_id':uuid4().hex, 'revision':1,
        'dataset_split':'calibration','audit_id':'audit','audit_snapshot_status':'bound',
        'feature_schema_version':'review_features_v3','calibrator_artifact_sha256':'model-hash',
        'calibrated_probability':probability,'calibration_status':'ok','features':{'quote_located':1.},
        'guard':{'status':'pass'},'consensus':{'independent_review_completed':True,'accept_review_completed':True,
            'conflict_level':'none','responded_votes':3,'required_votes':3,'invalid_votes':0},
        'axes_signal':{'ready_for_admission':True,'axes_global_blocking':[],
            'axes_admission_blocking':[],'axes_repairable':[]},'evidence_anchor_complete':True,
        'scope_signal':{'excluded':False},'repair_targets':[],'sampling_probability':1.}


class TieredCalibrationTests(unittest.TestCase):
    def test_independent_thresholds_and_replay(self):
        rows=[calibration_row() for _ in range(100)]+[calibration_row(0,.1) for _ in range(100)]
        policy=build_policy(rows,data_version='test')
        self.assertTrue(policy['accept_validated']);self.assertTrue(policy['reject_validated'])
        self.assertEqual(policy['high_threshold'],.99);self.assertEqual(policy['low_threshold'],.1)
        report=evaluate_routes(rows,policy)
        self.assertEqual(report['buckets']['auto_accept (direct)']['precision'],1.)
        self.assertEqual(report['buckets']['auto_reject (probability)']['precision'],1.)

    def test_unresolved_source_excluded_from_rejection_calibration(self):
        rows=[calibration_row(0,.1) for _ in range(100)]
        for row in rows:
            row['axes_signal']['axes_admission_blocking']=['SOURCE_OR_EVIDENCE_UNRESOLVED']
        policy=build_policy(rows,data_version='test')
        self.assertFalse(policy['reject_validated'])
        self.assertIsNone(policy['low_threshold'])

    def test_reject_threshold_can_be_ready_without_accept_threshold(self):
        rows=[calibration_row(0,.1) for _ in range(100)]
        policy=build_policy(rows,data_version='test')
        self.assertTrue(policy['reject_validated'])
        self.assertFalse(policy['accept_validated'])
        self.assertIsNone(policy['high_threshold'])

    def test_model_mixture_and_test_rows_rejected(self):
        rows=[calibration_row(),calibration_row()]
        rows[1]['calibrator_artifact_sha256']='different'
        with self.assertRaises(ValueError):build_policy(rows,data_version='test')
        rows[1]=calibration_row();rows[1]['dataset_split']='test'
        with self.assertRaises(ValueError):build_policy(rows,data_version='test')

    def test_duplicate_candidate_cannot_inflate_validation_sample_size(self):
        row=calibration_row()
        with self.assertRaises(ValueError):build_policy([row,copy.deepcopy(row)],data_version='test')

    def test_offline_gates_share_global_live_blockers(self):
        from confidence.policy_dataset import static_gate
        for field in ('type_unknown','ontology_definition_missing'):
            row=calibration_row();row['guard'][field]=True
            self.assertFalse(static_gate(row,'accept'))
            self.assertFalse(static_gate(row,'reject'))
        row=calibration_row();row['consensus']['responded_votes']=1
        self.assertFalse(static_gate(row,'reject'))

    def test_document_and_candidate_partitions_are_disjoint(self):
        manifest={'train_document_ids':['a'],'calibration_document_ids':['b'],'test_document_ids':['c']}
        rows=[{'document_id':d,'candidate_id':d} for d in 'abc']
        self.assertEqual(len(split_rows(rows,manifest)['train']),1)
        rows[1]['candidate_id']='a'
        with self.assertRaises(ValueError):split_rows(rows,manifest)
        manifest['test_document_ids']=['b']
        with self.assertRaises(ValueError):split_rows([],manifest)

    def test_training_cannot_mix_legacy_and_tiered_review_snapshots(self):
        from review_agent.contracts import REVIEW_VERSION_FIELDS
        from scripts.train_calibrator import training_versions
        row=calibration_row();row['review_versions']={field:'frozen' for field in REVIEW_VERSION_FIELDS}
        tiered=copy.deepcopy(row);tiered['review_versions']['routing_version']='tiered_routing_v4'
        with self.assertRaises(ValueError):training_versions([row,tiered])
        self.assertEqual(training_versions([tiered])['routing_version'],'tiered_routing_v4')

    def test_real_model_file_hash_and_compatible_scoring(self):
        model=TripleCalibrator()
        model.fit([{'quote_located':float(i%2),'valid_vote_fraction':float(i%2)} for i in range(20)],
                  [i%2 for i in range(20)])
        path=Path(__file__).resolve().parents[1]/'runs'/'_test_auto_review'/f'{uuid4().hex}.joblib'
        path.parent.mkdir(parents=True,exist_ok=True)
        self.addCleanup(lambda:path.unlink(missing_ok=True))
        model.save(str(path));loaded=TripleCalibrator.load(str(path))
        self.assertEqual(model.artifact_sha256,loaded.artifact_sha256)
        row=calibration_row()
        scored=score_rows([row],loaded)
        self.assertEqual(scored[0]['calibrator_artifact_sha256'],loaded.artifact_sha256)
        self.assertIsNotNone(scored[0]['calibrated_probability'])
        row['feature_schema_version']='wrong'
        with self.assertRaises(ValueError):score_rows([row],loaded)

    def test_service_readiness_checks_calibration_contract_and_policy_hash(self):
        from review_agent.service import ReviewService
        from review_agent.repository import ReviewRepository
        from review_agent.batch import versions_for
        from review_agent.memory_scope import resolve_scope,scope_hash
        from review_agent.contracts import REVIEW_VERSION_FIELDS
        base=Path(__file__).resolve().parents[1]/'runs'/'_test_auto_review'/uuid4().hex
        model_path=base.with_suffix('.joblib');policy_path=base.with_suffix('.json');database=base.with_suffix('.sqlite3')
        for path in (model_path,policy_path,database,Path(str(database)+'-wal'),Path(str(database)+'-shm')):
            self.addCleanup(lambda p=path:p.unlink(missing_ok=True))
        repository=ReviewRepository(database);repository.initialize()
        config={'mode':'active','routing':{'auto_routing_enabled':True},'validator_contract_version':'validator_response_v8',
            'planner':{'enabled':False,'strategy':'deterministic'},'consensus':{'version':'test_committee'},
            'calibration':{'model_path':str(model_path),'policy_path':str(policy_path)}}
        versions=versions_for(config)
        keys=(*REVIEW_VERSION_FIELDS,'prompt_hash','response_contract_hash','committee_policy_hash','memory_policy_hash','routing_version')
        metadata={key:versions[key] for key in keys}
        metadata.update(memory_scope_hash=scope_hash(resolve_scope(config)),configured_strategy='deterministic',executed_strategy='deterministic')
        model=TripleCalibrator();model.fit([{'quote_located':float(i%2)} for i in range(20)],
            [i%2 for i in range(20)],metadata=metadata);model.save(str(model_path))
        policy={'enabled':True,'accept_validated':True,'calibrator_artifact_sha256':model.artifact_sha256,
                'feature_schema_version':'review_features_v3'}
        policy_path.write_text(json.dumps(policy),encoding='utf-8')
        service=ReviewService(repository,config=config)
        status=service.config_status()
        self.assertTrue(status['calibrator_ready']);self.assertTrue(status['policy_ready'])
        policy['calibrator_artifact_sha256']='different'
        policy_path.write_text(json.dumps(policy),encoding='utf-8')
        self.assertFalse(service.config_status()['policy_ready'])


if __name__=='__main__':unittest.main()
