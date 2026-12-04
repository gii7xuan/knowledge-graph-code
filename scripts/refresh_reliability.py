"""Backfill committed human feedback and inspect the next batch reliability snapshot."""
import argparse
from collections import Counter
import json
from pathlib import Path

from review_agent.batch import configured_members
from review_agent.configuration import normalize_config
from review_agent.repository import ReviewRepository
from review_agent.reliability_store import update_from_feedback,build_reliability_snapshot,feedback_partition

ROOT=Path(__file__).resolve().parents[1]


def backfill_feedback(repository,config):
    with repository.connect() as c:
        events=[json.loads(r[0]) for r in c.execute('SELECT event_json FROM review_events WHERE active=1 ORDER BY created_at,rowid')]
    results=[update_from_feedback(config,repository,event) for event in events]
    return {'feedback_events':len(events),'statuses':dict(Counter(r['status'] for r in results)),
            'inserted':sum(r.get('inserted',0) for r in results)}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=ROOT/'config/review_agent.json')
    parser.add_argument('--database',type=Path)
    parser.add_argument('--backfill',action='store_true',help='idempotently score existing active feedback')
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    config=normalize_config(json.loads(args.config.read_text(encoding='utf-8')))
    path=args.database or Path(config['database_path'])
    path=path if path.is_absolute() else ROOT/path
    if not path.is_file():parser.error('review database does not exist')
    repository=ReviewRepository(path)
    result={}
    if args.backfill:result['backfill']=backfill_feedback(repository,config)
    result['reliability']=build_reliability_snapshot(repository,configured_members(config),
        window_size=config['vote_weighting'].get('reliability_window_size',200),partition=feedback_partition(config))
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
