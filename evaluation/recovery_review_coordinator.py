"""Alternate authorized source recovery and frozen, isolated review batches."""
from __future__ import annotations

import argparse
from copy import copy, deepcopy
from datetime import datetime, timezone
from pathlib import Path
import time
from uuid import uuid4

from evaluation.authorized_corpus_recovery import run as recover
from evaluation.corpus_review_workspace import activate, backup
from evaluation.full_corpus_experiment import exclusive_run, read, write
from evaluation.full_corpus_budget import CorpusBudgetStopped, digest
from evaluation.run_power import keep_system_awake
from evaluation.streaming_corpus_experiment import StreamingExperiment
from review_agent.repository import ReviewRepository


def open_review(engine, directory):
    """Freeze intake separately so continued extraction cannot change its baseline."""
    directory = Path(directory)
    policy_path = directory / 'coordinator_review_policy.json'
    policy = read(policy_path) if policy_path.exists() else {}
    container = Path(policy.get('storage_root') or directory / 'combined_reviews').resolve()
    if policy.get('storage_root') and not container.is_relative_to(Path(__file__).resolve().parents[1] / 'output' / 'formal_review'):
        raise ValueError('Formal review storage must remain in the workspace formal_review directory')
    pointer = directory / 'active_combined_review.json'
    if pointer.exists():
        record = read(pointer)
        root = Path(record['directory']).resolve()
        if not root.is_relative_to(container):
            raise ValueError('Review directory escaped the experiment')
    else:
        root = container / uuid4().hex[:8]
        root.mkdir(parents=True)
        backup(directory / 'review.sqlite3', root / 'review.sqlite3')
        identities = sorted(candidate['candidate_id'] for candidate in engine.all_candidates())
        record = {'directory': str(root), 'candidate_ids': identities, 'review_cursor': 0,
                  'created_at': datetime.now(timezone.utc).isoformat(),
                  'billing_ledger': str(engine.budget.database),
                  'intake_policy': 'frozen_current_population_then_new_ids_in_next_intake',
                  'finished_candidate_ids': []}
        write(root / 'intake.json', record)
        write(pointer, record)
    review = copy(engine)
    review.directory = root
    review.repository = ReviewRepository(root / 'review.sqlite3')
    review.config = deepcopy(engine.config)
    if policy:
        review.config['mode'] = policy['mode']
        review.config.setdefault('routing', {}).update(policy.get('routing') or {})
        review.config.setdefault('neo4j', {})['auto_import_enabled'] = False
        review.config['experiment_execution'] = {'purpose': 'formal_experiment', 'policy_hash': digest(policy)}
        review.config.setdefault('experiment_profile', {})['execution_mode'] = policy['mode']
    review.state = {'stage_status': {}, 'review_enabled': True}
    review.review_enabled = True
    # Source and review phases are sequential; both use the same durable account.
    review.review_workspace = None
    write(root / 'code_fingerprints.json', read(directory / 'code_fingerprints.json'))
    activate(review)
    return review, record


def project(directory, state):
    state['updated_at_epoch'] = time.time()
    write(directory / 'coordinator_status.json', state)
    for name in ('status.json', 'summary.json'):
        current = read(directory / name)
        current.update(execution_mode='construction_extraction_and_review', review_execution_state='enabled',
                       triple_review_enabled=True, coordinator=state)
        for stage in ('agent_review', 'definition_completion', 'ontology_extension', 'impact_reaudit'):
            current.setdefault('stage_status', {})[stage] = 'enabled'
        write(directory / name, current)


def run(directory, grant_id, *, recovery_batch=8, review_batch=2):
    directory = Path(directory).resolve()
    if recovery_batch < 1 or review_batch < 1:
        raise ValueError('Batch sizes must be positive')
    engine = StreamingExperiment(directory)
    if engine.review_enabled:
        raise ValueError('Source recovery must retain its separate extraction-only policy')
    engine.check_code()
    review, intake = open_review(engine, directory)
    state = {'status': 'running', 'review_enabled': True, 'review_mode': review.config.get('mode'),
             'purpose': 'formal_experiment' if review.config.get('mode') == 'active' else 'shadow_observation',
             'recovery_batch': recovery_batch, 'review_batch': review_batch,
             'review_directory': str(review.directory), 'review_database': str(review.repository.database_path),
             'review_population': len(intake['candidate_ids']), 'review_cursor': intake['review_cursor'],
             'billing_ledger': str(engine.budget.database), 'new_unknown_auto_resend': False,
             'source_and_review_phases_overlap': False, 'graph_import_enabled': False}
    original_check = review.budget.check
    def checked_budget():
        review.check_code()
        return original_check()
    review.budget.check = checked_budget
    def progress(stage, completed=None, total=None, **details):
        state['review_stage'] = stage
        state['review_batch_completed'] = completed
        state['review_batch_total'] = total
        project(directory, state)
    review.progress = progress
    try:
        with keep_system_awake():
            while True:
                engine.check_code()
                engine.budget.check()
                recovery_status = read(directory / 'recovery' / 'status.json')
                source_done = recovery_status['completed_jobs'] >= recovery_status['total_jobs']
                review_done = intake['review_cursor'] >= len(intake['candidate_ids'])
                if source_done and review_done:
                    # New source candidates get a new immutable review baseline;
                    # previous workspaces and their decisions remain untouched.
                    finished = set(intake.get('finished_candidate_ids', [])) | set(intake['candidate_ids'])
                    fresh = sorted(c['candidate_id'] for c in engine.all_candidates() if c['candidate_id'] not in finished)
                    if not fresh:
                        state['status'] = 'finished_with_recorded_gaps_and_handoffs'
                        break
                    pointer = directory / 'active_combined_review.json'
                    pointer.rename(review.directory / ('intake_completed_' + uuid4().hex + '.json'))
                    review, intake = open_review(engine, directory)
                    intake.update(candidate_ids=fresh, finished_candidate_ids=sorted(finished), review_cursor=0)
                    write(pointer, intake)
                    state.update(review_population=len(fresh), review_directory=str(review.directory),
                                 review_database=str(review.repository.database_path), review_cursor=0)
                if not source_done:
                    state['phase'] = 'source_recovery'
                    project(directory, state)
                    result = recover(directory, grant_id, start_job=recovery_status['completed_jobs'], max_jobs=recovery_batch)
                    state['recovery'] = {key: result[key] for key in ('completed_jobs', 'total_jobs', 'applied_jobs', 'pending_reconciliation_jobs')}
                    if result['status'] == 'recovery_stopped_with_pending_queue':
                        raise CorpusBudgetStopped(result.get('stop_reason') or result.get('error_type', 'recovery stopped'))
                if intake['review_cursor'] < len(intake['candidate_ids']):
                    state['phase'] = 'agent_review'
                    project(directory, state)
                    candidates = review.all_candidates()
                    identities = set(intake['candidate_ids'][intake['review_cursor']:intake['review_cursor']+review_batch])
                    pending = [candidate for candidate in candidates if candidate['candidate_id'] in identities]
                    if len(pending) != len(identities):
                        raise ValueError('Frozen review candidate missing')
                    with review.budget.installed():
                        review.review_candidates(candidates, pending_candidates=pending)
                    intake['review_cursor'] += len(identities)
                    write(directory / 'active_combined_review.json', intake)
                    state['review_cursor'] = intake['review_cursor']
                state['usage'] = engine.budget.snapshot()
                project(directory, state)
    except BaseException as exc:
        state.update(status='stopped_with_pending_work', error_type=type(exc).__name__, stop_reason=str(exc)[:500])
        raise
    finally:
        state['usage'] = engine.budget.snapshot()
        project(directory, state)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--grant-id', required=True)
    parser.add_argument('--recovery-batch', default=8, type=int)
    parser.add_argument('--review-batch', default=2, type=int)
    args = parser.parse_args()
    with exclusive_run(args.output):
        run(args.output, args.grant_id, recovery_batch=args.recovery_batch, review_batch=args.review_batch)


if __name__ == '__main__':
    main()
