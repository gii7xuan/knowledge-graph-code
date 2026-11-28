"""Once-only, explicitly authorized replay and durable intake of missing sources."""
import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import shutil
import time

from evaluation.corpus_pipeline import CandidateExport
from evaluation.corpus_recovery import (
    apply_ontology, original_request, prepare, repair_known_ontology, salvage_ontology,
)
from evaluation.full_corpus_budget import CorpusBudgetStopped, digest
from evaluation.full_corpus_experiment import Experiment, InProcessCorpusClient, exclusive_run, read, write
from evaluation.run_power import keep_system_awake
from ontologyBuild.release_service import load_release
from review_agent.contracts import candidate_id_for, fact_key_for
from review_agent.llm_clients import OpenAICompatibleClient
from review_agent.repository import NotFoundError, ValidationError, utc_now


def candidate_fingerprint(candidate):
    anchors = candidate.get('evidence_items') or []
    return digest([candidate['triple'], [(item['start'], item['end']) for item in anchors],
                   None if anchors else candidate['source_scope']])


class RecoveryIntake:
    """Append a recovered pool while preserving every old candidate ID/revision."""
    def __init__(self, repository):
        self.repository = repository

    def get_run(self, run_id):
        # This new recovery pool has not been committed. The original run stays
        # present; register_v4_run below validates and appends atomically.
        raise NotFoundError('recovery intake pool not yet committed')

    def register_v4_run(self, manifest, candidates):
        try:
            previous = self.repository.get_run(manifest['run_id'])
        except NotFoundError:
            return self.repository.register_v4_run(manifest, candidates)
        for key in ['run_id', 'source_hash', 'source_index_hash', 'ontology_hash', 'ontology_release_id', 'profile_hash']:
            if previous.get(key) != manifest.get(key):
                raise ValidationError('Recovery cannot change the original run binding: ' + key)
        with self.repository.transaction(immediate=True) as connection:
            rows = connection.execute('SELECT r.candidate_json FROM candidates c JOIN candidate_revisions r '
                'ON r.candidate_id=c.candidate_id AND r.revision=1 WHERE c.run_id=?', (manifest['run_id'],)).fetchall()
            old = [json.loads(row[0]) for row in rows]
            old.sort(key=lambda candidate: candidate['source_ordinal'])
            by_fact = {candidate_fingerprint(candidate): candidate for candidate in old}
            next_ordinal = max((candidate['source_ordinal'] for candidate in old), default=-1) + 1
            additions = []
            for candidate in list(candidates):
                key = candidate_fingerprint(candidate)
                if key in by_fact:
                    continue
                candidate = deepcopy(candidate)
                if (candidate.get('contract_version') != 'extraction_candidate_v4'
                        or candidate.get('run_id') != manifest['run_id']
                        or candidate.get('source_index_hash') != manifest.get('source_index_hash')
                        or candidate.get('ontology_version') != manifest.get('ontology_hash')
                        or candidate.get('document_version') != manifest.get('source_hash')
                        or candidate.get('fact_key') != fact_key_for(candidate)):
                    raise ValidationError('Recovered candidate binding mismatch')
                candidate['source_ordinal'] = next_ordinal
                candidate['candidate_id'] = candidate_id_for(manifest['run_id'], candidate['document_id'],
                    candidate['source_chunk_id'], next_ordinal)
                next_ordinal += 1
                now = utc_now()
                connection.execute('INSERT INTO candidates(candidate_id,run_id,current_revision,row_version,human_status,import_status,created_at,updated_at) '
                    "VALUES(?,?,1,1,'pending','not_queued',?,?)", (candidate['candidate_id'], manifest['run_id'], now, now))
                connection.execute('INSERT INTO candidate_revisions(candidate_id,revision,document_id,document_version,ontology_version,source_chunk_id,section_id,fact_key,candidate_json,created_at) '
                    'VALUES(?,1,?,?,?,?,?,?,?,?)', (candidate['candidate_id'], candidate['document_id'], candidate['document_version'],
                    candidate['ontology_version'], candidate['source_chunk_id'], candidate['section_id'], candidate['fact_key'],
                    json.dumps(candidate, ensure_ascii=False, sort_keys=True), now))
                additions.append(candidate)
                by_fact[key] = candidate
            candidates[:] = [*old, *additions]
        return previous


def clone_builder(engine):
    client = copy(getattr(engine.builder, '_wrapped_client', engine.builder))
    if isinstance(client, OpenAICompatibleClient):
        client._client = None
    return client


def close_builder(client):
    if isinstance(client, OpenAICompatibleClient) and client._client is not None:
        client._client.close()


def replay_unknown(engine, job, grant_id):
    identity = job['original_request_id']
    target = engine.directory / 'recovery' / 'unknown_results' / (identity + '.json')
    if target.exists():
        return read(target)
    engine.budget.check()
    original = original_request(engine, identity)
    if original['state'] != 'unknown':
        raise ValueError('Only the authorized retained unknown population can be replayed')
    request = read(original['request_file'])
    client = clone_builder(engine)
    if request['model'] != client.model_id or request['destination'] != client.base_url.rstrip('/'):
        close_builder(client)
        raise ValueError('Original model or destination differs from the configured recovery channel')
    try:
        with engine.budget.explicit_recovery(identity, grant_id):
            response = client.complete_json(request['payload'], system_prompt=request['system_prompt'], **request['options'])
        outcome = {'status': 'response_saved', 'original_request_id': identity,
                   'response': asdict(response), 'automatic_resend': False}
    except CorpusBudgetStopped:
        raise
    except Exception as exc:
        outcome = {'status': 'replacement_unresolved', 'original_request_id': identity,
                   'error_type': type(exc).__name__, 'automatic_resend': False}
    finally:
        close_builder(client)
    with engine.budget.connect() as connection:
        linked = connection.execute('SELECT replacement_request_id FROM request_recoveries WHERE original_request_id=?', (identity,)).fetchone()
    outcome['replacement_request_id'] = linked[0] if linked else None
    write(target, outcome)
    return outcome


def archive_before_replacement(engine, target):
    backup = engine.directory / 'recovery' / 'original_artifacts' / target.relative_to(engine.directory)
    if target.exists() and not backup.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, backup)


def reconstructed_triple_response(job, outcome, original):
    response = outcome['response']
    try:
        value = json.loads(response['content']) if isinstance(response['content'], str) else response['content']
        if not isinstance(value, dict) or not isinstance(value.get('triplets'), list):
            raise ValueError('Invalid triple response')
        triplets = value['triplets']
        coverage = value.get('coverage_status', 'unknown')
        if coverage not in {'complete_for_supplied_scope', 'partial', 'truncated', 'unknown'}:
            coverage = 'unknown'
    except (ValueError, TypeError):
        # A known returned but unusable output has no validated source coverage.
        # The standard extractor may cover it through new, smaller source scopes.
        triplets, coverage = [], 'partial'
    if response.get('finish_reason') in {'length', 'max_tokens', 'incomplete'}:
        coverage = 'truncated'
    attempt = deepcopy(original['attempts'][-1])
    attempt.update(scope=job['scope'], status='completed' if coverage == 'complete_for_supplied_scope' else 'partial',
        coverage_status=coverage, raw_response=response['content'], response_id=response.get('response_id'),
        model_returned=response.get('returned_model_id'), finish_reason=response.get('finish_reason'),
        usage={'prompt_tokens': response.get('input_tokens'), 'completion_tokens': response.get('output_tokens')},
        recovery_of=job['original_request_id'], replacement_request_id=outcome['replacement_request_id'])
    for key in ['error', 'error_type']:
        attempt.pop(key, None)
    return {'triplets': triplets, 'coverage_status': coverage, 'attempts': [*original['attempts'], attempt],
            'prompt_hash': original['prompt_hash'], 'recovery_provenance': {
                'original_request_id': job['original_request_id'], 'replacement_request_id': outcome['replacement_request_id']}}


def complete_scope_coverage(responses, scope):
    intervals = []
    for response in responses:
        if response.get('coverage_status') != 'complete_for_supplied_scope' or not response.get('attempts'):
            continue
        child = response['attempts'][-1]['scope']
        if child['source_chunk_id'] == scope['source_chunk_id']:
            intervals.append((child['core_start'], child['core_end']))
    cursor = scope['core_start']
    for start, end in sorted(intervals):
        if start > cursor:
            break
        cursor = max(cursor, end)
    return cursor >= scope['core_end']


def apply_triples(engine, job, outcome):
    target = Path(job['response_file'])
    original = read(target)
    if original.get('recovery_provenance', {}).get('replacement_request_id') != outcome['replacement_request_id']:
        archive_before_replacement(engine, target)
        write(target, reconstructed_triple_response(job, outcome, original))
    unit = engine.unit(job['raw_scope'])
    binding = read(unit.directory / 'extraction_release_binding.json')
    release = load_release(binding['ontology_release_path'])
    unit.repository = RecoveryIntake(engine.repository)
    unit.progress = lambda stage, completed=None, total=None, **details: unit.state.update(stage=stage, **details)
    client = clone_builder(engine)
    unit.builder = InProcessCorpusClient(client)
    try:
        candidates = Experiment.extract_triples(unit, release)
        engine.budget.check()
    finally:
        close_builder(client)
    # Intake may have reassigned only new IDs; persist the reconciled pool.
    write(unit.directory / 'extracted_candidates.json', candidates)
    responses = [read(path) for path in (unit.directory / 'triple_sources').glob('*.json')]
    coverage = dict(Counter(row.get('coverage_status', 'unknown') for row in responses))
    receipt = read(unit.directory / 'receipt.json')
    from extract_triplets.pipeline_v4 import source_scope
    raw_scope = job['raw_scope']
    scope = source_scope(engine.index, engine.index['by_chunk_id'][raw_scope['source_chunk_id']],
                         raw_scope['core_start'], raw_scope['core_end'])
    complete = complete_scope_coverage(responses, scope)
    receipt.update(status='extracted_pending_review', candidate_ids=[candidate['candidate_id'] for candidate in candidates],
        extracted_at_epoch=time.time(), extraction_coverage_statuses=coverage, review_status='paused_by_user',
        recovered_scope_coverage='complete' if complete else 'partial',
        recovery_provenance={'original_request_id': job['original_request_id'],
                             'replacement_request_id': outcome['replacement_request_id']})
    write(unit.directory / 'receipt.json', receipt)
    return {'status': 'applied' if complete else 'applied_with_coverage_gap', 'candidate_count': len(candidates)}


def apply_unknown(engine, job, outcome):
    marker = engine.directory / 'recovery' / 'unknown_applied' / (job['original_request_id'] + '.json')
    if marker.exists():
        return read(marker)
    if outcome['status'] != 'response_saved':
        return outcome
    if job['stage'] == 'ontology_construction':
        replacement_job = {**job, 'original_request_id': outcome['replacement_request_id']}
        result = repair_known_ontology(engine, replacement_job)
        if result['status'] == 'recovered':
            result['replacement_request_id'] = outcome['replacement_request_id']
            result = apply_ontology(engine, job, result)
        else:
            return result
    else:
        result = apply_triples(engine, job, outcome)
    result.update(original_request_id=job['original_request_id'], replacement_request_id=outcome['replacement_request_id'])
    write(marker, result)
    return result


def run(directory, grant_id, *, start_job=0, max_jobs=None):
    from evaluation.streaming_corpus_experiment import StreamingExperiment
    engine = StreamingExperiment(directory)
    if engine.review_enabled:
        raise ValueError('Recovery must not resume review')
    if 'evaluation/authorized_corpus_recovery.py' not in read(engine.directory / 'code_fingerprints.json'):
        raise ValueError('Authorized recovery implementation must be frozen before dispatch')
    engine.check_code()
    plan = prepare(engine.directory)
    with engine.budget.connect() as connection:
        row = connection.execute('SELECT request_ids_json FROM request_recovery_grants WHERE grant_id=?', (grant_id,)).fetchone()
    if not row or set(json.loads(row[0])) != {job['original_request_id'] for job in plan['unresolved_requests']}:
        raise ValueError('Grant does not match the frozen unknown population')
    jobs = [dict(job, kind='known') for job in plan['known_failed_outputs']]
    jobs += [dict(job, kind='unknown') for job in plan['unresolved_requests']]
    jobs.sort(key=lambda job: (job['ordinal'], job['stage'] != 'ontology_construction', job['original_request_id']))
    total_jobs = len(jobs)
    if not 0 <= start_job <= total_jobs or (max_jobs is not None and max_jobs < 1):
        raise ValueError('Invalid recovery batch range')
    previous_status = read(engine.directory / 'recovery' / 'status.json') if (engine.directory / 'recovery' / 'status.json').exists() else {}
    if start_job and (previous_status.get('completed_jobs') != start_job or previous_status.get('total_jobs') != total_jobs):
        raise ValueError('Recovery cursor does not match the durable queue')
    jobs = jobs[start_job:start_job + max_jobs if max_jobs is not None else None]
    engine.state.update(read(engine.directory / 'status.json'))
    engine.state['status'] = 'running_authorized_gap_recovery'
    status = {'status': 'running_authorized_gap_recovery', 'total_jobs': total_jobs,
              'authorized_original_requests': plan['unresolved_count'], 'grant_id': grant_id,
              'completed_jobs': start_job, 'applied_jobs': previous_status.get('applied_jobs', 0) if start_job else 0,
              'pending_reconciliation_jobs': previous_status.get('pending_reconciliation_jobs', 0) if start_job else 0,
              'review_remains_paused': True, 'max_parallel_provider_requests': 3}
    export = CandidateExport(engine)
    failure = None

    def work(job):
        return repair_known_ontology(engine, job) if job['kind'] == 'known' else replay_unknown(engine, job, grant_id)

    with keep_system_awake() as power, engine.budget.installed():
        status['power_guard'] = power
        write(engine.directory / 'recovery' / 'status.json', status)
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix='authorized-source-repair') as pool:
            pending, iterator = deque(), iter(jobs)

            def fill():
                while len(pending) < 2:
                    job = next(iterator, None)
                    if job is None:
                        break
                    pending.append((job, pool.submit(work, job)))

            try:
                fill()
                while pending:
                    job, future = pending.popleft()
                    result = future.result()
                    engine.budget.check()
                    engine.check_code()
                    # Two replay workers plus one possible continuation on this
                    # thread keep all source/probe calls within three in flight.
                    fill()
                    engine.current_ordinal = job['ordinal']
                    if job['kind'] == 'known':
                        if result['status'] == 'recovered':
                            result = apply_ontology(engine, job, result)
                    else:
                        result = apply_unknown(engine, job, result)
                    if result['status'] == 'applied':
                        status['applied_jobs'] += 1
                    else:
                        status['pending_reconciliation_jobs'] += 1
                    status['completed_jobs'] += 1
                    status['current_source_ordinal'] = job['ordinal']
                    status['last_result_status'] = result['status']
                    status['usage'] = engine.budget.snapshot()
                    status['updated_at_epoch'] = time.time()
                    export.completed();export.flush()
                    write(engine.directory / 'recovery' / 'status.json', status)
                status['status'] = ('authorized_recovery_batch_completed' if status['completed_jobs'] < total_jobs else
                    'authorized_recovery_finished_with_gaps' if status['pending_reconciliation_jobs']
                    else 'authorized_recovery_finished_review_paused')
            except BaseException as exc:
                failure = exc
                status.update(status='recovery_stopped_with_pending_queue', error_type=type(exc).__name__)
                if isinstance(exc, CorpusBudgetStopped):
                    status['stop_reason'] = str(exc)
            finally:
                # Metering remains installed while already sent calls settle.
                for _, future in pending:
                    try:
                        future.result()
                    except BaseException:
                        pass
        export.flush(force=True)
        status['usage'] = engine.budget.snapshot()
        write(engine.directory / 'recovery' / 'status.json', status)
        engine.state.update(status=status['status'])
        engine.summarize()
    if failure and not isinstance(failure, CorpusBudgetStopped):
        raise failure
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--grant-id', required=True)
    args = parser.parse_args(argv)
    with exclusive_run(args.output):
        result = run(args.output, args.grant_id)
    print(json.dumps({key: value for key, value in result.items() if key != 'usage'}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
