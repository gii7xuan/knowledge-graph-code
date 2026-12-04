"""Propose bounded constraint repairs; never treat a proposal as admission."""
from copy import deepcopy

from .contracts import sha256_json


POLICY = {
    'version': 'constraint_repair_v1',
    'required_axes': {'source': 'supported', 'expression': 'standard',
                      'mapping': 'conflict', 'scope': 'include'},
    'operation': 'review_existing_object_property_domain_range',
    'publication': 'existing_high_impact_review_policy',
    'admission': 'new_release_new_revision_new_review',
}


def policy_for(config):
    extension = config.get('ontology_extension') or {}
    if not (extension.get('constraint_repair') or {}).get('enabled'):
        return None
    if not extension.get('enabled'):
        raise ValueError('constraint repair requires ontology_extension.enabled')
    if config.get('validator_contract_version') not in {'validator_response_v7', 'validator_response_v8'}:
        raise ValueError('constraint repair requires independent four-axis review')
    return deepcopy(POLICY)


def plan(guard, candidate, proposal, votes, consensus, gaps, issues=()):
    """Return a draft only for unanimous, current, purely structural conflicts."""
    def blocked(reason):
        return {'status': 'blocked', 'reason': reason}

    policy = proposal.get('constraint_repair_policy')
    if policy is None:
        return {'status': 'disabled'}
    if policy != POLICY or proposal.get('constraint_repair_policy_hash') != sha256_json(POLICY):
        return blocked('frozen_policy_mismatch')
    if any((consensus.get('review_axes') or {}).get(axis, {}).get('status') != value
           for axis, value in POLICY['required_axes'].items()):
        return blocked('four_axis_preconditions_not_met')
    if any(gaps.get(key) for key in ('validation_missing', 'version_stale', 'ontology_not_checked',
            'unresolved_counterevidence', 'unresolved_support_conflict', 'protected_evidence_omitted',
            'unreviewed_discovered_evidence', 'identity_unresolved')):
        return blocked('unresolved_review_obligation')
    if any(issue.get('status','open')!='resolved' and issue.get('code') in {
            'source_conflict','counterevidence','CONDITION_MISSING','QUALIFIER_MISMATCH',
            'DIRECTION_MISMATCH','revision_proposed'} for issue in issues):
        return blocked('unresolved_source_or_candidate_issue')
    members = {m['id'] for m in proposal['committee_members']}
    if (len(votes) != len(members) or len(members) < 3
            or {v.get('voter_id') for v in votes} != members
            or set(consensus.get('eligible_voter_ids', [])) != members
            or not consensus.get('diversity_ready')):
        return blocked('complete_independent_committee_required')
    triple = candidate['triple']
    relation_id = triple.get('relation_id')
    from .scope_policy import classification_decision
    for vote in votes:
        if (vote.get('response_status') != 'ok'
                or vote.get('proposal_digest') != proposal['proposal_digest']
                or vote.get('round_id') != proposal['round_id']
                or vote.get('counter_evidence_ids')
                or vote.get('mapping_diagnosis') != 'constraint_conflict'
                or vote.get('mapping', {}).get('relation_id') != relation_id
                or vote.get('mapping', {}).get('competing_relation_ids')
                or vote.get('expression_findings')
                or any((vote.get('review_axes') or {}).get(a, {}).get('status') != s
                       for a, s in POLICY['required_axes'].items() if a!='scope')
                or classification_decision(vote.get('knowledge_scope'),True,
                    proposal.get('review_scope_policy'))['status']!='include'):
            return blocked('unanimous_bound_relation_diagnosis_required')
    if (candidate.get('ontology_version') != guard.snapshot.ontology_version
            or proposal['candidate'] != candidate):
        return blocked('candidate_or_release_changed')
    relation = guard.relations.get(relation_id)
    if not relation or relation['kind'] != 'object_property' or triple.get('tail_kind', 'entity') != 'entity':
        return blocked('existing_object_property_required')
    if guard.snapshot.constraint_semantics != 'allowed_any' or any(
            relation.get(side + '_semantics', 'any') != 'any' for side in ('domain', 'range')):
        return blocked('union_constraint_semantics_required')
    endpoint_ids = [triple.get('head_type'), triple.get('tail_type')]
    if any(identity not in guard.classes or not (guard.classes[identity].get('definition')
            or guard.classes[identity].get('description') or guard.classes[identity].get('definitions'))
            for identity in endpoint_ids):
        return blocked('defined_existing_endpoint_types_required')
    check = guard.check(candidate)
    failures = set(check.get('reason_codes') or [])
    if not failures or not failures <= {'DOMAIN_CONSTRAINT_FAILED', 'RANGE_CONSTRAINT_FAILED'}:
        return blocked('domain_range_only_conflict_required')
    if not (relation.get('definition') or relation.get('description') or relation.get('definitions')):
        return blocked('relation_definition_required')
    changes = {'term_id': relation_id}
    from ontologyBuild.ontology_adapter import normalize_name
    for field, endpoint in zip(('domain', 'range'), endpoint_ids):
        if check[field + '_status'] != 'fail':
            continue
        old = relation.get(field) or []
        if not isinstance(old, list) or not old:
            return blocked('explicit_existing_constraint_required')
        resolved = [guard.class_index.get(normalize_name(value)) for value in old]
        if None in resolved:
            return blocked('unknown_existing_constraint_class')
        widened = sorted(set(resolved) | {endpoint})
        if len(widened) > 16:
            return blocked('constraint_size_limit')
        changes[field] = widened
    allowed_evidence = {e['evidence_id'] for e in proposal['evidence_bundle']['items']
                        if e.get('anchor_valid') is True}
    support = set().union(*(set(v.get('supporting_evidence_ids') or []) for v in votes))
    if not support or not support <= allowed_evidence:
        return blocked('current_anchored_support_required')
    return {'status': 'proposed', 'change_kind': 'revise_constraint',
            'proposed_changes': changes, 'evidence_ids': sorted(support),
            'description': 'Source-supported candidate has a unanimous domain/range conflict. '
                'Independently verify relation meaning, endpoint typing and global impact before widening. '
                'This draft does not validate the candidate or authorize publication.',
            'lookup': {'scope': 'full_frozen_ontology', 'candidate_revision': candidate['revision'],
                **{k: candidate[k] for k in ('ontology_release_id', 'ontology_version', 'profile_hash')},
                'matched_ids': [relation_id], 'matched_definitions': [deepcopy(relation)],
                'constraint_repair_key': [relation_id, *endpoint_ids],
                'constraint_repair_policy_hash': sha256_json(POLICY)}}


def submit(repository, candidate, proposal, draft, expected_row_version):
    return repository.create_extension_request(candidate, expected_row_version=expected_row_version,
        proposal=proposal, change_kind=draft['change_kind'], description=draft['description'],
        proposed_changes=draft['proposed_changes'], evidence_ids=draft['evidence_ids'],
        full_lookup=draft['lookup'])
