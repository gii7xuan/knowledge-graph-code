"""Book inventory and read-only workbench projections over existing artifacts."""
import hashlib
import json
import math
import re
import threading
import os
import unicodedata
from uuid import uuid4
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from ontologyBuild.release_catalog import ReleaseCatalog
from ontologyBuild.release_service import load_release
from ontologyBuild.ontology_adapter import iter_classes
from ontologyBuild.auto_publish import property_rows
from review_agent.repository import NotFoundError, ConflictError

UPLOAD_LIMIT = 20 * 1024 * 1024
upload_lock = threading.Lock()

def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {} if default is None else default

def elapsed(start, end=None):
    if not start:
        return 0
    try:
        def parse(value):
            date = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
            return date if date.tzinfo else date.replace(tzinfo=timezone.utc)
        return max(0, (parse(end) if end else datetime.now(timezone.utc)).timestamp() - parse(start).timestamp())
    except (ValueError, TypeError):
        return 0

@lru_cache(maxsize=256)
def text_metadata(path, mtime, size):
    raw = Path(path).read_bytes()
    text = raw.decode('utf-8-sig')
    title = next((line.lstrip('#').strip() for line in text.splitlines() if line.startswith('# ')), Path(path).stem)
    return {'title': title, 'char_count': len(text), 'raw_file_hash': hashlib.sha256(raw).hexdigest()}

@lru_cache(maxsize=64)
def ontology_counts(path, mtime, size):
    """Display-only counts; actual ontology use still performs full release validation."""
    schema = read_json(path)
    classes = schema.get('classes') or {}
    owners = [schema, *(classes.values() if isinstance(classes, dict) else classes)]
    def count(fields):
        return sum(len(owner.get(field) or []) for owner in owners if isinstance(owner, dict) for field in fields)
    return {'class_count': len(classes), 'relation_count': count(('object_properties',)), 'attribute_count': count(('data_properties', 'datatype_properties'))}

class BookCatalog:
    def __init__(self, root, mdfiles, service, build_job=None, extraction_job=None):
        self.root, self.mdfiles, self.service = Path(root).resolve(), Path(mdfiles).resolve(), service
        self.build_job, self.extraction_job = build_job or {}, extraction_job or {}
        self.entries = read_json(self.root / 'config' / 'workbench_books.json').get('books', [])

    def entry_for(self, path):
        relative = self.relative(path)
        return next((entry for entry in self.entries if relative in [entry['markdown_path'], *entry.get('aliases', [])]), None)

    def metadata(self, path):
        stat = path.stat()
        meta = text_metadata(str(path), stat.st_mtime_ns, stat.st_size)
        entry = self.entry_for(path)
        imported = read_json(path.with_suffix('.import.json'))
        title = (entry or {}).get('title') or (imported.get('title') if imported.get('merged_sha256') == meta['raw_file_hash'] else None)
        return {**meta, 'title': title or meta['title']}

    def paths(self):
        return sorted(p for p in self.mdfiles.rglob('*') if p.is_file() and p.suffix.lower() in {'.md', '.markdown'} and self.mdfiles in p.resolve().parents and (not self.entry_for(p) or self.relative(p) == self.entry_for(p)['markdown_path']))

    def book_id(self, path):
        entry = self.entry_for(path)
        if entry:
            return entry['book_id']
        # Preserve familiar IDs for root files; nested paths are also unambiguous.
        relative = Path(path).relative_to(self.mdfiles).as_posix()
        return relative.rsplit('.', 1)[0] if Path(path).suffix.lower() == '.md' else 'markdown_' + hashlib.sha256(relative.encode()).hexdigest()[:20]

    def path_for(self, book_id):
        for entry in self.entries:
            old_ids = [Path(value).relative_to('mdfiles').as_posix().rsplit('.', 1)[0] for value in [entry['markdown_path'], *entry.get('aliases', [])]]
            if book_id in [entry['book_id'], *old_ids]:
                path = (self.root / entry['markdown_path']).resolve()
                if self.mdfiles in path.parents and path.is_file():
                    return path
        path = next((p for p in self.paths() if self.book_id(p) == book_id), None)
        if path is None:
            raise NotFoundError('未找到书籍：' + str(book_id))
        return path

    def relative(self, value):
        if not value:
            return None
        try:
            return (self.root / value).resolve().relative_to(self.root).as_posix()
        except (ValueError, TypeError):
            return None

    def runs(self):
        with self.service.repository.connect() as connection:
            return [json.loads(row[0]) for row in connection.execute('SELECT manifest_json FROM runs ORDER BY created_at DESC, rowid DESC')]

    def matches(self, run, path, metadata=None):
        relative = self.relative(path)
        entry = self.entry_for(path)
        if entry and run.get('document_id') in entry.get('document_ids', []):
            return True
        if run.get('book_id'):
            return run['book_id'] == self.book_id(path)
        if run.get('markdown_path') or run.get('source_path'):
            return any(self.relative(run.get(key)) in [relative, *(entry or {}).get('aliases', [])] for key in ('markdown_path', 'source_path'))
        return bool(metadata and run.get('raw_file_hash') == metadata['raw_file_hash'])

    def publications(self, path):
        relative = self.relative(path)
        matches = []
        # Historical manifests bind publication to source; never assume global current belongs to a book.
        for manifest_path in (self.root / 'runs' / 'ontology').glob('*/manifest.json'):
            manifest = read_json(manifest_path)
            aliases = [name for name in (self.entry_for(path) or {}).get('aliases', []) if '/parts/' not in name]
            if self.relative(manifest.get('markdown_path')) in [relative, *aliases] and manifest.get('ontology_release_id'):
                matches.append({'release_id': manifest['ontology_release_id'], 'published_at': manifest.get('finished_at') or manifest.get('updated_at') or manifest.get('created_at') or '', 'summary': manifest.get('auto_publish_summary', {})})
        # Older books may only retain their immutable release inside an extraction run.
        for run in self.runs():
            identity = run.get('ontology_release_id')
            if identity and self.matches(run, path, self.metadata(path)):
                local = self.relative(run.get('ontology_release_path'))
                if local and (self.root / local / 'release_manifest.json').is_file():
                    matches.append({'release_id': identity, 'release_path': local, 'published_at': run.get('created_at') or '', 'summary': {}})
        records = {(event.get('ontology_release_id') or event.get('release_id')): event for event in ReleaseCatalog(self.root / 'runs' / 'ontology_releases').history()}
        for record in matches:
            record.update({k: v for k, v in records.get(record['release_id'], {}).items() if k in {'published_at', 'ontology_version'}})
        merged = {}
        for record in matches:
            saved = merged.setdefault(record['release_id'], record)
            if record.get('release_path'):
                saved.setdefault('release_path', record['release_path'])
        return sorted(merged.values(), key=lambda r: r['published_at'], reverse=True)

    def ontology(self, book_id, release_id=None, *, include_global=True):
        path = self.path_for(book_id)
        versions = self.publications(path)
        if release_id and release_id not in {r['release_id'] for r in versions}:
            raise NotFoundError('该发布版本不属于当前书籍')
        current = release_id or (versions[0]['release_id'] if versions else None)
        build_job = self.build_job if self.relative(self.build_job.get('markdown_path')) == self.relative(path) else None
        building = build_job and build_job.get('running')
        result = {'book_id': self.book_id(path), 'title': self.metadata(path)['title'], 'markdown_path': self.relative(path), 'status': 'building' if building else 'published' if current else 'unbuilt', 'current_release_id': current, 'releases': versions, 'build_job': build_job, 'schema': {'classes': [], 'relations': [], 'attributes': []}, 'auto_publish_summary': {}}
        if current:
            version = next(row for row in versions if row['release_id'] == current)
            release_path = self.root / 'runs' / 'ontology_releases' / current
            if not (release_path / 'release_manifest.json').is_file() and version.get('release_path'):
                release_path = (self.root / version['release_path']).resolve()
                if self.root not in release_path.parents:
                    raise ValueError('本体发布路径超出工作区')
            release = load_release(release_path)
            if hasattr(release, 'manifest') and release.manifest['release_id'] != current:
                raise ValueError('本体发布版本与历史记录不一致')
            result['release_path'] = self.relative(release_path)
            schema = release.ontology
            def display(row):
                return {**row, 'name': row.get('label') or row.get('name') or row.get('id'), 'parent': row.get('parent') or row.get('subclass_of'), 'description': row.get('description') or row.get('definition') or ''}
            result['schema'] = {'classes': [display(row) for row in iter_classes(schema)], 'relations': [{**display(row), 'property_kind': 'object'} for row in property_rows(schema, 'object')], 'attributes': [{**display(row), 'property_kind': 'data'} for row in property_rows(schema, 'data')]}
            result['auto_publish_summary'] = next((r['summary'] for r in versions if r['release_id'] == current), {})
        elif include_global:
            head = ReleaseCatalog(self.root / 'runs' / 'ontology_releases').current()
            result['global_current_release_id'] = head.manifest['release_id'] if head else None
        return result

    def ontology_summary(self, path):
        versions = self.publications(path)
        current = versions[0] if versions else {}
        identity = current.get('release_id')
        building = self.build_job.get('running') and self.relative(self.build_job.get('markdown_path')) == self.relative(path)
        result = {'status': 'building' if building else 'published' if identity else 'unbuilt', 'release_id': identity, 'version': (identity or '')[:16], 'class_count': 0, 'relation_count': 0, 'attribute_count': 0, 'build_progress': self.build_job.get('progress', {}).get('percent', 0) if building else 0}
        if identity:
            folder = self.root / 'runs/ontology_releases' / identity
            if not (folder / 'release_manifest.json').is_file() and current.get('release_path'):
                folder = (self.root / current['release_path']).resolve()
            if self.root not in folder.resolve().parents:
                raise ValueError('本体发布路径超出工作区')
            snapshot = folder / 'ontology_snapshot.json'
            if snapshot.is_file():
                stat = snapshot.stat()
                result.update(ontology_counts(str(snapshot), stat.st_mtime_ns, stat.st_size))
        return result

    def review_counts(self, run_ids):
        counts = dict.fromkeys(('total', 'auto_accept', 'auto_revise', 'manual_review', 'rejected'), 0)
        if not run_ids:
            return counts
        with self.service.repository.connect() as connection:
            rows = connection.execute('SELECT c.human_status, d.final_decision, COUNT(*) AS n FROM candidates c LEFT JOIN decisions d ON c.latest_decision_id=d.decision_id WHERE c.run_id IN (' + ','.join('?' for _ in run_ids) + ') GROUP BY c.human_status,d.final_decision', run_ids).fetchall()
        for row in rows:
            counts['total'] += row['n']
            key = row['final_decision']
            if row['human_status'] == 'rejected' or key in {'reject', 'auto_reject', 'rejected'}:
                key = 'rejected'
            if key in counts and key != 'total':
                counts[key] += row['n']
        return counts

    def list_books(self, active_path=None):
        runs, books = self.runs(), []
        for path in self.paths():
            stat = path.stat()
            meta = self.metadata(path)
            matched = [r for r in runs if self.matches(r, path, meta)]
            ontology = self.ontology_summary(path)
            latest = matched[0] if matched else {}
            state = read_json(self.root / 'runs' / 'v3' / (latest.get('run_id', '') + '.pending') / 'status.json') if latest else {}
            progress = state.get('progress', {})
            review = self.review_counts([r['run_id'] for r in matched])
            extraction = {'status': latest.get('extraction_status', 'idle'), 'latest_run_id': latest.get('run_id'), 'chunks_done': progress.get('chunks_done', progress.get('completed_chunks', 0)), 'chunks_total': progress.get('chunks_total', progress.get('total_chunks', 0)), 'triplet_count': review['total']}
            if self.relative(self.extraction_job.get('markdown_path')) == self.relative(path):
                extraction.update(status=self.extraction_job.get('status'), latest_run_id=self.extraction_job.get('run_id'), chunks_done=self.extraction_job.get('progress', {}).get('chunks_done', 0), chunks_total=self.extraction_job.get('progress', {}).get('chunks_total', 0))
            books.append({'book_id': self.book_id(path), 'title': meta['title'], 'markdown_path': self.relative(path), 'char_count': meta['char_count'], 'estimated_chunks': math.ceil(meta['char_count'] / 600), 'updated_at': datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(), 'is_active_corpus': bool(active_path and path.resolve() == Path(active_path).resolve()), 'ontology': ontology, 'extraction': extraction, 'review': review})
        totals = self.review_counts([run['run_id'] for run in runs])
        return {'books': books, 'summary': {'total_books': len(books), 'published_ontologies': sum(b['ontology']['status'] == 'published' for b in books), 'total_triplets': totals['total'], 'manual_review_pending': totals['manual_review']}}

    def upload(self, filename, content, *, import_plan=None):
        if not isinstance(filename, str) or not filename or '/' in filename or '\\' in filename or '..' in filename or Path(filename).is_absolute():
            raise ValueError('非法文件名，不能包含路径')
        if Path(filename).suffix.lower() not in {'.md', '.markdown'}:
            raise ValueError('仅支持 .md / .markdown 文件')
        raw = content.encode('utf-8') if isinstance(content, str) else content
        if not isinstance(raw, bytes):
            raise ValueError('上传文件内容无效')
        limit = 100 * 1024 * 1024 if import_plan else UPLOAD_LIMIT
        if len(raw) > limit:
            raise UploadTooLarge('合并文件不能超过 100 MB' if import_plan else '单文件不能超过 20 MB')
        try:
            raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ValueError('文件必须使用 UTF-8 编码')
        name = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', Path(filename).stem).strip('._') or 'book'
        if name.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
            raise ValueError('文件名包含系统保留名称，请重命名后上传')
        target = (self.mdfiles / (name + Path(filename).suffix.lower())).resolve()
        if target.parent != self.mdfiles:
            raise ValueError('文件路径超出书库')
        self.mdfiles.mkdir(parents=True, exist_ok=True)
        with upload_lock:
            sidecar = target.with_suffix('.import.json')
            temporary = sidecar.with_name('.' + sidecar.name + '.' + uuid4().hex + '.tmp')
            created = False
            try:
                if sidecar.exists():
                    raise ConflictError('存在同名书籍导入记录，请更改书名后导入')
                with target.open('xb') as stream:
                    created = True
                    stream.write(raw)
                if import_plan:
                    temporary.write_text(json.dumps(import_plan, ensure_ascii=False, indent=2), encoding='utf-8')
                    os.replace(temporary, sidecar)
            except FileExistsError:
                raise ConflictError('存在同名书籍，请重命名后上传')
            except BaseException:
                if created:
                    target.unlink(missing_ok=True)
                raise
            finally:
                temporary.unlink(missing_ok=True)
        return {'book_id': self.book_id(target), 'title': self.metadata(target)['title'], 'markdown_path': self.relative(target), 'ontology': {'status': 'unbuilt'}}

    def import_book(self, files, *, title=None, order=None, join_mode='auto'):
        from workbench_import import analyse_import
        plan, text = analyse_import(files, title=title, order=order, join_mode=join_mode)
        if not plan['title']:
            raise ValueError('请填写书籍名称')
        normalize_title = lambda value: re.sub(r'\s+', '', unicodedata.normalize('NFKC', value)).casefold()
        if any(normalize_title(self.metadata(path)['title']) == normalize_title(plan['title']) for path in self.paths()):
            raise ConflictError('书库中已存在同名书籍，请核对书名；现有原文不会被覆盖')
        # The title is metadata; do not insert a fabricated heading into the source text.
        filename = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', plan['title']).strip('._') or 'book'
        return self.upload(filename + '.md', text, import_plan=plan), plan

class UploadTooLarge(ValueError):
    pass
