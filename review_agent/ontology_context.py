"""Deterministic, bounded ontology retrieval for a frozen review round."""
from copy import deepcopy
import json
import re

from ontologyBuild.ontology_adapter import normalize_name
from schema.relation_registry import RelationRegistry
from .contracts import sha256_json

VERSION = 'review_ontology_context_v1'
COMPACT_VERSION = 'review_ontology_context_v2'
LEAN_VERSION = 'review_ontology_context_v3'
DEFAULT_LIMITS = {'top_k_properties': 8, 'max_properties': 24, 'max_classes': 64, 'max_chars': 32000}
LEAN_LIMITS = {'top_k_properties': 2, 'max_properties': 6, 'max_classes': 16, 'max_chars': 8000}


class ContextBudgetError(ValueError):
    """A complete packet cannot fit; expose counts without exposing source text."""
    def __init__(self,message,details):
        super().__init__(message)
        self.budget_details=details


def policy_for(config):
    version=config.get('ontology_context_version',VERSION)
    if version not in {VERSION,COMPACT_VERSION,LEAN_VERSION}:
        raise ValueError('unsupported ontology context policy')
    limits = dict(LEAN_LIMITS if version==LEAN_VERSION else DEFAULT_LIMITS)
    incoming = config.get('ontology_context') or {}
    if set(incoming) - set(limits):
        raise ValueError('unknown ontology context setting')
    for key, value in incoming.items():
        if type(value) is not int or not 1 <= value <= DEFAULT_LIMITS[key]:
            raise ValueError('ontology context limits may only tighten defaults: ' + key)
        limits[key] = value
    policy={'version': version, 'limits': limits, 'selection': 'exact_alias_then_lexical_and_types',
            'required_matches': 'complete_or_stop', 'absence_from_subset': 'not_proof_of_gap'}
    if version in {COMPACT_VERSION,LEAN_VERSION}:
        policy.update(record_projection='review_ontology_records_v1',optional_context_fraction=0.55,
                      top_k_semantics='additional_optional_properties',
                      preflight_budget='measure_combined_packet_and_reduce_optional_recall')
    if version==LEAN_VERSION:
        policy.update(record_projection='review_ontology_records_v2',
            required_matches='complete_assigned_types_constraint_witnesses_and_exact_properties',
            hierarchy='server_checked_selected_endpoint_constraints_v1',
            union_class_recall='one_verified_witness_or_two_unconfirmed_alternatives',
            preflight_budget='measure_projected_combined_packet_v2',
            standalone_class_limit='zero_with_exact_property_else_two')
    return policy


def review_record(item, *, parents=None, lean=False):
    """Remove known construction metadata, retaining all semantic/unknown fields.

    A short whitelist would also drop domain/range expressions, multilingual
    definitions, datatype lists and future constraints. Keep those in full.
    """
    dropped={'support_count','definition_source'}
    if lean:dropped.update({'source_chunks','provenance','statistics','created_at','updated_at'})
    result={key:deepcopy(value) for key,value in item.items() if key not in dropped}
    if parents is not None:
        result['parents']=sorted(parents)
        if (not item.get('parents') or item.get('parent') in item['parents']
                or item.get('parent') in result['parents']):
            result.pop('parent',None)  # Only a redundant scalar edge is removed.
    if result.get('description')==result.get('definition'):
        result.pop('description',None)
    for key in ('name','field'):
        if key in result and result[key] in (result.get('id'),result.get('label')):
            result.pop(key)
    return result


def _tokens(value):
    text = normalize_name(str(value or ''))
    words = set(re.findall(r'[a-z0-9_]+', text))
    for run in re.findall(r'[\u3400-\u9fff]+', text):
        words.update(run[i:i+2] for i in range(len(run)-1))
        if len(run) == 1:
            words.add(run)
    return words


def _names(item):
    return [item.get('label'), item.get('name'), *(item.get('aliases') or []),
            *[x.get('value') for x in item.get('labels', []) if isinstance(x, dict)]]


def _similarity(query, item):
    names = ' '.join(str(x) for x in _names(item) if x)
    a, b = _tokens(query), _tokens(names)
    label = len(a & b) / max(1, len(a))
    definitions = ' '.join(str(item.get(k) or '') for k in ('definition', 'description', 'definitions'))
    return 4 * label + len(a & _tokens(definitions)) / max(1, len(a))


def select_context(guard, candidate, bundle, policy, lookup=None, *, optional_char_budget=None):
    """Search the full server-owned schema, return only complete selected records.

    Exact IDs and declared aliases (including competing aliases), endpoint types,
    domain/range classes and all their ancestors are mandatory. Optional recall is
    packed under one shared budget. No definition/constraint is text-truncated.
    """
    if policy.get('version') not in {VERSION,COMPACT_VERSION,LEAN_VERSION}:
        raise ValueError('unsupported ontology context policy')
    if policy != policy_for({'ontology_context':policy.get('limits'),'ontology_context_version':policy['version']}):
        raise ValueError('ontology context policy differs from implemented selector')
    lean=policy['version']==LEAN_VERSION
    compact=policy['version'] in {COMPACT_VERSION,LEAN_VERSION}
    if lean and candidate.get('ontology_version')!=guard.snapshot.ontology_version:
        raise ValueError('hierarchy proofs require the exact candidate-bound ontology snapshot')
    if not compact and optional_char_budget is not None:
        raise ValueError('optional budget requires ontology context v2')
    registry = RelationRegistry(guard.ontology)
    properties, classes = registry.properties, guard.classes
    triple = candidate.get('triple') or candidate
    hints = candidate.get('extraction_hints') or {}
    lookup = lookup or {}
    queries = [triple.get('relation_id'), triple.get('surface_relation'), triple.get('relation_label'),
               *lookup.get('retrieval_queries', [])]
    queries = sorted({str(x) for x in queries if x})
    required = set()
    exact_searches = []
    for query in queries:
        result = registry.resolve(query)
        ids = {result['relation_id']} if result.get('relation_id') else set(result.get('matched_ids', []))
        required.update(ids)
        exact_searches.append({'query': query, 'status': result['status'], 'matched_ids': sorted(ids)})
    required.update(x for x in lookup.get('retrieval_property_ids', []) if x in properties)
    endpoints = set()
    endpoints.update(x for x in lookup.get('retrieval_class_ids', []) if x in classes)
    endpoint_queries = {}
    exact_classes={}
    if compact:
        for identity,item in classes.items():
            for name in (identity,*_names(item)):
                if name:exact_classes.setdefault(normalize_name(name),set()).add(identity)
    for side in ('head', 'tail'):
        actual = triple.get(side + '_type')
        actual_id = guard.class_index.get(normalize_name(actual)) if actual else None
        value = actual if actual_id else hints.get(side + '_type_candidate') or actual
        if value:
            endpoint_queries[side] = {'query': value, 'class_id': guard.class_index.get(normalize_name(value)),
                                     'confirmed_candidate_type': actual_id is not None}
            if endpoint_queries[side]['class_id']:
                endpoints.add(endpoint_queries[side]['class_id'])
        if compact and (side=='head' or triple.get('tail_kind','entity')=='entity'):
            # Same-name endpoint competitors are obligations, not lexical extras.
            for name in (actual,value,triple.get(side)):
                if name:endpoints.update(exact_classes.get(normalize_name(name),()))

    def closure(ids, extra=()):
        wanted = set(endpoints) | set(extra)
        for identity in ids:
            for key in ('domain', 'range'):
                refs = properties[identity].get(key) or []
                resolved=[]
                for ref in ([refs] if isinstance(refs, str) else refs):
                    found = guard.class_index.get(normalize_name(ref))
                    if found:resolved.append(found)
                if lean:
                    side='head' if key=='domain' else 'tail'
                    actual=triple.get(side+'_type')
                    semantics=properties[identity].get(key+'_semantics',
                        'all' if guard.snapshot.constraint_semantics=='required_all' else 'any')
                    if semantics=='all':wanted.update(resolved)
                    else:
                        positive=[x for x in resolved if guard.is_subclass_or_same(actual,x) is True]
                        if positive:
                            wanted.add(min(positive,key=lambda x:(len(guard.hierarchy_path(actual,x)),x)))
                        else:
                            query=str(triple.get(side) or '')+' '+str(actual or '')
                            wanted.update(sorted(resolved,key=lambda x:(-_similarity(query,classes[x]),x))[:2])
                else:wanted.update(resolved)
        stack = list(wanted)
        if lean:return wanted
        while stack:
            for parent in sorted(guard.parents.get(stack.pop(), ())):
                if parent in classes and parent not in wanted:
                    wanted.add(parent)
                    stack.append(parent)
        return wanted

    full_catalog = {**registry.reference_catalog(), 'classes': list(classes.values())}
    source_hash = sha256_json(full_catalog)
    limits = policy['limits']
    if compact:
        optional_char_budget=(int(limits['max_chars']*policy['optional_context_fraction'])
                              if optional_char_budget is None else int(optional_char_budget))
        if not 0<=optional_char_budget<=limits['max_chars']:
            raise ValueError('optional context budget outside frozen limit')
    # Evidence affects recall, never the truth of a relation or an endpoint type.
    source_text = ' '.join(str(e.get('quote') or '') for e in bundle.get('items', []))[:2000]
    relation_query = ' '.join(queries)[:2000]
    text_query = ' '.join(str(triple.get(k) or '') for k in ('head', 'tail')) + ' ' + source_text
    ranked = []
    for identity, item in properties.items():
        score = 10 * _similarity(relation_query, item) + _similarity(text_query, item)
        # A weak fallback also recalls alternative predicates with compatible types.
        if endpoints:
            refs = set()
            for field in ('domain', 'range'):
                values = item.get(field) or []
                refs.update(guard.class_index.get(normalize_name(x)) for x in ([values] if isinstance(values, str) else values))
            if refs & endpoints:
                score += .05
        if score > 0 and identity not in required:
            ranked.append((-score, identity))
    ranked.sort()
    if compact:
        preferred=[identity for identity in lookup.get('optional_property_ids',[])
                   if identity in properties and identity not in required]
        seen=set(preferred)
        ranked=[(0,identity) for identity in dict.fromkeys(preferred)]+[(score,identity) for score,identity in ranked if identity not in seen]
    selected = set(required)
    selected_classes = closure(selected)
    hierarchy_hash=sha256_json({k:sorted(v) for k,v in guard.parents.items()}) if lean else None
    proof_cache={}

    def hierarchy_proofs(ids):
        key=tuple(sorted(ids))
        if key not in proof_cache:
            proofs=[]
            for identity in key:
                prop=properties[identity]
                for side,field in (('head','domain'),('tail','range')):
                    if side=='tail' and prop.get('property_kind')=='data':continue
                    actual=triple.get(side+'_type')
                    refs=prop.get(field) or []
                    refs=[refs] if isinstance(refs,str) else refs
                    semantics=prop.get(field+'_semantics','all' if guard.snapshot.constraint_semantics=='required_all' else 'any')
                    positive=[r for r in refs if guard.is_subclass_or_same(actual,r) is True]
                    chosen=refs
                    if semantics!='all':
                        chosen=[min(positive,key=lambda r:(len(guard.hierarchy_path(actual,r)),str(r)))] if positive else []
                        if not chosen:
                            checks=[guard.is_subclass_or_same(actual,r) for r in refs]
                            proofs.append({'property_id':identity,'endpoint':side,'actual_type':actual,
                                'allowed_type':None,'checked_allowed_count':len(refs),
                                'status':'not_subclass' if checks and all(s is False for s in checks) else 'unknown','path':[]})
                    for allowed in chosen:
                        status=guard.is_subclass_or_same(actual,allowed)
                        path=guard.hierarchy_path(actual,allowed) if status is True else []
                        proofs.append({'property_id':identity,'endpoint':side,'actual_type':actual,
                            'allowed_type':allowed,'constraint_semantics':semantics,'checked_allowed_count':len(refs),
                            'status':'subclass' if status is True else
                                'not_subclass' if status is False else 'unknown','path':path})
            proof_cache[key]=proofs
        return proof_cache[key]

    def materialize(ids, class_ids):
        return {'version': policy['version'], 'scope': 'retrieved_subset', 'policy_hash': sha256_json(policy),
                'source_catalog_hash': source_hash,
                'ontology_version': candidate.get('ontology_version'),
                'ontology_release_id': candidate.get('ontology_release_id'), 'profile_hash': candidate.get('profile_hash'),
                'source_counts': {'properties': len(properties), 'classes': len(classes)},
                'properties': [review_record(properties[x],lean=lean) if compact else deepcopy(properties[x]) for x in sorted(ids)],
                'classes': [(review_record(classes[x],parents=guard.parents.get(x,()),lean=lean) if compact
                             else {**deepcopy(classes[x]), 'parents': sorted(guard.parents.get(x, ())) })
                            for x in sorted(class_ids)],
                'retrieval': {'queries': queries, 'exact_searches': exact_searches,
                              'endpoint_queries': endpoint_queries, 'required_property_ids': sorted(required),
                              'searched_full_frozen_schema': True, 'recall_is_mapping_confirmation': False,
                              **({'optional_char_budget':optional_char_budget,'record_projection':policy['record_projection']} if compact else {})},
                **({'hierarchy_checks':hierarchy_proofs(ids),'hierarchy_source_hash':hierarchy_hash,
                    'hierarchy_rule':'Checks use the complete frozen class graph. Paths prove structural inheritance only; they do not confirm entity typing or relation meaning. Intermediate ancestor definitions are not included.'} if lean else {}),
                'full_catalog_included': ids == set(properties) and class_ids == set(classes),
                'absence_confirmed': False,
                'coverage_rule': 'A missing subset item is not an ontology gap; request further lookup or keep mapping unresolved.'}

    def fits(ids, class_ids, char_limit=None):
        return (len(ids) <= limits['max_properties'] and len(class_ids) <= limits['max_classes']
                and len(json.dumps(materialize(ids, class_ids), ensure_ascii=False)) <= (limits['max_chars'] if char_limit is None else char_limit))

    if not fits(selected, selected_classes):
        raise ContextBudgetError('required ontology definitions and ancestor closure exceed context budget; manual review required',
            {'stage':'required_context','properties':len(selected),'classes':len(selected_classes),
             'context_chars':len(json.dumps(materialize(selected,selected_classes),ensure_ascii=False)),
             'limits':dict(limits)})
    optional_limit=(max(optional_char_budget,len(json.dumps(materialize(selected,selected_classes),ensure_ascii=False)))
                    if compact else limits['max_chars'])
    property_target=(len(required)+limits['top_k_properties'] if compact else max(len(required),limits['top_k_properties']))
    for _, identity in ranked:
        if len(selected) >= property_target:
            break
        wanted = selected | {identity}
        needed = closure(wanted, selected_classes)
        if fits(wanted, needed,optional_limit):
            selected, selected_classes = wanted, needed
    # Relevant standalone classes can matter even when no relation was recalled.
    class_ranking = sorted((-_similarity(text_query + ' ' + relation_query, item), identity)
                           for identity, item in classes.items() if identity not in selected_classes)
    if compact:
        preferred=[identity for identity in lookup.get('optional_class_ids',[]) if identity in classes and identity not in selected_classes]
        seen=set(preferred)
        class_ranking=[(-1,identity) for identity in dict.fromkeys(preferred)]+[(score,identity) for score,identity in class_ranking if identity not in seen]
    added = 0
    standalone_limit=(0 if required else 2) if lean else 4
    for score, identity in class_ranking:
        if score >= 0 or added >= standalone_limit:
            break
        needed = closure(selected, selected_classes | {identity})
        if fits(selected, needed,optional_limit):
            selected_classes = needed
            added += 1
    return materialize(selected, selected_classes)


def frozen_context(proposal):
    """Validate the stored subset, never recompute it during recovery."""
    context = proposal.get('ontology_context')
    policy = proposal.get('ontology_context_policy')
    if not isinstance(context, dict) or not isinstance(policy, dict):
        raise ValueError('frozen ontology context or policy missing')
    from .contracts import proposal_digest
    if proposal_digest(proposal) != proposal.get('proposal_digest'):
        raise ValueError('frozen ontology proposal digest mismatch')
    if (policy.get('version') not in {VERSION,COMPACT_VERSION,LEAN_VERSION} or sha256_json(policy) != proposal.get('ontology_context_policy_hash')
            or context.get('policy_hash') != sha256_json(policy)
            or sha256_json(context) != proposal.get('ontology_context_hash')
            or context.get('source_catalog_hash') != proposal.get('ontology_catalog_hash')):
        raise ValueError('frozen ontology context hash/policy mismatch')
    if policy['version'] in {COMPACT_VERSION,LEAN_VERSION} and (context.get('version')!=policy['version'] or
            policy!=policy_for({'ontology_context_version':policy['version'],'ontology_context':policy.get('limits')})):
        raise ValueError('frozen compact ontology policy mismatch')
    for key in ('ontology_version', 'ontology_release_id', 'profile_hash'):
        if context.get(key) != proposal.get('candidate', {}).get(key):
            raise ValueError('frozen ontology context release mismatch')
    return context


def selectable_properties(proposal):
    if proposal.get('response_contract_version') in {'validator_response_v6_3','validator_response_v7','validator_response_v8'}:
        return frozen_context(proposal)['properties']
    return (proposal.get('ontology_catalog') or {}).get('properties', [])
