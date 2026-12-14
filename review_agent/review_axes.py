"""Four independent review axes; no inference from free-form model prose."""
from copy import deepcopy

VERSION = 'review_axes_v1'
EXPRESSION_CHECKS = ('entity_reference', 'relation_semantics', 'relation_direction', 'qualifiers')
QUALIFIER_FIELDS = ('polarity', 'condition', 'time_scope', 'applicability', 'modality', 'quantifier')


def normalization_errors(raw, proposal):
    """Only bounded, non-destructive representation operations are recognized."""
    triple = proposal['candidate']['triple']
    evidence = {e['evidence_id']: e for e in proposal['evidence_bundle']['items']}
    errors = []
    for finding in raw.get('expression_findings', []):
        if set(finding['evidence_ids']) - evidence.keys():
            errors.append('expression findings reference evidence outside the frozen bundle')
        plan = finding.get('normalization')
        if finding['kind'] not in {'field_placement', 'duplicate_qualifier'}:
            continue
        field, value = plan['field'], plan['value']
        if field in {'polarity', 'modality'}:
            errors.append('normalization cannot reclassify polarity or modality')
        if triple.get('qualifiers', {}).get(field) != value or not value.strip():
            errors.append('normalization must preserve the exact existing qualifier value')
        if triple.get('qualifier_status', {}).get(field) != 'extracted':
            errors.append('normalization requires an explicitly extracted qualifier')
        cited = [evidence.get(eid, {}) for eid in finding['evidence_ids']]
        if not cited or any(not e.get('anchor_valid') for e in cited) or not any(value in e.get('quote', '') for e in cited):
            errors.append('normalization requires anchored source evidence retaining the qualifier')
        if finding['kind'] == 'field_placement':
            if plan['operation'] != 'retain_qualifier' or finding['check'] != 'qualifiers':
                errors.append('field placement can only retain the qualifier in its current field')
        else:
            relation = triple.get('surface_relation') or ''
            remainder = relation[len(value):] if relation.startswith(value) else relation[:-len(value)]
            if (plan['operation'] != 'remove_duplicate_qualifier' or
                    finding['check'] not in {'qualifiers', 'relation_semantics'} or
                    not (relation.startswith(value) or relation.endswith(value)) or not remainder.strip()):
                errors.append('duplicate removal requires an exact boundary qualifier also preserved in qualifiers')
    return errors


def representation_checks(raw):
    return {f['check'] for f in raw.get('expression_findings', [])
            if f['kind'] in {'field_placement', 'duplicate_qualifier'}}


def expression_and_source(raw, *, expression_only=False):
    dims = raw['dimensions']
    findings = raw['expression_findings']
    normalized = representation_checks(raw)
    compound = {f['check'] for f in findings if f['kind'] == 'compound_entity'}
    semantic = dims['triple_support']['status'] == 'contradicted' or any(f['kind'] in {'semantic_error', 'compound_entity'} for f in findings)
    semantic = semantic or any(dims[n]['status'] == 'fail' and n not in normalized for n in EXPRESSION_CHECKS)
    pending = any(f['kind'] == 'unresolved' for f in findings) or any(
        dims[n]['status'] == 'unknown' and n not in normalized for n in EXPRESSION_CHECKS)
    expression = ('semantic_revision' if semantic else 'unresolved' if pending else
                  'lossless_normalization' if normalized else 'standard')
    if expression_only:
        return {'expression': {'status': expression, 'findings': deepcopy(findings)}}
    source = dims['triple_support']['status']
    if source == 'supported':
        # Representation quality and ontology mapping never decide source truth.
        source_failure = any(f['kind'] == 'semantic_error' for f in findings) or any(
            dims[n]['status'] == 'fail' and n not in normalized | compound for n in EXPRESSION_CHECKS)
        source = ('contradicted' if source_failure else 'insufficient' if pending or
                  dims['evidence_sufficiency']['status'] not in {'pass', 'not_applicable'} else 'supported')
        if dims['counterevidence']['status'] not in {'pass', 'not_applicable'}:
            source = 'unresolved'
    return {'source': {'status': source}, 'expression': {'status': expression, 'findings': deepcopy(findings)}}


def axis_opinion(raw, axis):
    """Read only real dependencies of this axis; never invent missing dimensions."""
    if axis in {'source','expression'}:return expression_and_source(raw,expression_only=axis=='expression')[axis]
    if axis=='scope':return {'status':'unclear','knowledge_scope':raw['dimensions']['knowledge_scope']['status']}
    mapping = raw['dimensions']['mapping']['status']
    mapping = 'valid' if mapping == 'matched' else 'conflict' if mapping in {
        'constraint_conflict', 'candidate_mapping_error'} else 'unassigned'
    return {'status':mapping}


def vote_axes(raw):
    return {axis:axis_opinion(raw,axis) for axis in ('source','expression','mapping','scope')}


def aggregate_axes(votes, proposal, consensus):
    if (proposal.get('admission_policy') or {}).get('tiered_routing'):
        return aggregate_tiered_axes(votes, proposal, consensus)
    from .scope_policy import DEFAULT_POLICY, classification_decision, SCOPES
    all_seats = len(votes) == len(proposal['committee_members']) and consensus.get('diversity_ready', False)
    sources = {v['review_axes']['source']['status'] for v in votes}
    conflicts = bool(consensus.get('unresolved_counterevidence') or consensus.get('unresolved_support_conflict') or
                     (consensus.get('counter_evidence_ids') and sources != {'contradicted'}))
    source = next(iter(sources)) if all_seats and len(sources) == 1 and not conflicts else 'unresolved'
    if source == 'supported' and not consensus.get('expression_complete', True):
        source = 'insufficient'
    expressions = {v['review_axes']['expression']['status'] for v in votes}
    expression = ('semantic_revision' if 'semantic_revision' in expressions else
                  'unresolved' if not all_seats or 'unresolved' in expressions or not consensus.get('expression_complete', True) else
                  'lossless_normalization' if 'lossless_normalization' in expressions else 'standard')
    guard = proposal.get('ontology_check', {})
    effective = consensus.get('effective_mapping_status')
    mapping = ('conflict' if effective == 'constraint_conflict' else
               'valid' if all_seats and effective == 'matched' else
               'context_incomplete' if guard.get('status') == 'unknown' or
               any(v.get('schema_issue') == 'suspected_schema_error' for v in votes) else 'unassigned')
    preparation = None
    if 'mapping_preflight_policy' in proposal:
        from .mapping_preflight import frozen
        preparation = frozen(proposal)
        if mapping != 'conflict' and not preparation['judgment_ready']:
            mapping = 'context_incomplete'
    if guard.get('mode') == 'disabled':
        mapping = 'not_applicable'
    policy = proposal.get('review_scope_policy') or DEFAULT_POLICY
    scope = consensus.get('knowledge_scope', 'unresolved')
    scope_decision = classification_decision(scope,all_seats and consensus.get('scope_confirmed'),policy)
    return {'version': VERSION, 'source': {'status': source, 'core_relation_status': consensus.get('core_source_support_result'),
                'evidence_ids': sorted({eid for v in votes for key in ('supporting_evidence_ids','counter_evidence_ids')
                                        for eid in v.get(key, [])})},
            'expression': {'status': expression, 'findings': [dict(f, voter_id=v['voter_id'])
                for v in votes for f in v.get('expression_findings', [])]},
            'mapping': {'status': mapping, 'effective_mapping_status': effective,
                **({'preflight': preparation} if preparation is not None else {}),
                'reason_codes': guard.get('reason_codes', [])},
            'scope': scope_decision}


def route_axes(axes, *, complete=True, tiered=False, guard=None):
    if tiered:
        from .tiered_routing import classify_axes
        signals = classify_axes(axes, complete=complete, guard=guard)
        return {**signals, 'workflow_state': signals['pending_actions'][0] if signals['pending_actions'] else 'review_completed'}
    """Retain every outstanding action even when one queue has priority."""
    source, expression, mapping, scope = (axes[n]['status'] for n in ('source', 'expression', 'mapping', 'scope'))
    actions = []
    if not complete: actions.append('review_incomplete')
    if scope == 'exclude' and complete and source=='supported' and expression=='standard': actions.append('excluded_by_scope')
    if expression == 'semantic_revision' or source == 'contradicted': actions.append('semantic_revision_required')
    if complete and source == 'insufficient': actions.append('evidence_insufficient')
    if complete and source == 'unresolved': actions.append('source_review')
    if complete and expression == 'unresolved': actions.append('expression_review')
    if expression == 'lossless_normalization': actions.append('normalization_required')
    if mapping not in {'valid', 'not_applicable'} and scope!='exclude': actions.append('mapping_review')
    if scope == 'unclear': actions.append('scope_review')
    return {'workflow_state': actions[0] if actions else 'review_completed', 'pending_actions': actions,
            'ready_for_admission': not actions, 'review_axes': axes}


def display_axes(decision):
    """Historical projections expose their limits without reclassifying old votes."""
    if not decision:
        return {}
    if decision.get('review_axes'):
        return deepcopy(decision['review_axes'])
    c = decision.get('consensus') or {}
    expression = c.get('expression_status')
    mapping = c.get('effective_mapping_status')
    return {'version': 'legacy_projection', 'legacy': True,
            'source': {'status': decision.get('source_support_result', 'unresolved')},
            'expression': {'status': 'legacy_faithful' if expression == 'faithful' else 'legacy_revision' if expression == 'needs_revision' else 'unresolved'},
            'mapping': {'status': 'valid' if mapping == 'matched' else 'conflict' if mapping == 'constraint_conflict' else 'unassigned' if mapping == 'unassigned' else 'context_incomplete'},
            'scope': {'status': 'exclude' if decision.get('workflow_state') == 'excluded_by_scope' else 'unclear', 'knowledge_scope': c.get('knowledge_scope')}}


def aggregate_tiered_axes(votes, proposal, consensus):
    """Aggregate each axis using its action quorum, preserving every opposing vote."""
    from .scope_policy import DEFAULT_POLICY, classification_decision, SCOPES
    committee = proposal.get('committee_policy') or {}
    required = int(committee.get('required_votes', consensus.get('required_votes', 3)))
    families = int(committee.get('minimum_distinct_families', consensus.get('minimum_distinct_families', 3)))
    votes = list(votes)

    def opinion(vote, axis):
        return (vote.get('review_axes') or {}).get(axis, {})

    def agreeing(axis, status):
        return [v for v in votes if opinion(v, axis).get('status') == status]

    def quorum(items, n=required, f=families):
        return len(items) >= n and len({v.get('model_family') for v in items} - {None, ''}) >= f

    supported, contradicted = agreeing('source', 'supported'), agreeing('source', 'contradicted')
    hard = consensus.get('conflict_level') == 'hard'
    source = ('supported' if not hard and not contradicted and quorum(supported) else
              'contradicted' if not hard and not supported and quorum(contradicted, min(2, required), min(2, families)) else 'unresolved')
    findings = [dict(f, voter_id=v['voter_id']) for v in votes for f in v.get('expression_findings', [])]
    responded = len(votes) >= min(2, required)
    standard_votes = agreeing('expression', 'standard')
    semantic_votes = agreeing('expression', 'semantic_revision')
    normalization_votes = agreeing('expression', 'lossless_normalization')
    standard_quorum = quorum(standard_votes)
    revision_quorum = quorum(semantic_votes, min(2, required), min(2, families))
    normalization_quorum = quorum(normalization_votes, min(2, required), min(2, families))
    if standard_quorum and not revision_quorum and consensus.get('expression_complete', True):
        expression = 'standard'
    elif responded and semantic_votes and (revision_quorum or not standard_quorum):
        expression = 'semantic_revision'
    elif responded and normalization_votes and (normalization_quorum or not standard_quorum):
        expression = 'lossless_normalization'
    else:
        expression = 'unresolved'
    guard = proposal.get('ontology_check') or {}
    valid_mapping = agreeing('mapping', 'valid')
    opposing_mapping = agreeing('mapping', 'conflict')
    mapping = ('valid' if guard.get('status') == 'pass' and not opposing_mapping and quorum(valid_mapping) else
               'conflict' if opposing_mapping or guard.get('status') == 'fail' else
               'context_incomplete' if guard.get('type_unknown') or not guard.get('relation_known', True) else 'unassigned')
    preparation = None
    if 'mapping_preflight_policy' in proposal:
        from .mapping_preflight import frozen
        preparation = frozen(proposal)
        if not preparation['judgment_ready']:
            mapping = 'context_incomplete'
    policy = proposal.get('review_scope_policy') or DEFAULT_POLICY
    if guard.get('mode') == 'disabled':
        mapping = 'not_applicable'
    elif guard.get('status') == 'unmapped' and not opposing_mapping:
        mapping = 'unmapped'
    include_votes, exclude_votes = [], []
    excluded_set = set(policy.get('excluded_scopes', []))
    categories=SCOPES if policy.get('version')=='knowledge_scope_v1' else set(policy.get('categories',{}))
    for vote in votes:
        category = vote.get('knowledge_scope') or opinion(vote, 'scope').get('knowledge_scope')
        if category in categories and category != 'unresolved':
            (exclude_votes if category in excluded_set else include_votes).append((category, vote))
    def pick_category(pairs, prefer_conditional=False):
        from collections import Counter
        counts = Counter(category for category, _ in pairs)
        return min(counts, key=lambda category: (-counts[category],
            0 if prefer_conditional and category == 'conditional' else 1, category))
    scope, confirmed = 'unresolved', False
    include_quorum = quorum([v for _, v in include_votes])
    exclude_quorum = quorum([v for _, v in exclude_votes], min(2, required), min(2, families))
    if not hard and include_quorum and not exclude_quorum and len(include_votes) > len(exclude_votes):
        scope, confirmed = pick_category(include_votes, True), True
    elif not hard and exclude_quorum and not include_quorum and len(exclude_votes) > len(include_votes):
        scope, confirmed = pick_category(exclude_votes), True
    scope_result = classification_decision(scope, confirmed, policy)
    supporters = include_votes if scope_result['status'] == 'include' else exclude_votes if scope_result['status'] == 'exclude' else []
    dissenters = exclude_votes if scope_result['status'] == 'include' else include_votes if scope_result['status'] == 'exclude' else []
    scope_result.update(aggregation_policy='scope_action_majority_v1',
        action_vote_counts={'include': len(include_votes), 'exclude': len(exclude_votes)},
        action_support_voter_ids=sorted(v['voter_id'] for _, v in supporters),
        dissenting_opinions=[{'voter_id': v['voter_id'], 'knowledge_scope': category} for category, v in dissenters])
    return {'version': VERSION, 'source': {'status': source,
                'core_relation_status': consensus.get('core_source_support_result'),
                'evidence_ids': sorted({eid for v in votes for key in ('supporting_evidence_ids', 'counter_evidence_ids') for eid in v.get(key, [])})},
            'expression': {'status': expression, 'findings': findings},
            'mapping': {'status': mapping, 'effective_mapping_status': consensus.get('effective_mapping_status'),
                        'reason_codes': guard.get('reason_codes', []), **({'preflight': preparation} if preparation else {})},
            'scope': scope_result}
