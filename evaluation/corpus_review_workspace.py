"""A persistent, verifiable review copy; raw intake and global billing stay separate."""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from uuid import uuid4

from evaluation.full_corpus_budget import atomic_json, digest
from review_agent.repository import ReviewRepository
from review_agent.shadow_revision import clone

VERSION = 'corpus_review_closure_v1'


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def current_review_complete(repository, candidate_id, revision, config):
    """An old shadow route or interrupted committee is not a completed review."""
    from review_agent.batch import versions_for
    with repository.connect() as connection:
        rows=connection.execute('SELECT a.context_json FROM decisions d JOIN audit_runs a ON a.audit_id=d.audit_id '
            "WHERE d.candidate_id=? AND d.revision=? AND d.active=1 AND a.status='completed'",
            (candidate_id,revision)).fetchall()
    versions=versions_for(config)
    return any((ctx:=json.loads(row[0])).get('independent_review_completed') is True
               and all(ctx.get(k)==v for k,v in versions.items()) for row in rows)


def backup(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)


def activate(engine):
    """Called only at the review boundary, under the experiment's exclusive lock."""
    if getattr(engine, 'review_workspace', None):
        return engine.review_workspace
    root = engine.directory.resolve()
    pointer = root / 'active_review_workspace.json'
    source = root / 'review.sqlite3'
    settings_hash = digest(engine.config)
    if pointer.exists():
        record = json.loads(pointer.read_text(encoding='utf-8'))
        session = Path(record['session']).resolve()
        if not session.is_relative_to(root / 'review_sessions'):
            raise ValueError('review workspace escaped the experiment directory')
        manifest = json.loads((session / 'working' / 'shadow_manifest.json').read_text(encoding='utf-8'))
        if (record['version'] != VERSION or record['settings_hash'] != settings_hash
                or record['source_database'] != str(source)
                or record['source_database_sha256'] != file_hash(source)
                or manifest['source_sha256'] != file_hash(session / 'baseline' / 'review.sqlite3')
                or manifest['database'] != str(session / 'working' / 'review.sqlite3')
                or manifest['source'] != str(session / 'baseline' / 'review.sqlite3')
                or manifest['mode'] != 'isolated_shadow'
                or manifest.get('revision_scope') != 'per_candidate'):
            raise ValueError('review workspace baseline/settings/isolation changed; explicit new intake session required')
    else:
        session = root / 'review_sessions' / uuid4().hex
        # The original remains the extraction baseline. A separate immutable
        # SQLite backup is the source against which every revision is checked.
        before = file_hash(source)
        baseline = session / 'baseline' / 'review.sqlite3'
        backup(source, baseline)
        working = session / 'working'
        clone(baseline, working, allowed_root=session)
        manifest_path = working / 'shadow_manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['revision_scope'] = 'per_candidate'
        atomic_json(manifest_path, manifest)
        if engine.release_root.exists():
            shutil.copytree(engine.release_root, working / 'releases')
        else:
            (working / 'releases').mkdir()
        # Catalogue SQLite state is copied via backup, including committed WAL.
        for name in ('release_catalog.sqlite3',):
            if (engine.release_root / name).exists():
                backup(engine.release_root / name, working / 'releases' / name)
        if before != file_hash(source):
            raise ValueError('raw intake changed while freezing the review workspace')
        record = {'version': VERSION, 'session': str(session), 'settings_hash': settings_hash,
                  'source_database': str(source), 'source_database_sha256': before,
                  'database': str(working / 'review.sqlite3'),
                  'release_root': str(working / 'releases'), 'production_written': False,
                  'billing_ledger': str(root / 'provider_account.sqlite3')}
        atomic_json(session / 'workspace.json', record)
        atomic_json(pointer, record)
    # Never create another CorpusBudget: all copies share the original account.
    engine.repository = ReviewRepository(session / 'working' / 'review.sqlite3')
    engine.repository.initialize()
    engine.release_root = session / 'working' / 'releases'
    engine.config = deepcopy(engine.config)
    engine.config['database_path'] = str(engine.repository.database_path)
    engine.config['ontology_release_root'] = str(engine.release_root)
    engine.review_workspace = record
    engine.state['review_workspace'] = record
    return record
