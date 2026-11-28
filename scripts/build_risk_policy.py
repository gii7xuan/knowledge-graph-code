"""Independently validate acceptance and rejection on held-out routing populations."""
import argparse
import hashlib
import json
from pathlib import Path
from confidence.risk_policy import find_accept_threshold, find_reject_threshold
from confidence.policy_dataset import static_gate, split_rows
from review_agent.tiered_routing import finite_probability, VERSION
from review_agent.contracts import canonical_json


def build_policy(rows, *, data_version, target_precision=.95, target_reject_precision=.95,
                 min_selected=100, min_reject_selected=100):
    if not rows:
        raise ValueError('empty calibration partition')
    identities=[(r.get('candidate_id'),r.get('revision')) for r in rows]
    if any(not candidate_id or type(revision) is not int for candidate_id,revision in identities) or len(set(identities))!=len(identities):
        raise ValueError('calibration requires one independent labeled row per candidate revision')
    if any(r.get('dataset_split') in {'train','test'} for r in rows):
        raise ValueError('threshold search must not read training or test rows')
    hashes={r.get('calibrator_artifact_sha256') for r in rows}
    schemas={r.get('feature_schema_version') for r in rows}
    if len(hashes)!=1 or not next(iter(hashes)) or len(schemas)!=1 or not next(iter(schemas)):
        raise ValueError('policy requires one exact model hash and feature schema')
    if any(type(r.get('label')) is not int or r['label'] not in (0,1) or
           not finite_probability(r.get('calibrated_probability')) or r.get('calibration_status')!='ok'
           or r.get('audit_snapshot_status')!='bound' for r in rows):
        raise ValueError('policy requires bound binary labels and compatible finite scores')
    accept=[r for r in rows if static_gate(r,'accept')]
    reject=[r for r in rows if static_gate(r,'reject')]
    reports={}
    for name,population,search,target,minimum in (
        ('accept',accept,find_accept_threshold,target_precision,min_selected),
        ('reject',reject,find_reject_threshold,target_reject_precision,min_reject_selected)):
        reports[name]=search([r['label'] for r in population],[r['calibrated_probability'] for r in population],
                             target_precision=target,min_selected=minimum,data_version=data_version)
    high,low=reports['accept']['threshold'],reports['reject']['threshold']
    if high is not None and low is not None and low>=high:
        constrained=[r for r in reject if r['calibrated_probability']<high]
        reports['reject']=find_reject_threshold([r['label'] for r in constrained],[r['calibrated_probability'] for r in constrained],
            target_precision=target_reject_precision,min_selected=min_reject_selected,data_version=data_version)
        low=reports['reject']['threshold']
    policy={'policy_origin':'calibrated','manually_disabled':False,'disabled_branches':[],
        'enabled':reports['accept']['enabled'] or reports['reject']['enabled'],
        'validated':reports['accept']['enabled'],'accept_validated':reports['accept']['enabled'],
        'reject_validated':reports['reject']['enabled'],'auto_accept_enabled':reports['accept']['enabled'],
        'semantic_auto_reject_enabled':reports['reject']['enabled'],'auto_revise_enabled':True,
        'accept_threshold':high,'high_threshold':high,'reject_threshold':low,'low_threshold':low,
        'target_precision':target_precision,'target_reject_precision':target_reject_precision,
        'min_policy_selected':min_selected,'min_reject_policy_selected':min_reject_selected,
        'calibrator_artifact_sha256':next(iter(hashes)),'feature_schema_version':next(iter(schemas)),
        'validation_document_ids':sorted({r['document_id'] for r in rows}),
        'data_version':data_version,'selection_report':reports}
    policy['policy_version']=VERSION+'_'+hashlib.sha256(canonical_json(policy).encode()).hexdigest()[:16]
    return policy


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset',required=True);parser.add_argument('--output',required=True)
    parser.add_argument('--data-version',required=True);parser.add_argument('--split-manifest')
    parser.add_argument('--target-precision',type=float,default=.95)
    parser.add_argument('--target-reject-precision',type=float,default=.95)
    parser.add_argument('--min-selected',type=int,default=100)
    parser.add_argument('--min-reject-selected',type=int,default=100)
    args=parser.parse_args()
    rows=json.loads(Path(args.dataset).read_text(encoding='utf-8'))
    if args.split_manifest:
        rows=split_rows(rows,json.loads(Path(args.split_manifest).read_text(encoding='utf-8')))['calibration']
    elif any('dataset_split' in r for r in rows):
        rows=[r for r in rows if r.get('dataset_split')=='calibration']
    policy=build_policy(rows,data_version=args.data_version,target_precision=args.target_precision,
        target_reject_precision=args.target_reject_precision,min_selected=args.min_selected,
        min_reject_selected=args.min_reject_selected)
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    temporary=output.with_suffix(output.suffix+'.tmp')
    temporary.write_text(json.dumps(policy,ensure_ascii=False,indent=2),encoding='utf-8');temporary.replace(output)
    print(json.dumps({'output':str(output),**policy},ensure_ascii=False,indent=2))


if __name__=='__main__':main()
