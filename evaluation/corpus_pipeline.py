"""Bounded construction/extraction overlap within the single metered controller.

Ontology publication stays on the controller thread. Each extraction keeps its
immutable release binding and its own SDK client. No reviewer is run here.
"""
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import copy
import time

from evaluation.full_corpus_budget import CorpusBudgetStopped, OwnerNeedsHuman, digest
from evaluation.full_corpus_experiment import InProcessCorpusClient, read, write
from ontologyBuild.release_catalog import ReleaseCatalog
from review_agent.llm_clients import OpenAICompatibleClient


class CandidateExport:
    """Batch the read-only JSON projection; SQLite and unit receipts stay durable."""
    def __init__(self, engine):
        self.engine = engine
        self.path = engine.directory / 'extracted_candidates.json'
        self.every = engine.streaming_options.get('candidate_export_every_sources', 3)
        self.interval = engine.streaming_options.get('candidate_export_interval_seconds', 180)
        if type(self.every) is not int or self.every < 1 or type(self.interval) not in (int, float) or self.interval <= 0:
            raise ValueError('Positive candidate export batch size and interval required')
        self.dirty_sources = 0
        self.last_export = time.monotonic()
        self.writes, self.elapsed = 0, 0.0

    def completed(self, count=1):
        self.dirty_sources += count

    def flush(self, *, force=False):
        if not force and self.path.exists() and (not self.dirty_sources or
                self.dirty_sources < self.every and time.monotonic() - self.last_export < self.interval):
            return False
        started = time.monotonic()
        candidates = self.engine.all_candidates()
        write(self.path, candidates)
        self.writes += 1
        self.elapsed += time.monotonic() - started
        self.dirty_sources = 0
        self.last_export = time.monotonic()
        self.engine.state['candidate_export'] = {'exported_candidates': len(candidates),
            'exports_this_run': self.writes, 'elapsed_seconds_this_run': round(self.elapsed, 4),
            'exported_at_epoch': time.time(), 'authoritative_store': 'review.sqlite3'}
        return True


def extract_worker(engine, unit, release, receipt):
    # Never project a worker's ordinal/stage into the controller's mutable state.
    def local_progress(stage, completed=None, total=None, **details):
        unit.state.update(stage=stage, completed_in_stage=completed, total_in_stage=total, **details)
    unit.progress = local_progress
    original = getattr(unit.builder, '_wrapped_client', unit.builder)
    client = None
    if isinstance(original, OpenAICompatibleClient):
        client = copy(original)
        client._client = None
        unit.builder = InProcessCorpusClient(client)
    try:
        return engine.extract_prepared(unit, release, receipt, aggregate=False)
    except (OwnerNeedsHuman, ValueError) as exc:
        result = {**receipt, 'status': 'needs_human_with_result',
                  'stage': 'triple_extraction', 'error_type': type(exc).__name__,
                  'automatic_resend': False}
        write(unit.directory / 'receipt.json', result)
        return result
    finally:
        if client is not None and client._client is not None:
            client._client.close()


def throughput_report(engine, started, completed, pending, *, previous_window=None):
    now = time.time()
    with engine.budget.connect() as connection:
        rows = connection.execute('SELECT stage,state,started,finished,input_tokens,output_tokens '
                                  'FROM requests WHERE started>=? ORDER BY started', (started,)).fetchall()
    points = []
    elapsed_provider = 0
    for row in rows:
        end = row['finished'] or now
        elapsed_provider += max(0, end - row['started'])
        points.extend([(row['started'], 1), (end, -1)])
    active = peak = 0
    for _, delta in sorted(points, key=lambda point: (point[0], point[1])):
        active += delta
        peak = max(peak, active)
    coverage = Counter()
    valid = complete = 0
    for entry in completed:
        states = entry['receipt'].get('extraction_coverage_statuses', {})
        coverage.update(states)
        valid += bool(set(states).intersection({'complete_for_supplied_scope', 'partial', 'truncated'}))
        complete += bool(states) and set(states) == {'complete_for_supplied_scope'}
    seconds = max(.001, now - started)
    report = {'version': 'bounded_pipeline_throughput_v1', 'started_at_epoch': started,
              'updated_at_epoch': now, 'elapsed_seconds': round(seconds, 2),
              'extraction_workers': engine.streaming_options['extraction_workers'],
              'max_inflight_sources': engine.streaming_options['extraction_workers'],
              'finished_new_sources': len(completed), 'valid_response_sources': valid,
              'complete_response_sources': complete, 'inflight_sources': len(pending),
              'finished_sources_per_hour': round(len(completed) * 3600 / seconds, 2),
              'valid_response_sources_per_hour': round(valid * 3600 / seconds, 2),
              'provider_requests': len(rows), 'request_states': dict(Counter(r['state'] for r in rows)),
              'provider_stages': dict(Counter(r['stage'] for r in rows)),
              'peak_concurrent_provider_requests': peak,
              'known_tokens': sum((r['input_tokens'] or 0) + (r['output_tokens'] or 0) for r in rows),
              'provider_elapsed_seconds_sum': round(elapsed_provider, 2),
              'provider_time_to_wall_ratio': round(elapsed_provider / seconds, 3),
              'extraction_coverage_statuses': dict(coverage),
              'note': 'Production scopes only, no replay for benchmarking. Rate includes local processing. '
                      'Provider-time/wall ratio measures overlap, not a controlled serial speedup. '
                      'Different source complexity and provider load limit historical comparisons.'}
    target = engine.streaming_options.get('throughput_window_sources', 6)
    if previous_window:
        report['first_window'] = previous_window
    elif len(completed) >= target:
        report['first_window'] = {k: v for k, v in report.items() if k != 'note'}
    return report


def run_pipeline(engine):
    if engine.review_enabled:
        raise ValueError('Bounded corpus pipeline requires review to remain paused')
    workers = engine.streaming_options.get('extraction_workers', 2)
    if type(workers) is not int or not 1 <= workers <= 4:
        raise ValueError('extraction_workers must be an integer between 1 and 4')
    engine.check_code()
    engine.streaming_options['extraction_workers'] = workers
    export = CandidateExport(engine)
    started = time.time()
    completed_ids, waiting, todo = [], [], []
    # Avoid replaying hundreds of status/catalog operations for finished sources.
    for ordinal, scope in enumerate(engine.scopes, 1):
        path = engine.directory / 'stream_units' / digest(scope)[:20] / 'receipt.json'
        receipt = read(path) if path.exists() else {}
        if receipt.get('status') in {'processed', 'needs_human_with_result', 'needs_human_without_seed',
                                     'extracted_pending_review', 'ontology_unavailable_without_seed'}:
            completed_ids.append(digest(scope))
        else:
            todo.append((ordinal, scope))
    pending, newly_finished = {}, []
    first_window = None
    failure = None

    def project():
        nonlocal first_window
        report = throughput_report(engine, started, newly_finished, pending, previous_window=first_window)
        first_window = report.get('first_window')
        write(engine.directory / 'pipeline_throughput.json', report)
        engine.state.update(streaming_completed_sources=len(completed_ids),
            scheduling='bounded_pipeline_v1', extraction_workers=workers,
            inflight_extraction_ordinals=sorted(meta['ordinal'] for meta in pending.values()),
            throughput=report)
        write(engine.directory / 'streaming_progress.json', {'completed_source_ids': completed_ids,
            'waiting_seed_source_ids': [digest(scope) for _, scope in waiting],
            'current_ordinal': engine.current_ordinal})
        engine.progress('source_pipeline', len(completed_ids), len(engine.scopes))

    def finish(block=False):
        nonlocal failure
        if not pending:
            return
        ready = wait(pending, return_when=FIRST_COMPLETED)[0] if block else {f for f in pending if f.done()}
        if not ready:
            return
        for future in ready:
            meta = pending.pop(future)
            try:
                receipt = future.result()
            except BaseException as exc:
                failure = failure or exc
                continue
            completed_ids.append(digest(meta['scope']))
            newly_finished.append({**meta, 'receipt': receipt})
            export.completed()
        # Only the controller updates aggregate files and global progress.
        export.flush()
        project()

    def prepare_and_submit(pool, ordinal, scope, *, skip_registration=False):
        while len(pending) >= workers:
            finish(block=True)
            if failure:
                raise failure
        engine.budget.check()
        engine.check_code()
        engine.current_ordinal = ordinal
        project()
        unit, release, receipt = engine.prepare_one(scope, skip_registration=skip_registration)
        if release is None:
            if receipt['status'] == 'waiting_seed':
                waiting.append((ordinal, scope))
            else:
                completed_ids.append(digest(scope))
            return
        future = pool.submit(extract_worker, engine, unit, release, receipt)
        pending[future] = {'ordinal': ordinal, 'scope': scope}
        finish()
        if failure:
            raise failure

    with engine.budget.installed():
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='corpus-extract') as pool:
            try:
                project()
                for ordinal, scope in todo:
                    prepare_and_submit(pool, ordinal, scope)
                    if waiting and ReleaseCatalog(engine.directory / 'releases').current():
                        backlog = list(waiting)
                        waiting.clear()
                        for old_ordinal, old_scope in backlog:
                            prepare_and_submit(pool, old_ordinal, old_scope, skip_registration=True)
                if waiting and engine.initial_ontology_direct_use:
                    for _, scope in waiting:
                        unit = engine.unit(scope)
                        write(unit.directory / 'receipt.json', {'scope': scope,
                            'status': 'ontology_unavailable_without_seed', 'human_review_required': False,
                            'automatic_resend': False})
                        completed_ids.append(digest(scope))
                    waiting.clear()
            except BaseException as exc:
                failure = failure or exc
            finally:
                # Keep metering installed until every dispatched call has settled.
                while pending:
                    finish(block=True)
                if isinstance(failure, CorpusBudgetStopped):
                    engine.state.update(status='budget_or_operator_stopped_incomplete', stop_reason=str(failure))
                elif failure:
                    engine.state.update(status='interrupted_or_failed_incomplete', error_type=type(failure).__name__)
                else:
                    engine.state['status'] = ('construction_extraction_completed_review_paused' if not waiting
                                              else 'waiting_for_usable_initial_ontology')
                export.flush(force=True)
                project()
                engine.summarize()
    if failure and not isinstance(failure, CorpusBudgetStopped):
        raise failure
