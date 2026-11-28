"""Score held-out exact-version audits with a frozen, content-addressed model."""
import argparse
import json
from pathlib import Path
from confidence.calibrator import load_calibrator
from confidence.policy_dataset import split_rows, evaluate_routes


def score_rows(rows, calibrator):
    if not calibrator.ready or not calibrator.artifact_sha256:
        raise ValueError('a saved trained calibrator is required')
    output=[]
    for row in rows:
        if row.get('audit_snapshot_status')!='bound' or not row.get('features'):
            raise ValueError('scoring requires features bound to completed audit snapshots')
        context={**row.get('review_versions',{}),'domain':(row.get('candidate') or {}).get('domain')}
        prediction=calibrator.predict_result(row['features'],feature_schema_version=row.get('feature_schema_version'),context=context)
        if prediction.status!='ok':
            raise ValueError('incompatible scoring row: '+','.join(prediction.reason_codes))
        output.append({**row,'calibrated_probability':prediction.probability,'calibration_status':prediction.status,
                       'calibrator_version':calibrator.version,'calibrator_artifact_sha256':calibrator.artifact_sha256})
    return output


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset',required=True);parser.add_argument('--calibrator',required=True)
    parser.add_argument('--split-manifest',required=True);parser.add_argument('--output',required=True)
    parser.add_argument('--policy');parser.add_argument('--report')
    args=parser.parse_args()
    rows=json.loads(Path(args.dataset).read_text(encoding='utf-8'))
    partitions=split_rows(rows,json.loads(Path(args.split_manifest).read_text(encoding='utf-8')))
    calibrator=load_calibrator(args.calibrator)
    scored=[dict(row,dataset_split=name) for name in ('calibration','test') for row in score_rows(partitions[name],calibrator)]
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(scored,ensure_ascii=False,indent=2),encoding='utf-8')
    if args.policy:
        report=evaluate_routes([r for r in scored if r['dataset_split']=='test'],json.loads(Path(args.policy).read_text(encoding='utf-8')))
        if args.report:
            Path(args.report).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(report,ensure_ascii=False))
    print(json.dumps({'rows':len(scored),'model_sha256':calibrator.artifact_sha256,'output':str(output)}))


if __name__=='__main__':main()
