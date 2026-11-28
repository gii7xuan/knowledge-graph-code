"""Resolve extraction hints and exact names before freezing review metadata."""
from copy import deepcopy

from ontologyBuild.ontology_adapter import iter_classes, normalize_name
from .relation_registry import RelationRegistry


def reference_names(item):
    return [str(value) for value in (item.get('id'), item.get('label'), item.get('name'),
        *(item.get('aliases') or []),
        *(label.get('value') for label in item.get('labels', []) if isinstance(label, dict))) if value]


def unique_class_id(classes, value):
    if isinstance(value, str) and value in classes:
        return value
    key = normalize_name(value)
    matches = {identity for identity, item in classes.items()
               if key and any(normalize_name(name) == key for name in reference_names(item))}
    return next(iter(matches)) if len(matches) == 1 else None


def bind_metadata(candidate, ontology, *, extraction_hints=None):
    """Bind legal extraction hints or unique names; neither is semantic approval.

    This returns a copy and must be called before persisting the revision. It does
    not approve semantics, change source expressions, or grant graph admission.
    """
    result = deepcopy(candidate)
    triple = result['triple']
    registry = RelationRegistry(ontology)
    hints = extraction_hints or {}
    if not triple.get('relation_id'):
        hint = hints.get('relation_id_candidate')
        resolved = ({'relation_id': hint} if isinstance(hint, str) and hint in registry.properties else
                    registry.resolve_references(hint) if isinstance(hint, str) and hint.strip() else {'relation_id': None})
        source = 'extraction_relation_hint'
        if not resolved.get('relation_id'):
            resolved = registry.resolve_references(triple.get('surface_relation'), triple.get('relation_label'))
            source = 'unique_alias_auto_bind'
        if resolved.get('relation_id'):
            triple.update(relation_id=resolved['relation_id'],
                          relation_label=registry.properties[resolved['relation_id']].get('label'),
                          relation_mapping_source=source, mapping_status='pending_semantic_review')
    classes = {str(item['id']): item for item in iter_classes(ontology)}
    for side in ('head', 'tail'):
        if side == 'tail' and triple.get('tail_kind', 'entity') != 'entity':
            triple['tail_type'] = None
            continue
        field = side + '_type'
        if triple.get(field):
            continue
        supplied = hints.get(field + '_candidate')
        # A missing hint can use an exact class mention, but an ambiguous or
        # invalid explicit hint must not silently fall back to a different type.
        reference = supplied or triple.get(side)
        identity = unique_class_id(classes, reference)
        if identity:
            triple[field] = identity
            triple[field + '_source'] = 'extraction_type_hint' if supplied else 'unique_class_name'
    return result
