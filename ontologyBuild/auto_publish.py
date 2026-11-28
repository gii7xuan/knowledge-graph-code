"""Deterministic schema export and contract enrichment; no model calls."""
from copy import deepcopy
import hashlib
import json
import math

from .ontology_adapter import iter_classes, normalize_name
from review_agent.ontology_guard import validate_ontology

VERSION = 'ontology_auto_lint_v1'


class OntologyLintError(ValueError):
    def __init__(self, report):
        self.report = report
        super().__init__('ontology auto lint failed: ' + str(report.get('validation', {}).get('errors', [])))


def values(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def names(item):
    return [str(v) for v in (item.get('id'), item.get('label'), item.get('name'),
        *values(item.get('aliases')), *(r.get('value') for r in item.get('labels', []) if isinstance(r, dict))) if v]


def has_definition(item):
    for field in ('definition', 'description', 'definitions'):
        for value in values(item.get(field)):
            text = value.get('value') or value.get('text') if isinstance(value, dict) else value
            if isinstance(text, str) and text.strip():
                return True
    return False


def property_rows(schema, kind):
    """Lift nested properties without losing inference, frequency or OWL metadata."""
    fields = ('object_properties',) if kind == 'object' else ('data_properties', 'datatype_properties')
    for owner_id, owner in [(None, schema), *((str(c['id']), c) for c in iter_classes(schema))]:
        for field in fields:
            raw = owner.get(field) or []
            if not isinstance(raw, (list, dict)):
                raise ValueError('illegal property collection: ' + field)
            for key, value in raw.items() if isinstance(raw, dict) else [(None, item) for item in raw]:
                item = deepcopy(value) if isinstance(value, dict) else {'id': key or value, 'label': value}
                identity = item.get('id') or key or item.get('field') or item.get('name') or item.get('label')
                if not isinstance(identity, str) or not identity.strip():
                    raise ValueError('property has no valid identity')
                item['id'] = identity
                item.setdefault('label', item.get('name') or identity)
                if owner_id and not item.get('domain'):
                    item['domain'] = [owner_id]
                yield item


def export_project_schema(base, candidates, *, source_chunks=()):
    """Materialize structurally validated candidates instead of a preview-only copy."""
    schema = deepcopy(base)
    schema['classes'] = {}
    export_repairs = []
    for row in iter_classes(base):
        identity = row.get('id')
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError('class has no valid identity')
        if identity not in schema['classes']:
            schema['classes'][identity] = row
        else:
            existing = schema['classes'][identity]
            for field, value in row.items():
                if field in {'parents', 'aliases', 'subclasses'}:
                    existing[field] = sorted(set(values(existing.get(field)) + values(value)))
                elif not existing.get(field):
                    existing[field] = deepcopy(value)
            export_repairs.append({'code': 'DUPLICATE_ID_MERGED', 'id': identity, 'kind': 'class'})
    for field, kind in (('object_properties', 'object'), ('data_properties', 'data')):
        merged = {}
        for row in property_rows(base, kind):
            if row['id'] in merged:
                export_repairs.append({'code': 'DUPLICATE_ID_MERGED', 'id': row['id'], 'kind': kind})
            current = merged.setdefault(row['id'], {})
            for name, value in row.items():
                if name in {'domain', 'range', 'aliases'}:
                    current[name] = sorted(set(values(current.get(name)) + values(value)))
                elif not current.get(name):
                    current[name] = value
        schema[field] = merged
    for row in schema['classes'].values():
        for field in ('object_properties', 'data_properties', 'datatype_properties'):
            row.pop(field, None)
    schema.pop('datatype_properties', None)
    exported, skipped = [], []
    source_texts = {chunk['chunk_id']: chunk.get('content', '') for chunk in source_chunks}

    def eligible(item):
        # Dependency-pending references are resolved jointly in the final schema.
        if item.get('validation_status') == 'passed':
            return item.get('format_passed') is not False and item.get('evidence_passed') is not False
        if item.get('validation_status') == 'dependency_pending':
            evidence = item.get('evidence') or []
            return bool(evidence) and all(isinstance(piece, dict) and piece.get('text')
                and piece.get('chunk_id') in source_texts and piece['text'] in source_texts[piece['chunk_id']] for piece in evidence)
        return False

    def identity(item, kind, collection):
        label = str(item.get('normalized_name') or item.get('name') or item.get('property_name') or '').strip()
        if not label:
            raise ValueError('cannot export an unnamed ontology candidate')
        explicit = item.get('matched_existing_class') or item.get('matched_existing_property') or item.get('matched_existing_constraint')
        matches = [key for key, row in collection.items() if normalize_name(label) in {normalize_name(n) for n in names(row)}]
        return (explicit if explicit in collection else matches[0] if len(matches) == 1 else
                str(item.get('id') or kind + '_' + hashlib.sha256(label.encode('utf-8')).hexdigest()[:20])), label

    for section, collection, kind in (
        ('candidate_classes', schema['classes'], 'class'),
        ('candidate_object_properties', schema['object_properties'], 'object_property'),
        ('candidate_datatype_properties', schema['data_properties'], 'data_property'),
        ('candidate_constraints', schema['object_properties'], 'object_property')):
        for item in candidates.get(section, []):
            if not eligible(item):
                skipped.append({'candidate_id': item.get('candidate_id'), 'validation_status': item.get('validation_status')})
                continue
            key, label = identity(item, kind, collection)
            row = collection.setdefault(key, {'id': key, 'label': label})
            row.setdefault('aliases', [])
            row['aliases'] = sorted(set(values(row['aliases']) + values(item.get('aliases'))))
            row['support_count'] = row.get('support_count', 0) + len(item.get('evidence') or [])
            if item.get('definition_candidate') and not has_definition(row):
                row['definition'] = item['definition_candidate']
            if kind == 'class':
                if item.get('parent_candidate') and not row.get('parents') and not row.get('parent'):
                    row['parents'] = values(item['parent_candidate'])
            else:
                for field in ('domain', 'range'):
                    if item.get(field + '_candidate') and not row.get(field):
                        row[field] = values(item[field + '_candidate'])
                if kind == 'data_property' and item.get('range_datatype') and not row.get('datatype'):
                    row['datatype'] = item['range_datatype']
            exported.append({'candidate_id': item.get('candidate_id'), 'schema_id': key})
    schema.setdefault('normalization', {}).update(candidate_policy='deterministic_auto_publish', exported_candidates=exported,
                                                 excluded_candidates=skipped, export_repairs=export_repairs)
    return schema


def auto_lint_and_enrich_ontology(ontology):
    """Return a new schema and a full repair report, or fail before publication."""
    if not isinstance(ontology, dict) or not ontology.get('classes'):
        raise ValueError('empty ontology or illegal ontology structure')
    result = deepcopy(ontology)
    report = {'version': VERSION, 'repairs': deepcopy((result.get('normalization') or {}).get('export_repairs', [])),
              'warnings': [], 'llm_calls': 0}
    repairs = report['repairs']

    def collect(rows, kind):
        merged = {}
        for item in rows:
            key = str(item.get('id') or '').strip()
            if not key:
                raise ValueError('ontology element is missing an ID')
            if key not in merged:
                merged[key] = deepcopy(item)
                merged[key]['id'] = key
            else:
                target = merged[key]
                for field, value in item.items():
                    if field in {'aliases', 'parents', 'domain', 'range'}:
                        target[field] = sorted(set(values(target.get(field)) + values(value)))
                    elif not target.get(field):
                        target[field] = deepcopy(value)
                    elif target[field] != value:
                        repairs.append({'code': 'DUPLICATE_FIELD_RETAINED', 'id': key, 'field': field,
                                        'retained': target[field], 'discarded': value})
                repairs.append({'code': 'DUPLICATE_ID_MERGED', 'id': key, 'kind': kind})
        return merged

    classes = collect(iter_classes(result), 'class')
    objects = collect(property_rows(result, 'object'), 'object')
    data = collect(property_rows(result, 'data'), 'data')
    if set(objects) & set(data):
        raise ValueError('property ID used for both object and data properties')
    root = next((key for key in sorted(classes) if normalize_name(classes[key].get('label') or key) in {'entity', 'thing'}), None)
    class_names = {}
    for identity, item in classes.items():
        for name in names(item):
            class_names.setdefault(normalize_name(name), set()).add(identity)

    def root_id():
        nonlocal root
        if root is None:
            root = 'Thing'
            while root in classes:
                root += '_root'
            classes[root] = {'id': root, 'label': 'Thing', 'parents': [], 'definition': '通用对象根类。',
                             'definition_source': 'deterministic_contract_fallback'}
            repairs.append({'code': 'ROOT_CLASS_ADDED', 'id': root})
            for name in names(classes[root]):
                class_names.setdefault(normalize_name(name), set()).add(root)
        return root

    def resolve(ref):
        if isinstance(ref, str) and ref in classes:
            return ref
        matches = class_names.get(normalize_name(ref), set())
        return next(iter(matches)) if len(matches) == 1 else None

    for key, row in list(classes.items()):
        for child in values(row.get('subclasses')):
            child_id = resolve(child)
            if child_id:
                child_row = classes[child_id]
                child_row['parents'] = list(dict.fromkeys(values(child_row.get('parents')) + values(child_row.get('parent')) + [key]))
    for key, row in list(classes.items()):
        parents = values(row.get('parents')) or values(row.get('parent'))
        resolved = []
        for parent in parents:
            target = resolve(parent)
            if target is None:
                target = root_id()
                repairs.append({'code': 'DANGLING_PARENT_REATTACHED', 'id': key, 'reference': parent, 'target': target})
                if key == target:
                    continue
            resolved.append(target)
        row['parents'] = sorted(set(resolved))
        row['parent'] = row['parents'][0] if row['parents'] else None
        row.pop('subclasses', None)  # Reconstructed below from canonical parent edges.
    for row in classes.values():
        for field in ('object_properties', 'data_properties', 'datatype_properties'):
            row.pop(field, None)  # The adapter has already lifted these to the top level.
    for kind, properties in (('object', objects), ('data', data)):
        for key, row in properties.items():
            for field in ('domain', 'range') if kind == 'object' else ('domain',):
                refs = values(row.get(field)) or values(row.get(field + '_candidate'))
                resolved = [resolve(ref) for ref in refs]
                if not resolved or any(ref is None for ref in resolved):
                    parent_ref = row.get(field + '_parent_candidate') or (row.get('cluster_parent_constraints') or {}).get(field)
                    fallback = resolve(parent_ref) if parent_ref else None
                    fallback = fallback or root_id()
                    resolved = [ref or fallback for ref in resolved] or [fallback]
                    repairs.append({'code': 'ENDPOINT_CONSTRAINT_FALLBACK', 'id': key, 'field': field,
                                    'original': refs, 'fallback': fallback})
                row[field] = sorted(set(resolved))
            if kind == 'data' and not (row.get('datatype') or row.get('range_datatype') or row.get('datatypes')):
                row['datatype'] = 'string'
                repairs.append({'code': 'DATATYPE_STRING_FALLBACK', 'id': key})

    def deduplicate_aliases(elements, kind):
        def frequency(row):
            try:
                score = float(row.get('frequency') or row.get('support_count') or 0)
                return score if math.isfinite(score) and score >= 0 else 0
            except (TypeError, ValueError):
                return 0
        owners = {}
        for key, row in elements.items():
            for name in names(row):
                owners.setdefault(normalize_name(name), set()).add(key)
        for alias, keys in sorted(owners.items()):
            if not alias or len(keys) < 2:
                continue
            winner = min(keys, key=lambda key: (0 if normalize_name(key) == alias else 1,
                0 if normalize_name(elements[key].get('label')) == alias else 1,
                -frequency(elements[key]), key))
            for key in sorted(keys - {winner}):
                row = elements[key]
                row['aliases'] = [name for name in values(row.get('aliases')) if normalize_name(name) != alias]
                row['labels'] = [label for label in row.get('labels', []) if normalize_name(label.get('value')) != alias]
                for field in ('label', 'name'):
                    if normalize_name(row.get(field)) == alias:
                        row[field] = str(row[field]) + ' [' + key + ']'
                repairs.append({'code': 'AMBIGUOUS_ALIAS_REMOVED', 'kind': kind, 'normalized_alias': alias,
                                'retained_by': winner, 'removed_from': key})
    deduplicate_aliases(classes, 'class')
    deduplicate_aliases({**objects, **data}, 'relation')
    from schema.relation_registry import RelationRegistry
    unresolved = [alias for alias, ids in RelationRegistry({'object_properties': objects, 'data_properties': data}).aliases.items() if len(ids) > 1]
    if unresolved:
        raise ValueError('irreducible relation ID/name conflicts: ' + str(sorted(unresolved)))
    for key, row in classes.items():
        if not has_definition(row):
            row['definition'] = str(row.get('label') or key) + '；上位类：' + ', '.join(row.get('parents') or ['通用对象']) + '。'
            row['definition_source'] = 'deterministic_contract_fallback'
            repairs.append({'code': 'DEFINITION_ENRICHED', 'id': key})
    for key, row in {**objects, **data}.items():
        if not has_definition(row):
            row['definition'] = (str(row.get('label') or key) + '；定义域：' + ', '.join(row['domain']) +
                '；值域：' + ', '.join(row.get('range') or [row.get('datatype') or row.get('range_datatype') or str(row.get('datatypes'))]) + '。')
            row['definition_source'] = 'deterministic_contract_fallback'
            repairs.append({'code': 'DEFINITION_ENRICHED', 'id': key})
    result.update(classes=classes, object_properties=objects, data_properties=data)
    result.pop('datatype_properties', None)
    if not result.get('application_profile'):
        result['application_profile'] = {'profile_version': 'project_json_auto_publish_v1',
            'constraint_semantics': 'allowed_any', 'auto_review_blocked': False,
            'blocked_relation_ids': [], 'reasoner': 'not_run'}
    if not isinstance(result['application_profile'], dict):
        raise ValueError('illegal ontology application profile')
    validation = validate_ontology(result)
    report.update(validation=validation, passed=validation['valid'], repair_count=len(repairs))
    if not validation['valid']:
        raise OntologyLintError(report)
    report['ontology_version'] = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()
    return result, report
