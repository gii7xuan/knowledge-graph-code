"""Deterministic relation aliases and text normalization for review."""
from collections.abc import Mapping
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = "config/relation_synonyms.json"
PUNCTUATION = str.maketrans({"。": ".", "、": ",", "‘": "'", "’": "'", "“": '"', "”": '"'})


def normalize_entity(value):
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKC", value).translate(PUNCTUATION)
    value = re.sub(r"\.{2,}|⋯+", "...", value)
    return " ".join(value.split()).casefold()


def surface_relation(triple):
    return triple.get("surface_relation") or triple.get("relation") or triple.get("relation_id") or ""


@lru_cache(maxsize=32)
def _read_json(path, mtime_ns, size):
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def _file_signature(path):
    if not path:
        return None
    path = ROOT / path
    try:
        info = path.stat()
        return path, info.st_mtime_ns, info.st_size
    except OSError:
        return None


def read_table(path):
    signature = _file_signature(path)
    if signature is None:
        return {}
    try:
        value = _read_json(*signature)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


@lru_cache(maxsize=32)
def _normalizer(project_path, book_path, project_signature, book_signature):
    return SynonymNormalizer({"config_path": project_path}, book_path)


def normalizer_for(config, ontology_path=None):
    project_path = config.get("config_path") or DEFAULT_PATH
    book_path = ontology_path if config.get("use_book_ontology_aliases", True) else None
    return _normalizer(project_path, book_path, _file_signature(project_path), _file_signature(book_path))


def _aliases(table):
    aliases = {}
    for label, variants in table.items():
        target = normalize_entity(label)
        if target and isinstance(variants, (list, tuple)):
            for variant in [label, *variants]:
                if name := normalize_entity(variant):
                    aliases.setdefault(name, set()).add(target)
    return aliases


class SynonymNormalizer:
    def __init__(self, config=None, ontology_path=None):
        config = config or {}
        project = read_table(config.get("config_path") or DEFAULT_PATH)
        self.project = _aliases(project.get("relations") or {})
        book = read_table(ontology_path) if ontology_path and config.get("use_book_ontology_aliases", True) else {}
        self.book = {}
        if book:
            from schema.relation_registry import RelationRegistry

            registry = RelationRegistry(book)
            mapping = book.get("synonym_mapping") or {}
            if isinstance(mapping, dict):
                for alias, target in mapping.items():
                    if isinstance(target, str):
                        relation = registry.properties.get(target) or {}
                        self._add_book_aliases(relation.get("label") or target, [alias])
                    elif isinstance(target, list):
                        relation = registry.properties.get(alias) or {}
                        self._add_book_aliases(relation.get("label") or alias, target)
            for relation in registry.properties.values():
                self._add_book_aliases(relation.get("label") or relation["id"], relation.get("aliases") or [])

    def _add_book_aliases(self, label, variants):
        for alias, targets in _aliases({label: variants}).items():
            self.book.setdefault(alias, set()).update(targets)

    def normalize_relation(self, value):
        name = normalize_entity(value)
        for source, table in (("project_synonym", self.project), ("book_ontology_alias", self.book)):
            targets = table.get(name, ())
            if len(targets) == 1:
                return next(iter(targets)), source
        return name, "open_surface"

    def fields(self, triple):
        surface = surface_relation(triple)
        relation, source = self.normalize_relation(surface)
        return {"surface_relation": surface, "normalized_relation": relation, "normalization_source": source}


def open_relation_hash(relation):
    return hashlib.sha256(relation.encode("utf-8")).hexdigest()
