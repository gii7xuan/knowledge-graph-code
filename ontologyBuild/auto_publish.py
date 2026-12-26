"""Deterministic schema export and contract enrichment; no model calls."""
from collections import Counter
from copy import deepcopy
import hashlib
import json
import math

from .ontology_adapter import iter_classes, normalize_name
from .ontology_normalizer import candidate_evidence_rows, evidence_chunk_ids, is_instance_like
from schema.candidate_metadata import class_name_index, unique_class_id
from review_agent.ontology_guard import validate_ontology

VERSION = 'ontology_auto_lint_v3'


class OntologyLintError(ValueError):
    def __init__(self, report, ontology=None):
        self.report = report
        self.ontology = ontology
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


def _support_order(row):
    return (-row.get('support_chunk_count', 0), -row.get('support_count', 0), row['id'])


def _prune_schema(schema, protected, base_endpoints, pruning, profile_semantics, repairs):
    classes = schema['classes']
    properties = ('object_properties', 'data_properties')
    class_names = class_name_index(classes)

    def resolve(ref):
        return unique_class_id(classes, ref, name_index=class_names)

    def endpoints(field):
        return ('domain', 'range') if field == 'object_properties' else ('domain',)

    class_limit = pruning['max_published_classes']
    qualified = sorted(
        (row for key, row in classes.items() if key not in protected['classes']
         and row.get('support_chunk_count', 0) >= pruning['min_class_support_chunks']),
        key=_support_order,
    )
    selected = qualified[:max(0, class_limit - len(protected['classes']))] if class_limit else qualified
    kept = protected['classes'] | {row['id'] for row in selected}
    kept.update(target for ref in base_endpoints if (target := resolve(ref)))

    # Keep ancestors, including hierarchies stored as inverse subclass edges.
    inverse_parents = {}
    for key, row in classes.items():
        for ref in values(row.get('subclasses')):
            if child := resolve(ref):
                inverse_parents.setdefault(child, []).append(key)
    pending = list(kept)
    while pending:
        key = pending.pop()
        row = classes[key]
        parents = values(row.get('parents')) or values(row.get('parent'))
        for ref in parents + inverse_parents.get(key, []):
            if (parent := resolve(ref)) and parent not in kept:
                kept.add(parent)
                pending.append(parent)

    reasons = {}
    vocabulary = deepcopy(schema.get('concept_vocabulary') or {})
    for key, row in classes.items():
        if key in kept:
            vocabulary.pop(key, None)
            continue
        reason = 'low_support' if row.get('support_chunk_count', 0) < pruning['min_class_support_chunks'] else 'cap'
        if pruning['keep_concept_vocabulary']:
            reason = 'demoted_to_vocabulary_' + reason
            vocabulary[key] = {**row, 'demotion_reason': reason}
        else:
            reason = 'pruned_class_' + reason
        reasons['classes', key] = reason
    if vocabulary or 'concept_vocabulary' in schema or pruning['keep_concept_vocabulary']:
        schema['concept_vocabulary'] = vocabulary

    retained_relations = []
    for field in properties:
        for key, row in schema[field].items():
            is_protected = key in protected[field]
            if not is_protected and row.get('support_chunk_count', 0) < pruning['min_relation_support_chunks']:
                reasons[field, key] = 'pruned_low_support_relation'
                continue
            removed_endpoint = False
            default_semantics = 'all' if profile_semantics == 'required_all' else 'any'
            for endpoint in endpoints(field):
                refs = values(row.get(endpoint))
                removed = [ref for ref in refs if (target := resolve(ref)) and target not in kept]
                if not removed:
                    continue
                remaining = [ref for ref in refs if resolve(ref) in kept]
                if not is_protected and (not remaining or row.get(endpoint + '_semantics', default_semantics) == 'all'):
                    removed_endpoint = True
                    break
                row[endpoint] = remaining
                repairs.append({'code': 'PRUNED_ENDPOINT_REFERENCES', 'id': key, 'field': endpoint,
                                'removed': removed})
            if removed_endpoint:
                reasons[field, key] = 'pruned_relation_endpoint'
                continue
            for observation in values(row.get('observed_endpoint_pairs')):
                for endpoint in endpoints(field):
                    if endpoint in observation:
                        observation[endpoint] = [ref for ref in observation[endpoint] if resolve(ref) in kept]
            if 'observed_endpoint_pairs' in row:
                row['observed_endpoint_pairs'] = [pair for pair in row['observed_endpoint_pairs']
                                                  if pair.get('domain') and pair.get('range')]
            if not is_protected:
                retained_relations.append((field, key, row))

    relation_limit = pruning['max_published_relations']
    if relation_limit:
        slots = max(0, relation_limit - sum(len(protected[field]) for field in properties))
        retained_relations.sort(key=lambda item: (*_support_order(item[2]), item[0]))
        for field, key, _ in retained_relations[slots:]:
            reasons[field, key] = 'pruned_relation_cap'
    for field, key in reasons:
        del schema[field][key]
    return reasons


def export_project_schema(base, candidates, *, source_chunks=(), allow_new_concepts=True, pruning_options=None):
    """Materialize structurally validated candidates instead of a preview-only copy."""
    from .config import OntologyPipelineConfig

    pruning = {**OntologyPipelineConfig().pruning_options(), **(pruning_options or {})}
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
    protected = {field: set(schema[field]) for field in ('classes', 'object_properties', 'data_properties')}
    base_endpoints = [
        ref for field, endpoints in (('object_properties', ('domain', 'range')), ('data_properties', ('domain',)))
        for row in schema[field].values() for endpoint in endpoints for ref in values(row.get(endpoint))
    ]
    exported, skipped = [], []
    source_texts = {chunk['chunk_id']: chunk.get('content', '') for chunk in source_chunks}
    profile_semantics = (base.get('application_profile') or {}).get('constraint_semantics', 'allowed_any')

    def eligibility(item, section):
        if pruning['exclude_instance_like'] and (item.get('status') == 'instance_like'
                or (section == 'candidate_classes' and is_instance_like(item.get('name') or item.get('normalized_name')))):
            return False, 'instance_like_excluded'
        # Dependency-pending references are resolved jointly in the final schema.
        if item.get('validation_status') == 'passed':
            for field in ('format_passed', 'evidence_passed', 'business_passed'):
                if item.get(field) is False:
                    return False, field + '_failed'
            return True, 'validated'
        if item.get('validation_status') == 'dependency_pending':
            evidence = item.get('evidence') or []
            if not evidence:
                return False, 'source_evidence_missing'
            whitespace_match = False
            for piece in evidence:
                if not isinstance(piece, dict) or not isinstance(piece.get('text'), str) or not piece['text'].strip():
                    return False, 'source_evidence_invalid'
                text = source_texts.get(piece.get('chunk_id'))
                if text is None:
                    return False, 'source_chunk_unavailable'
                if piece['text'] not in text:
                    if ' '.join(piece['text'].split()) not in ' '.join(text.split()):
                        return False, 'source_quote_mismatch'
                    whitespace_match = True
            return True, 'source_whitespace_normalized' if whitespace_match else 'source_exact_match'
        return False, 'validation_status_not_publishable'

    def identity(item, kind, collection):
        label = str(item.get('normalized_name') or item.get('name') or item.get('property_name') or '').strip()
        if not label:
            raise ValueError('cannot export an unnamed ontology candidate')
        explicit = item.get('matched_existing_class') or item.get('matched_existing_property') or item.get('matched_existing_constraint')
        if isinstance(explicit, dict):
            explicit = explicit.get('id') or explicit.get('property_id')
        if not isinstance(explicit, str):
            explicit = None
        matches = [key for key, row in collection.items() if normalize_name(label) in {normalize_name(n) for n in names(row)}]
        return (explicit if explicit in collection else matches[0] if len(matches) == 1 else
                str(item.get('id') or kind + '_' + hashlib.sha256(label.encode('utf-8')).hexdigest()[:20])), label

    for section, collection_field, kind in (
        ('candidate_classes', 'classes', 'class'),
        ('candidate_object_properties', 'object_properties', 'object_property'),
        ('candidate_datatype_properties', 'data_properties', 'data_property'),
        ('candidate_constraints', 'object_properties', 'object_property')):
        collection = schema[collection_field]
        if section == 'candidate_object_properties':
            class_names = class_name_index(schema['classes'])
        for item in candidates.get(section, []):
            eligible, reason = eligibility(item, section)
            if not eligible:
                skipped.append({'candidate_id': item.get('candidate_id'), 'validation_status': item.get('validation_status'),
                                'section': section, 'reason': reason, 'validation_issues': deepcopy(item.get('validation_issues') or [])})
                continue
            key, label = identity(item, kind, collection)
            if not allow_new_concepts and key not in collection:
                skipped.append({'candidate_id': item.get('candidate_id'), 'validation_status': item.get('validation_status'),
                                'section': section, 'reason': 'new_concepts_disabled'})
                continue
            row = collection.setdefault(key, {'id': key, 'label': label})
            row.setdefault('aliases', [])
            row['aliases'] = sorted(set(values(row['aliases']) + values(item.get('aliases'))))
            observations = list(candidate_evidence_rows(item))
            chunk_ids = {str(chunk) for chunk in values(row.get('support_chunk_ids')) if chunk}
            chunk_ids.update(evidence_chunk_ids(observations))
            row['support_chunk_ids'] = sorted(chunk_ids)
            row['support_chunk_count'] = len(chunk_ids)
            row['support_count'] = row.get('support_count', 0) + sum(len(obs.get('evidence') or []) for obs in observations)
            if item.get('definition_candidate') and not has_definition(row):
                row['definition'] = item['definition_candidate']
            if kind == 'class':
                if item.get('parent_candidate') and not row.get('parents') and not row.get('parent'):
                    row['parents'] = values(item['parent_candidate'])
            else:
                pair = {}
                for field in ('domain', 'range') if kind == 'object_property' else ('domain',):
                    incoming = values(item.get(field + '_candidate'))
                    if not incoming:
                        continue
                    resolved = [unique_class_id(schema['classes'], ref, name_index=class_names) for ref in incoming]
                    legal = sorted({ref for ref in resolved if ref})
                    if any(ref is None for ref in resolved):
                        export_repairs.append({'code': 'UNRESOLVED_ENDPOINT_OBSERVATION', 'id': key,
                            'field': field, 'candidate_id': item.get('candidate_id'), 'references': incoming})
                    previous = values(row.get(field))
                    canonical = [unique_class_id(schema['classes'], ref, name_index=class_names) or ref for ref in previous]
                    semantics = row.get(field + '_semantics', 'all' if profile_semantics == 'required_all' else 'any')
                    if semantics == 'all' and previous and set(legal) - set(canonical):
                        export_repairs.append({'code': 'INTERSECTION_CONSTRAINT_PRESERVED', 'id': key,
                            'field': field, 'candidate_id': item.get('candidate_id'), 'observed': legal,
                            'message': 'Existing all/intersection semantics require an explicit ontology change.'})
                        continue
                    if previous:
                        merged = sorted(set(canonical) | set(legal))
                        if merged != sorted(set(canonical)):
                            export_repairs.append({'code': 'ENDPOINT_CONSTRAINTS_EXPANDED', 'id': key,
                                'field': field, 'previous': canonical, 'updated': merged,
                                'candidate_id': item.get('candidate_id'), 'source_basis': reason})
                        row[field] = merged
                    else:
                        # Unresolved new signatures still use the separately
                        # reported lint fallback; never widen an existing one
                        # to Thing merely because a reference failed lookup.
                        row[field] = legal or incoming
                    if semantics != 'all':
                        row[field + '_semantics'] = 'any'
                    if legal:
                        pair[field] = legal
                if kind == 'object_property' and set(pair) == {'domain', 'range'}:
                    observation = {**pair, 'candidate_id': item.get('candidate_id'),
                                   'evidence': deepcopy(item.get('evidence') or [])}
                    row.setdefault('observed_endpoint_pairs', []).append(observation)
                if kind == 'data_property' and item.get('range_datatype') and not row.get('datatype'):
                    row['datatype'] = item['range_datatype']
            exported.append((collection_field, section, {'candidate_id': item.get('candidate_id'), 'schema_id': key,
                                                         'eligibility_basis': reason}))
    for section in ('ontology_mapping', 'uncertain_candidates'):
        for item in candidates.get(section, []):
            skipped.append({'candidate_id': item.get('candidate_id'), 'validation_status': item.get('validation_status'),
                            'section': section, 'reason': 'not_a_formal_schema_element'})
    raw_class_count = len(schema['classes'])
    raw_relation_count = len(schema['object_properties']) + len(schema['data_properties'])
    reasons = _prune_schema(schema, protected, base_endpoints, pruning, profile_semantics, export_repairs)
    if raw_class_count and not schema['classes']:
        root = 'Thing'
        while root in (schema.get('concept_vocabulary') or {}):
            root += '_root'
        schema['classes'][root] = {'id': root, 'label': 'Thing', 'parents': [], 'definition': '通用对象根类。',
                                   'definition_source': 'deterministic_contract_fallback'}
        export_repairs.append({'code': 'ROOT_CLASS_ADDED', 'id': root})
    published = []
    for field, section, item in exported:
        if reason := reasons.get((field, item['schema_id'])):
            skipped.append({**item, 'section': section, 'reason': reason})
        else:
            published.append(item)
    schema.setdefault('normalization', {}).update(candidate_policy='deterministic_auto_publish', exported_candidates=published,
                                                 excluded_candidates=skipped, export_repairs=export_repairs)
    schema['normalization']['export_stats'] = {
        'exported_count': len(published), 'excluded_count': len(skipped),
        'excluded_by_reason': dict(Counter(item['reason'] for item in skipped)), 'allow_new_concepts': allow_new_concepts,
        'raw_class_count': raw_class_count, 'published_class_count': len(schema['classes']),
        'protected_class_count': len(protected['classes']),
        'vocabulary_concept_count': len(schema.get('concept_vocabulary') or {}),
        'raw_relation_count': raw_relation_count,
        'published_relation_count': len(schema['object_properties']) + len(schema['data_properties']),
        'protected_relation_count': len(protected['object_properties']) + len(protected['data_properties']),
        'pruning_config': pruning,
    }
    return schema


def auto_lint_and_enrich_ontology(ontology, *, root_fallback_warning_ratio=0.5):
    """Return a new schema and a full repair report, or fail before publication."""
    if not isinstance(ontology, dict) or not ontology.get('classes'):
        raise ValueError('empty ontology or illegal ontology structure')
    if type(root_fallback_warning_ratio) not in (int, float) or not math.isfinite(root_fallback_warning_ratio) or not 0 <= root_fallback_warning_ratio <= 1:
        raise ValueError('root fallback warning ratio must be between zero and one')
    result = deepcopy(ontology)
    report = {'version': VERSION, 'repairs': deepcopy((result.get('normalization') or {}).get('export_repairs', [])),
              'warnings': [], 'llm_calls': 0}
    repairs = report['repairs']
    redirects = {}

    def collect(rows, kind):
        merged = {}
        normalized_ids = {}
        for item in sorted(rows, key=lambda item: str(item.get('id') or '')):
            original_key = str(item.get('id') or '')
            key = original_key.strip()
            if not key:
                raise ValueError('ontology element is missing an ID')
            if kind in {'object', 'data'}:
                key = normalized_ids.setdefault(normalize_name(key), key)
                if key != original_key:
                    redirects[original_key] = key
                    item = deepcopy(item)
                    item['id'] = key
                    item['aliases'] = sorted(set(values(item.get('aliases')) + [original_key]))
                    repairs.append({'code': 'NORMALIZED_RELATION_ID_MERGED', 'id': key,
                                    'original_id': original_key, 'kind': kind})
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
    if not classes:
        report.update(passed=False, repair_count=len(repairs), validation={'valid': False,
            'errors': [{'code': 'EMPTY_ONTOLOGY'}]})
        raise OntologyLintError(report)
    objects = collect(property_rows(result, 'object'), 'object')
    data = collect(property_rows(result, 'data'), 'data')
    kind_conflicts = sorted({normalize_name(key) for key in objects} & {normalize_name(key) for key in data})
    if kind_conflicts:
        report.update(passed=False, repair_count=len(repairs), validation={'valid': False,
            'errors': [{'code': 'PROPERTY_KIND_CONFLICT', 'normalized_ids': kind_conflicts}]})
        raise OntologyLintError(report)
    for row in {**objects, **data}.values():
        for field in ('inverse_of', 'equivalent_to', 'subproperty_of'):
            value = row.get(field)
            if isinstance(value, str):
                row[field] = redirects.get(value, value)
            elif isinstance(value, list):
                row[field] = sorted(set(redirects.get(ref, ref) for ref in value))
    if redirects:
        retired = result.setdefault('retired_schema_ids', {})
        retired.update(redirects)
        for key, value in list(retired.items()):
            retired[key] = redirects.get(value, value)
        for item in (result.get('normalization') or {}).get('exported_candidates', []):
            item['schema_id'] = redirects.get(item['schema_id'], item['schema_id'])
        profile = result.get('application_profile') or {}
        if 'blocked_relation_ids' in profile:
            profile['blocked_relation_ids'] = sorted(set(redirects.get(ref, ref) for ref in profile['blocked_relation_ids']))
    report['relation_id_redirects'] = redirects
    root = next((key for key in sorted(classes) if any(normalize_name(name) in {'entity', 'thing'} for name in names(classes[key]))), None)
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
            if key == target:
                repairs.append({'code': 'SELF_PARENT_REMOVED', 'id': key,
                                'reference': parent, 'target': target,
                                'reason': 'A class cannot be its own strict superclass, including through an alias.'})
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
                                    'original': refs, 'fallback': fallback,
                                    'fallback_kind': 'root' if fallback == root else 'cluster_parent'})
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
    relations = {**objects, **data}
    fallbacks = [repair for repair in repairs if repair.get('code') == 'ENDPOINT_CONSTRAINT_FALLBACK']
    root_fallbacks = [repair for repair in fallbacks if repair.get('fallback_kind') == 'root']
    root_relation_ids = sorted({repair['id'] for repair in root_fallbacks})
    relation_count = len(relations)
    constraint_count = len(objects) * 2 + len(data)
    root_ratio = len(root_relation_ids) / relation_count if relation_count else 0.0
    template_count = sum(row.get('definition_source') == 'deterministic_contract_fallback'
                         for row in [*classes.values(), *relations.values()])
    counts = {'published_class_count': len(classes), 'published_relation_count': relation_count,
              'vocabulary_concept_count': len(result.get('concept_vocabulary') or {})}
    export_stats = (result.get('normalization') or {}).get('export_stats') or {}
    if export_stats:
        export_stats.update(counts)
    report.update(repair_counts_by_code=dict(Counter(repair['code'] for repair in repairs)), candidate_export_stats=export_stats,
        quality_metrics={**counts, 'relation_count': relation_count, 'endpoint_constraint_count': constraint_count,
            'endpoint_fallback_count': len(fallbacks), 'root_fallback_count': len(root_fallbacks),
            'root_fallback_relation_count': len(root_relation_ids), 'root_fallback_relation_ids': root_relation_ids,
            'root_fallback_relation_ratio': root_ratio,
            'root_fallback_endpoint_ratio': len(root_fallbacks) / constraint_count if constraint_count else 0.0,
            'template_definition_count': template_count,
            'template_definition_ratio': template_count / (len(classes) + relation_count),
            'root_fallback_warning_threshold': root_fallback_warning_ratio})
    if root_ratio > root_fallback_warning_ratio:
        report['warnings'].append({'code': 'HIGH_ROOT_FALLBACK_RATIO', 'ratio': root_ratio,
            'threshold': root_fallback_warning_ratio, 'relation_ids': root_relation_ids,
            'message': '根类回退关系比例偏高，请检查抽取的端点类型与约束材料。'})
    report.update(validation=validation, passed=validation['valid'], repair_count=len(repairs))
    if not validation['valid']:
        raise OntologyLintError(report, ontology=result)
    report['ontology_version'] = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()
    return result, report
