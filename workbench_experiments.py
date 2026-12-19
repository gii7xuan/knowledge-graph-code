"""Read the book runner's progress receipts without opening its database for writes."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re


def record(path):
    try:
        if path.is_symlink():
            return {}
        value = json.loads(path.read_text(encoding='utf-8-sig'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', value) is not None


def experiments(root):
    base = Path(root).resolve() / 'outputs' / 'book_experiments'
    for folder in base.glob('*'):
        if not valid_id(folder.name) or folder.resolve().parent != base:
            continue
        state = record(folder / 'status.json')
        if state:
            yield folder, state


def monitor_sources(root):
    for folder, state in experiments(root):
        review = record(folder / 'review_status.json')
        run_id = state.get('extraction_run_id')
        database = folder / 'review.sqlite3'
        if valid_id(run_id) and review.get('run_id') == run_id and database.is_file() and database.resolve().parent == folder:
            yield {'id': 'book_experiment:' + folder.name, 'label': state.get('title') or folder.name,
                   'kind': 'book_experiment', 'database': str(database), 'experiment_dir': str(folder),
                   'run_id': run_id, 'progress_file': 'review_status.json'}


def updated_at(path):
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    except OSError:
        return None


def task(kind, status, path, *, run_id=None, done=None, total=None, failed=None, count=None, phase=None, model=None):
    return {'kind': kind, 'status': status, 'run_id': run_id, 'done': done, 'total': total,
            'failed': failed, 'candidate_count': count, 'phase': phase, 'model': model, 'updated_at': updated_at(path)}


def build_task(folder, state, model):
    status = state.get('ontology_status') or ('running' if state.get('stage') == 'ontology_construction' else 'waiting')
    status = {'succeeded': 'completed', 'succeeded_empty': 'completed'}.get(status, status)
    progress = state.get('ontology_progress') or {}
    return task('ontology', status, folder / 'status.json', run_id=state.get('ontology_run_id'),
                done=progress.get('completed_chunks'), total=progress.get('total_chunks'),
                failed=progress.get('failed_chunks'), model=model)


def extraction_task(root, run_id, book_id, kind, model):
    runs = Path(root).resolve() / 'runs' / 'v3'
    receipt_dir, manifest_dir = runs / (run_id + '.pending'), runs / run_id
    if any(p.resolve().parent != runs for p in (receipt_dir, manifest_dir)):
        return None
    receipt_path, manifest_path = receipt_dir / 'status.json', manifest_dir / 'manifest.json'
    receipt, manifest = record(receipt_path), record(manifest_path)
    if any(value and (value.get('run_id') != run_id or value.get('book_id') != book_id) for value in (receipt, manifest)):
        return None
    if not (manifest or receipt):
        return None
    progress = receipt.get('progress') or {}
    status = manifest.get('extraction_status') or receipt.get('status') or 'waiting'
    status = {'completed_for_selected_policy': 'completed', 'interrupted_or_failed': 'failed',
              'persistence_failed': 'failed'}.get(status, status)
    return task(kind, status, manifest_path if manifest else receipt_path, run_id=run_id,
                done=progress.get('completed_chunks'), total=progress.get('total_chunks'),
                failed=progress.get('failed_scopes'),
                count=manifest.get('extraction_candidate_count', progress.get('candidate_count')), model=model)


def extraction_tasks(root, state, model):
    current = state.get('extraction_run_id')
    original = state.get('extraction_original_run_id') or current
    if not valid_id(original):
        return []
    runs = Path(root).resolve() / 'runs' / 'v3'
    gaps = sorted({path.name.removesuffix('.pending') for path in runs.glob(original + '_gap*')
                   if valid_id(path.name.removesuffix('.pending'))})
    stages = [(original, 'extraction'), *((item, 'extraction_recovery') for item in gaps)]
    if valid_id(current) and current != original:
        stages.append((current, 'extraction_combined'))
    return [entry for run, kind in stages
            if (entry := extraction_task(root, run, state.get('book_id'), kind, model))]


def review_task(folder, state):
    path = folder / 'review_status.json'
    progress = record(path)
    run_id = state.get('extraction_run_id')
    if progress.get('run_id') != run_id:
        progress = {}
    handoff = record(folder / 'review_handoff_status.json')
    pending = {'upstream_incomplete': 'waiting_for_coverage', 'gap_recovery_incomplete': 'waiting_for_coverage',
               'recovering_extraction': 'waiting_for_coverage', 'handoff_failed': 'failed',
               'review_incomplete': 'incomplete', 'awaiting_extraction': 'waiting'}
    status = progress.get('status') or pending.get(handoff.get('status'), 'waiting')
    if status == 'completed' and (progress.get('failed') or progress.get('interrupted')):
        status = 'incomplete'
    models = state.get('reviewers') or {}
    result = task('review', status, path if progress else folder / 'review_handoff_status.json', run_id=run_id,
                  done=progress.get('completed'), total=progress.get('selected', progress.get('total')),
                  failed=(progress.get('failed', 0) + progress.get('interrupted', 0)) if progress else None,
                  phase=progress.get('phase'), model=(models.get('judge_c') or {}).get('model'))
    database = folder / 'review.sqlite3'
    if progress and valid_id(run_id) and database.is_file() and database.resolve().parent == folder:
        result['monitor_source_id'] = 'book_experiment:' + folder.name
    return result


def revision_tasks(folder, review):
    path = folder / 'auto_revision_status.json'
    progress = record(path)
    if not review.get('monitor_source_id') or progress.get('run_id') != review['run_id']:
        return []
    revision = progress.get('revision') or {}
    recheck = progress.get('recheck') or {}
    status = progress.get('status', 'waiting')
    revision_complete = revision.get('done') == revision.get('total')
    recheck_status = status if revision_complete or recheck.get('total') else (
        'waiting' if status == 'running' else status)
    return [
        {**task('auto_revision', 'completed' if revision_complete else status, path,
                run_id=review['run_id'], done=revision.get('done'), total=revision.get('total'),
                model=progress.get('model')),
         'monitor_source_id': review['monitor_source_id'],
         'applied': revision.get('applied'), 'manual': revision.get('manual')},
        {**task('source_recheck', recheck_status, path,
                run_id=review['run_id'], done=recheck.get('done'), total=recheck.get('total'),
                failed=recheck.get('failed'), model=' · '.join(progress.get('recheck_models') or [])),
         'monitor_source_id': review['monitor_source_id'],
         'result_counts': recheck.get('result_counts') or {}},
    ]


def book_experiment_tasks(root, book_id=None):
    result = []
    for folder, state in experiments(root):
        if book_id and state.get('book_id') != book_id:
            continue
        model = ((state.get('protocol') or {}).get('builder_and_extractor') or {}).get('model')
        source = folder / 'preparation' / 'source_manifest.json'
        source_status = 'completed' if source.is_file() else state.get('status', 'waiting')
        steps = [task('source', source_status, source,
                      total=state.get('selected_scopes')), build_task(folder, state, model)]
        steps.extend(extraction_tasks(root, state, model) or [task('extraction', 'waiting', folder / 'status.json')])
        review = review_task(folder, state)
        steps.append(review)
        steps.extend(revision_tasks(folder, review))
        result.append({'id': folder.name, 'title': state.get('title') or folder.name, 'book_id': state.get('book_id'),
                       'status': state.get('status'), 'tasks': steps,
                       'updated_at': max((step['updated_at'] or '' for step in steps), default='')})
    return sorted(result, key=lambda item: item['updated_at'], reverse=True)
