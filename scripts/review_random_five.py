"""Run random or explicitly selected real-model V8 reviews in an isolated database."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
import json
import argparse
import os
import random
import secrets
import sqlite3
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', nargs='?', type=Path)
    parser.add_argument('--sample-from', type=Path, help='Re-review the fixed IDs from an earlier sample in a fresh database')
    parser.add_argument('--candidate-id', action='append', help='Review only the specified candidate (repeatable)')
    args = parser.parse_args()
    os.environ.setdefault('PYTHONDONTWRITEBYTECODE', '1')
    from review_agent.service import load_config
    from review_agent.repository import ReviewRepository
    from review_agent.cli import _configured_validators
    from review_agent.model_settings import create_planner_client
    from review_agent.orchestrator import ReviewOrchestrator
    from review_agent.ontology_guard import OntologyGuard, load_snapshot
    from ontologyBuild.release_service import load_release
    from document.hierarchy_index import load_document_index
    from confidence.calibrator import load_calibrator
    from confidence.risk_policy import load_policy
    directory = args.directory.resolve() if args.directory else ROOT / 'review_logs' / ('random_review5_' + datetime.now().strftime('%Y%m%d_%H%M%S'))
    if not directory.is_relative_to(ROOT / 'review_logs'):
        raise ValueError('review output must remain inside review_logs')
    resume = (directory / 'sample.json').exists()
    if resume and (args.sample_from or args.candidate_id):
        raise ValueError('re-review requires a fresh output directory')
    directory.mkdir(exist_ok=resume)
    def save(name, value):
        target = directory / name
        temporary = target.with_suffix(target.suffix + '.tmp')
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        temporary.replace(target)
    config = load_config()
    example = json.loads((ROOT / 'config/review_agent.example.json').read_text(encoding='utf-8'))
    config.update(mode='shadow', routing=example['routing'], mapping_preflight={'enabled': True, 'revision_proposals': True},
                  database_path=str(directory / 'review.sqlite3'))
    source_path = ROOT / 'outputs/computer_networks_8e_full_20261123/review.sqlite3'
    source = ReviewRepository(source_path)
    with sqlite3.connect(source_path.resolve().as_uri() + '?mode=ro', uri=True) as connection:
        population = sorted(row[0] for row in connection.execute('SELECT candidate_id FROM candidates'))
    prior_path = args.sample_from if args.sample_from else directory / 'sample.json' if resume else None
    prior = json.loads(prior_path.read_text(encoding='utf-8')) if prior_path else None
    seed = prior['seed'] if prior else secrets.randbits(64)
    selected = args.candidate_id or (prior['candidate_ids'] if prior else random.Random(seed).sample(population, 5))
    if len(selected) != len(set(selected)) or not set(selected) <= set(population):
        raise ValueError('candidate selection contains duplicate or unknown IDs')
    if prior and not set(selected) <= set(prior['candidate_ids']):
        raise ValueError('candidate selection is outside the original sample')
    repository = ReviewRepository(directory / 'review.sqlite3')
    repository.initialize()
    candidates = [source.get_revision(identity) for identity in selected]
    if resume:
        with repository.connect() as connection:
            if connection.execute('SELECT COUNT(*) FROM request_attempts').fetchone()[0]:
                raise ValueError('existing model attempts require explicit reconciliation, never automatic relaunch')
    else:
        for run_id in {c['run_id'] for c in candidates}:
            repository.create_run(source.get_run(run_id))
        for candidate in candidates:
            repository.add_candidate(candidate)
    save('sample.json', {'seed': seed, 'population': len(population), 'candidate_ids': selected,
        'selection': 'explicit candidate IDs' if args.candidate_id else 'same fixed candidates from previous review' if args.sample_from else 'uniform random without replacement; no readiness or outcome filtering',
        'sample_from': str(args.sample_from.resolve()) if args.sample_from else None,
        'consensus': config.get('consensus'), 'budget': config.get('budget'),
        'source_database': str(source_path), 'mode': 'shadow', 'routing': config['routing'],
        'production_written': False})
    completed = []
    def audit(identity):
        try:
            candidate = repository.get_revision(identity)
            manifest = repository.get_run(candidate['run_id'])
            document = load_document_index(manifest['document_path'], candidate.get('source_index_hash'), require_verified=True)
            release = load_release(candidate['ontology_release_path'])
            voters = _configured_validators(config)
            planner = create_planner_client(config)
            calibration = config.get('calibration') or {}
            def asset(key):
                value = calibration.get(key) or ('confidence/calibrator.joblib' if key == 'model_path' else 'confidence/risk_policy.json')
                return str(ROOT / value) if value else None
            result = ReviewOrchestrator(repository, OntologyGuard(load_snapshot(release.snapshot_path)), voters,
                config=config, planner_client=planner, calibrator=load_calibrator(asset('model_path')),
                risk_policy=load_policy(asset('policy_path'))).audit_candidate(identity, candidate['revision'], document,
                    context={'request_cache_namespace': directory.name})
            return {'candidate_id': identity, 'triple': candidate['triple'], 'status': 'completed', 'result': result}
        except Exception as exc:
            from review_agent.review_observability import redact
            return {'candidate_id': identity, 'status': 'failed', 'error': redact(type(exc).__name__ + ': ' + str(exc))}
    print(json.dumps({'directory': str(directory), 'seed': seed, 'selected': selected}), flush=True)
    save('status.json', {'status': 'running', 'selected': selected, 'completed': []})
    # Keep the concrete provider client so durable OS request workers remain
    # available; one candidate uses at most the three committee seats at once.
    with ThreadPoolExecutor(max_workers=1) as pool:
        for future in as_completed([pool.submit(audit, identity) for identity in selected]):
            row = future.result()
            completed.append(row)
            save('results.json', completed)
            save('status.json', {'status': 'completed' if len(completed) == len(selected) else 'running',
                'selected': selected, 'completed': [r['candidate_id'] for r in completed]})
            result = row.get('result') or {}
            print(json.dumps({'candidate_id': row['candidate_id'], 'status': row['status'],
                'decision': result.get('shadow_decision', result.get('decision')), 'error': row.get('error')}, ensure_ascii=True), flush=True)
    with repository.connect() as connection:
        attempts = connection.execute('SELECT state,result_json FROM request_attempts').fetchall()
    save('summary.json', {'selected': len(selected), 'completed': sum(r['status'] == 'completed' for r in completed),
        'failed': sum(r['status'] != 'completed' for r in completed), 'request_attempts': len(attempts),
        'known_input_tokens': sum((json.loads(r[1] or '{}').get('input_tokens') or 0) for r in attempts),
        'known_output_tokens': sum((json.loads(r[1] or '{}').get('output_tokens') or 0) for r in attempts),
        'production_written': False})


if __name__ == '__main__':
    main()
