"""Resolve an explicitly selected, hash-bound model input without subject defaults."""
import hashlib
import json
from pathlib import Path


def active_corpus_path(root):
    root = Path(root).resolve()
    pointer = root / 'config/active_corpus.json'
    if not pointer.exists():
        return None
    selection = json.loads(pointer.read_text(encoding='utf-8'))
    def local(value):
        path = (root / value).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError('Active corpus binding must reference existing workspace files')
        return path
    manifest_path = local(selection['source_manifest'])
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    source = local(selection['model_input'])
    if source != local(manifest['merged_path']) or source.suffix.lower() != '.md':
        raise ValueError('Active corpus source differs from the prepared filtered source')
    if not source.is_relative_to(root / 'mdfiles'):
        raise ValueError('Active corpus source must be inside mdfiles')
    if hashlib.sha256(source.read_bytes()).hexdigest() != manifest['merged_sha256']:
        raise ValueError('Active corpus source changed; regenerate and review its preparation')
    return source


def ensure_model_source(path, root, *, book_source=None):
    """Require the active experiment source unless the workbench resolved a specific book."""
    path, root = Path(path).resolve(), Path(root).resolve()
    if path.is_relative_to(root / 'mdfiles'):
        active = active_corpus_path(root)
        if active is not None and path != active and path != book_source:
            raise ValueError('当前实验已绑定过滤语料，请选择当前过滤版本；原始分段仅用于归档')
    return path
