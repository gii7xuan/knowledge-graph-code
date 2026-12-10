"""Find reviewer-selectable terms from the candidate's published ontology."""
from functools import lru_cache

from ontologyBuild.ontology_adapter import normalize_name
from ontologyBuild.release_service import load_release
from schema.candidate_metadata import reference_names
from schema.relation_registry import RelationRegistry

from .admission import candidate_release_path, verify_candidate_release
from .mapping_preflight import definitions
from .ontology_context import _similarity
from .ontology_guard import OntologyGuard, load_snapshot
from .repository import ConflictError


@lru_cache(maxsize=8)
def _catalog(path, manifest_mtime, snapshot_mtime):
    release = load_release(path)
    guard = OntologyGuard(load_snapshot(release.ontology))
    registry = RelationRegistry(release.ontology)
    return release, guard, registry


def _brief(record):
    return {"id": str(record["id"]), "label": record.get("label") or record.get("name") or str(record["id"]),
            "definition": "；".join(definitions(record))[:650]}


def _matches(records, query, seeds, preferences, current):
    suggested = {normalize_name(value) for value in seeds if value}
    ranked = []
    for identity, record in records.items():
        names = {normalize_name(name) for name in reference_names(record)}
        if query:
            if query in names:
                score = 0
            elif any(name.startswith(query) for name in names):
                score = 1
            elif any(query in name for name in names):
                score = 2
            elif any(query in normalize_name(text) for text in definitions(record)):
                score = 3
            else:
                continue
        elif identity == current:
            score = 0
        elif names & suggested:
            score = 1
        elif identity in preferences:
            score = 2
        elif any(seed in name for name in names for seed in suggested):
            score = 3
        else:
            continue
        ranked.append((score, normalize_name(record.get("label")), identity))
    if ranked:
        return [identity for _, _, identity in sorted(ranked)], set()
    terms = query or " ".join(sorted(suggested))
    lexical = [(-score, identity) for identity, record in records.items()
               if terms and (score := _similarity(terms, record)) > 0]
    recalled = [identity for _, identity in sorted(lexical)[:8]]
    return recalled, set(recalled)


def options(repository, candidate_id, *, revision, field, query="", relation_id=None, selected_id=None):
    if field not in {"relation", "head", "tail"} or len(query) > 120:
        raise ValueError("请选择有效的本体检索类型，关键词最多 120 字")
    candidate = repository.get_candidate(candidate_id)
    if candidate["revision"] != revision:
        raise ConflictError("候选已更新，请刷新后重新选择本体映射")
    path = candidate_release_path(candidate, repository.get_run(candidate["run_id"])).resolve()
    release, guard, registry = _catalog(path, (path / "release_manifest.json").stat().st_mtime_ns,
                                        (path / "ontology_snapshot.json").stat().st_mtime_ns)
    verify_candidate_release(candidate, release)
    triple = candidate["triple"]
    hints = candidate.get("extraction_hints") or {}
    query = normalize_name(query)

    def class_labels(references):
        return [str(guard.classes.get(guard.class_index.get(normalize_name(ref)), {}).get("label") or ref)
                for ref in references or []]

    if field == "relation":
        current = triple.get("relation_id")
        kind = "datatype" if triple.get("tail_kind") == "literal" else "object"
        records = {key: value for key, value in registry.properties.items()
                   if key == current or (value["property_kind"] == "data") == (kind == "datatype")}
        selected, recalled = _matches(records, query, [triple.get("surface_relation"), hints.get("relation_id_candidate")], (), current)

        def describe(record):
            is_data = record["property_kind"] == "data"
            return {**_brief(record), "head": class_labels(record.get("domain")),
                    "tail": [str(v) for v in (record.get("range") or record.get("datatypes") or [])
                             if isinstance(v, str)] if is_data else class_labels(record.get("range"))}
    else:
        current = triple.get(field + "_type")
        side = "domain" if field == "head" else "range"
        relation = registry.properties.get(relation_id if relation_id is not None else triple.get("relation_id")) or {}
        bounds = relation.get(side) or []
        preferences = {guard.class_index.get(normalize_name(ref)) for ref in bounds}
        records = guard.classes
        selected, recalled = _matches(records, query, [triple.get(field), hints.get(field + "_type_candidate")], preferences, current)
        semantics = relation.get(side + "_semantics", "all" if guard.snapshot.constraint_semantics == "required_all" else "any")

        def describe(record):
            status = guard._endpoint_status(record["id"], bounds, semantics) if bounds else "unknown"
            return {**_brief(record), "compatibility": status}

    return {"revision": revision, "ontology_release_id": candidate["ontology_release_id"],
            "current": describe(records[current]) if current in records else None,
            "selected": describe(records[selected_id]) if selected_id in records else None,
            "items": [{**describe(records[identity]), "lexical_suggestion": identity in recalled} for identity in selected[:20]]}
