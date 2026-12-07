"""Explicit, resumable repair of source gaps; historical provider rows stay intact."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import time

from evaluation.full_corpus_budget import CorpusBudgetStopped, digest
from evaluation.full_corpus_experiment import Experiment, SDKAdapter, exclusive_run, read, write
from evaluation.run_power import keep_system_awake
from ontologyBuild.ontology_candidate import (
    RESULT_FIELDS, empty_extraction_result, extract_candidates_from_chunk,
    merge_extraction_results, normalize_extraction_result,
)
from ontologyBuild.release_catalog import ReleaseCatalog
from ontologyBuild.release_service import load_release
from review_agent.llm_clients import OpenAICompatibleClient

CORE_FIELDS = {'candidate_classes', 'candidate_object_properties', 'candidate_datatype_properties'}


def salvage_ontology(value):
    """Retain unchanged, individually valid records; never fill missing facts."""
    if not isinstance(value, dict):
        raise ValueError('Expected a source-generated JSON object')
    kept, rejected = empty_extraction_result(), []
    for field in RESULT_FIELDS:
        values = value.get(field)
        if not isinstance(values, list):
            raise ValueError('Missing or malformed source array: ' + field)
        for ordinal, node in enumerate(values):
            packet = empty_extraction_result()
            packet[field] = [node]
            try:
                normalize_extraction_result(packet, {})
                kept[field].append(deepcopy(node))
            except ValueError as exc:
                rejected.append({'field': field, 'ordinal': ordinal, 'raw': node,
                                 'error_type': type(exc).__name__, 'affects_core_items': field in CORE_FIELDS})
    normalize_extraction_result(kept, {})
    return kept, rejected


def prepare(directory):
    directory = Path(directory).resolve()
    path = directory / 'recovery' / 'plan.json'
    if path.exists():
        return read(path)
    with closing(sqlite3.connect((directory / 'provider_account.sqlite3').as_uri() + '?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        requests = [dict(row) for row in connection.execute('SELECT * FROM requests ORDER BY started')]
    by_owner = defaultdict(list)
    for row in requests:
        by_owner[(row['stage'], row['owner'])].append(row)
    known, unresolved = [], []
    scopes = read(directory / 'scope_manifest.json')
    for ordinal, raw_scope in enumerate(scopes, 1):
        identity = digest(raw_scope)
        unit = directory / 'stream_units' / identity[:20]
        source_file = directory / 'ontology_sources' / (identity + '.json')
        source = read(source_file)
        if source['status'] != 'generated_unreviewed':
            rows = by_owner[('ontology_construction', identity)]
            if len(rows) != 1:
                raise ValueError('Source construction history needs explicit reconciliation: ' + identity)
            original = rows[0]
            entry = {'original_request_id': original['id'], 'stage': original['stage'],
                     'ordinal': ordinal, 'raw_scope': raw_scope, 'scope': source['scope'],
                     'source_file': str(source_file), 'unit_directory': str(unit),
                     'original_state': original['state']}
            (known if original['state'] == 'completed' else unresolved).append(entry)
        for target in sorted((unit / 'triple_sources').glob('*.json')):
            response = read(target)
            if response.get('coverage_status') != 'failed':
                continue
            rows = by_owner[('triple_extraction', target.stem)]
            if len(rows) != 1:
                raise ValueError('Triple request history needs explicit reconciliation: ' + target.stem)
            original = rows[0]
            entry = {'original_request_id': original['id'], 'stage': original['stage'],
                     'ordinal': ordinal, 'raw_scope': raw_scope,
                     'scope': response['attempts'][-1]['scope'], 'response_file': str(target),
                     'unit_directory': str(unit), 'original_state': original['state']}
            unresolved.append(entry)
    plan = {'version': 'explicit_gap_recovery_v1', 'created_at_epoch': time.time(),
            'known_failed_outputs': known, 'unresolved_requests': unresolved,
            'known_count': len(known), 'unresolved_count': len(unresolved),
            'review_remains_paused': True,
            'policy': 'No automatic replay of unknown requests. Original rows/reservations remain untouched.'}
    write(path, plan)
    return plan


def original_request(engine, identity):
    with engine.budget.connect() as connection:
        row = connection.execute('SELECT * FROM requests WHERE id=?', (identity,)).fetchone()
    if row is None:
        raise ValueError('Original provider request not found')
    return dict(row)


def saved_response(engine, identity):
    row = original_request(engine, identity)
    if row['state'] not in {'completed', 'completed_usage_unknown'}:
        raise ValueError('A terminal provider response is required for local recovery')
    return read(row['response_file'])


def split_scope(engine, scope):
    from extract_triplets.pipeline_v4 import source_scope
    start, end = scope['core_start'], scope['core_end']
    if end - start <= 80:
        raise ValueError('Source too short for further source-bound splitting')
    middle = (start + end) // 2
    boundaries = [s['document_end'] for s in engine.index['sentences'] if start + 20 < s['document_end'] < end - 20]
    if boundaries:
        middle = min(boundaries, key=lambda number: abs(number - middle))
    chunk = engine.index['by_chunk_id'][scope['source_chunk_id']]
    return [source_scope(engine.index, chunk, start, middle), source_scope(engine.index, chunk, middle, end)]


def repair_known_ontology(engine, job):
    """Only completed bad outputs enter here; unknown outcomes never get replayed."""
    identity = job['original_request_id']
    original = original_request(engine, identity)
    if original['state'] not in {'completed', 'completed_usage_unknown'}:
        raise ValueError('Known-output recovery cannot replay an unknown request')
    work = engine.directory / 'recovery' / 'known_outputs' / identity
    final = work / 'result.json'
    if final.exists():
        return read(final)
    raw = saved_response(engine, identity)
    rejected = []
    retained = empty_extraction_result()
    if raw.get('finish_reason') == 'stop':
        try:
            retained, rejected = salvage_ontology(json.loads(raw['content']))
            if not any(item['affects_core_items'] for item in rejected):
                result = {'status': 'recovered', 'method': 'retain_valid_records_from_complete_response',
                    'original_request_id': identity, 'result': retained, 'rejected_records': rejected}
                write(final, result)
                return result
        except (ValueError, TypeError):
            pass
    original_client = getattr(engine.builder, '_wrapped_client', engine.builder)
    client = copy(original_client)
    if isinstance(client, OpenAICompatibleClient):
        client._client = None
    binding = read(Path(job['unit_directory']) / 'extraction_release_binding.json')
    release = load_release(binding['ontology_release_path'])
    children = []
    from ontologyBuild.context_builder import OntologyContextBuilder

    def visit(scope, depth):
        target = work / 'children' / (digest(scope) + '.json')
        if target.exists():
            cached = read(target)
            if cached['status'] == 'recovered':
                return cached['result']
            raise ValueError('Unresolved child receipt retained; automatic resend forbidden')
        engine.budget.check()
        engine.budget.stage = 'ontology_construction'
        owner = digest(['known_output_recovery', identity, scope])
        engine.budget.owner = owner
        chunk = {**engine.index['by_chunk_id'][scope['source_chunk_id']],
                 'content': engine.text[scope['context_start']:scope['context_end']]}
        context = OntologyContextBuilder(release.ontology, ontology_path=release.snapshot_path,
            document_id=engine.index['document_id'], max_chars=8000).for_chunk(chunk)
        try:
            extracted = extract_candidates_from_chunk(chunk, retry_count=1, ontology_context=context,
                llm_client=SDKAdapter(client), model=client.model_id, max_output_tokens=8192,
                adaptive_split_on_timeout=False, compact_output=False)
            result = {'status': 'recovered', 'scope': scope, 'result': extracted}
        except CorpusBudgetStopped:
            raise
        except Exception as exc:
            with engine.budget.connect() as connection:
                row = connection.execute('SELECT * FROM requests WHERE owner=? ORDER BY started DESC LIMIT 1', (owner,)).fetchone()
            if row is None or row['state'] not in {'completed', 'completed_usage_unknown'}:
                write(target, {'status': 'unresolved_provider_result', 'scope': scope,
                    'error_type': type(exc).__name__, 'request_id': row['id'] if row else None,
                    'automatic_resend': False})
                raise
            response = read(row['response_file'])
            result = None
            if response.get('finish_reason') == 'stop':
                try:
                    valid, discarded = salvage_ontology(json.loads(response['content']))
                    if not any(item['affects_core_items'] for item in discarded):
                        result = {'status': 'recovered', 'scope': scope, 'result': valid,
                                  'rejected_records': discarded}
                except (ValueError, TypeError):
                    pass
            if result is None:
                if depth >= 2:
                    write(target, {'status': 'known_output_still_invalid', 'scope': scope,
                                   'request_id': row['id'], 'automatic_resend': False})
                    raise ValueError('Known bad output remains after bounded source splitting')
                extracted = merge_extraction_results([visit(child, depth + 1) for child in split_scope(engine, scope)])
                result = {'status': 'recovered', 'scope': scope, 'result': extracted,
                          'method': 'two_children_cover_known_failed_parent'}
        write(target, result)
        children.append(str(target))
        return result['result']

    try:
        parts = [visit(scope, 1) for scope in split_scope(engine, job['scope'])]
        result = {'status': 'recovered', 'method': 'bounded_source_split_after_known_bad_output',
            'original_request_id': identity, 'result': merge_extraction_results([retained, *parts]),
            'rejected_records': rejected, 'children': children}
    except CorpusBudgetStopped:
        raise
    except Exception as exc:
        result = {'status': 'needs_reconciliation', 'original_request_id': identity,
                  'error_type': type(exc).__name__, 'automatic_resend': False}
    finally:
        if isinstance(client, OpenAICompatibleClient) and client._client is not None:
            client._client.close()
    write(final, result)
    return result


def apply_ontology(engine, job, result):
    marker = engine.directory / 'recovery' / 'applied' / (job['original_request_id'] + '.json')
    if marker.exists():
        return read(marker)
    root = Path(job['source_file'])
    unit = engine.unit(job['raw_scope'])
    local = unit.directory / 'ontology_sources' / root.name
    for target in [root, local]:
        if target.exists():
            backup = engine.directory / 'recovery' / 'original_artifacts' / target.relative_to(engine.directory)
            if not backup.exists():
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
    source = {**read(root), 'status': 'generated_unreviewed', 'result': result['result'],
              'human_review_required': False, 'recovery_provenance': {
                  'original_request_id': job['original_request_id'], 'method': result['method'],
                  'replacement_request_id': result.get('replacement_request_id'),
                  'rejected_record_count': len(result.get('rejected_records', [])),
                  'server_outcome_reclassified': False}}
    write(root, source);write(local, source)
    engine.current_ordinal = job['ordinal']
    items = Experiment.ontology_items(unit)
    current = ReleaseCatalog(engine.directory / 'releases').current()
    if items:
        decisions = engine.review_registration(unit, items, current)
        current = engine.register_ontology(unit, items, decisions, current)
    receipt = {'status': 'applied', 'ontology_release': current.binding() if current else None,
               'old_extraction_binding_preserved': True, 'item_count': len(items)}
    write(marker, receipt)
    return receipt


def run_known(directory):
    from evaluation.streaming_corpus_experiment import StreamingExperiment
    engine = StreamingExperiment(directory)
    if engine.review_enabled:
        raise ValueError('Gap recovery requires review to remain paused')
    engine.check_code()
    previous = read(engine.directory / 'status.json')
    engine.state.update(previous)
    plan = prepare(engine.directory)
    jobs = plan['known_failed_outputs']
    status = {'status': 'running_known_output_recovery', 'total': len(jobs), 'completed': 0,
              'applied': 0, 'needs_reconciliation': 0, 'unresolved_old_requests': plan['unresolved_count'],
              'review_remains_paused': True}
    with keep_system_awake() as power, engine.budget.installed():
        status['power_guard'] = power
        write(engine.directory / 'recovery' / 'status.json', status)
        try:
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix='known-source-repair') as pool:
                # Deliver in source order; only this thread publishes ontology.
                for job, result in zip(jobs, pool.map(lambda entry: repair_known_ontology(engine, entry), jobs)):
                    if result['status'] == 'recovered':
                        apply_ontology(engine, job, result);status['applied'] += 1
                    else:
                        status['needs_reconciliation'] += 1
                    status['completed'] += 1
                    status['usage'] = engine.budget.snapshot()
                    status['updated_at_epoch'] = time.time()
                    write(engine.directory / 'recovery' / 'status.json', status)
            status['status'] = 'known_outputs_processed_waiting_unknown_reconciliation'
        except CorpusBudgetStopped as exc:
            status.update(status='stopped_with_pending_recovery', stop_reason=str(exc))
        except BaseException as exc:
            status.update(status='interrupted_with_pending_recovery', error_type=type(exc).__name__)
            raise
        finally:
            status['usage'] = engine.budget.snapshot()
            write(engine.directory / 'recovery' / 'status.json', status)
            # No triple decision or extension review is dispatched here.
            engine.state.update(status=('known_output_recovery_finished_review_paused'
                if status['status'] == 'known_outputs_processed_waiting_unknown_reconciliation'
                else status['status']))
            engine.summarize()
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'run-known'])
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    with exclusive_run(args.output):
        result = prepare(args.output) if args.action == 'prepare' else run_known(args.output)
    print(json.dumps({k: v for k, v in result.items() if not isinstance(v, list)}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
