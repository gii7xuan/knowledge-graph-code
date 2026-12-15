"""Pure, evidence-aware tiered routing shared by online review and offline replay.

This module never writes decisions or calls a model. Missing inputs fail closed;
rule buckets are ordinal evidence assessments, never invented probabilities.
"""
from copy import deepcopy
import math

VERSION = 'tiered_routing_v9'
REPAIRABLE_REASONS = frozenset({
    'CONDITION_MISSING', 'QUALIFIER_MISMATCH', 'DIRECTION_MISMATCH',
    'EXPRESSION_REVISION_NEEDED', 'QUALIFIER_INCOMPLETE',
    'ONTOLOGY_MAPPING_REPAIRABLE', 'NORMALIZATION_REQUIRED',
    'PROPOSITION_ENDPOINT_REQUIRES_REVISION',
})
BRANCH_FLAGS = {'accept': 'auto_accept_enabled', 'revise': 'auto_revise_enabled',
                'reject': 'semantic_auto_reject_enabled'}


def finite_probability(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1


def knowledge_value_signal(value=None, config=None):
    value, config = value or {}, config or {}
    score = value.get('score')
    result = {'status': 'unknown', 'score': score if finite_probability(score) else None,
              'reason_codes': []}
    if not finite_probability(score) or value.get('error') or value.get('disagreement'):
        return result
    lower = config.get('knowledge_value_reject_max_score', .35)
    upper = config.get('knowledge_value_min_score', .6)
    if not finite_probability(lower) or not finite_probability(upper) or lower >= upper:
        raise ValueError('knowledge value boundaries must satisfy 0 <= low < high <= 1')
    status = 'high' if score >= upper else 'low' if score < lower else 'unknown'
    label = value.get('raw_label', value.get('status'))
    if label == 'unknown' or 'KNOWLEDGE_VALUE_INCONSISTENT' in (value.get('reason_codes') or []):
        result['reason_codes'] = list(value.get('reason_codes') or [])
        return result
    if label in {'high', 'low'} and label != status:
        result['reason_codes'] = ['KNOWLEDGE_VALUE_INCONSISTENT']
        return result
    result['status'] = status
    return result


def completion_signals(consensus, votes=(), *, required_votes=None, minimum_families=None):
    """Only raw eligible vote counts/reasons enter this calculation, never axes."""
    c = consensus
    required = int(required_votes or c.get('required_votes') or 3)
    families = int(minimum_families or c.get('minimum_distinct_families') or 3)
    size = int(c.get('committee_size') or required)
    valid, invalid, uncertain = (int(c.get(k, 0)) for k in ('valid_votes', 'invalid_votes', 'uncertain_votes'))
    responded = valid + invalid + uncertain
    reasons = set(c.get('repairable_reason_codes') or [])
    for vote in votes:
        if vote.get('response_status') == 'ok':
            reasons.update(set(vote.get('reason_codes') or []) & REPAIRABLE_REASONS)
    hard = bool(c.get('unresolved_counterevidence') or c.get('unresolved_support_conflict')
                or valid >= 2 and invalid >= 2)
    conflict = 'hard' if hard else 'soft' if uncertain or reasons or valid and invalid else 'none'
    accept = (valid >= required and c.get('valid_distinct_family_count', 0) >= families
              and c.get('error_votes', 0) + c.get('missing_votes', 0) <= size - required)
    reject = (not hard and valid == 0 and (
        invalid >= min(2, required) and c.get('invalid_distinct_family_count', 0) >= min(2, families)
        or (c.get('raw_source_support_consensus') or c.get('source_support_consensus') or {}).get('result') == 'contradicted'))
    revise = (responded >= min(2, required) and not hard and bool(reasons or (
        valid >= max(2, required - 1) and invalid == 0 and (uncertain or conflict == 'soft'))))
    return {'conflict_level': conflict, 'repairable_reason_codes': sorted(reasons),
            'responded_votes': responded, 'valid_ratio': valid / responded if responded else 0.,
            'invalid_ratio': invalid / responded if responded else 0.,
            'uncertain_ratio': uncertain / responded if responded else 0.,
            'accept_review_completed': bool(accept), 'reject_review_completed': bool(reject),
            'revise_review_completed': bool(revise), 'minimum_distinct_families': families,
            'independent_review_completed': bool(responded >= min(2, required) and (accept or reject or revise))}


def merge_admission_policy(policy, routing, *, calibrator=None, committee=None, scope_policy=None, mode='shadow'):
    """Freeze authorization separately from the validation readiness of each branch."""
    p, r = deepcopy(policy), deepcopy(routing)
    missing = p.get('policy_origin', 'missing_or_default') == 'missing_or_default'
    snapshot = {**p, **r, 'tiered_routing': True, 'mode': mode,
                'policy_version': p.get('policy_version', VERSION),
                'policy_origin': p.get('policy_origin', 'missing_or_default'),
                'manually_disabled': bool(p.get('manually_disabled')),
                'calibrator_ready': bool(calibrator and calibrator.ready),
                'calibrator_artifact_sha256': getattr(calibrator, 'artifact_sha256', None),
                'policy_calibrator_artifact_sha256': p.get('calibrator_artifact_sha256'),
                'feature_schema_version': getattr(calibrator, 'feature_schema_version', 'review_features_v3'),
                'policy_feature_schema_version': p.get('feature_schema_version', 'review_features_v3')}
    disabled = set(p.get('disabled_branches') or [])
    for branch, flag in BRANCH_FLAGS.items():
        validated = bool(p.get(branch + '_validated')) if branch != 'revise' else True
        # A failed calibration is not an operator veto.
        snapshot[flag] = bool(r.get(flag, False) and branch not in disabled and flag not in disabled
                              and (missing or not validated or p.get(flag, True)))
    for branch, alias in (('accept', 'high'), ('reject', 'low')):
        snapshot[branch + '_validated'] = bool(p.get(branch + '_validated'))
        threshold = p.get(alias + '_threshold', p.get(branch + '_threshold'))
        if snapshot[branch + '_validated'] and not finite_probability(threshold):
            raise ValueError('validated branch requires a finite probability threshold')
        snapshot[alias + '_threshold'] = snapshot[branch + '_threshold'] = threshold
    high, low = snapshot.get('high_threshold'), snapshot.get('low_threshold')
    if high is not None and low is not None and not low < high:
        raise ValueError('reject threshold must be below accept threshold')
    snapshot['policy_ready'] = snapshot['accept_validated']
    snapshot['auto_routing_enabled'] = bool(r.get('auto_routing_enabled', False))
    if committee:
        snapshot['committee'] = {'committee_size': len(committee.voter_ids), 'required_votes': committee.required_votes,
                                 'minimum_distinct_families': committee.minimum_distinct_families}
    if scope_policy:
        snapshot['scope_policy'] = deepcopy(scope_policy)
    return snapshot


def _required_definition_missing(guard):
    return guard.get('mode') != 'disabled' and guard.get('require_relation_definition') and (
        guard.get('definition_available') is False or guard.get('ontology_definition_missing'))


def classify_axes(axes, *, complete=True, guard=None):
    guard = guard or {}
    mapping_enabled = guard.get('mode') != 'disabled'
    statuses = {k: (axes.get(k) or {}).get('status') for k in ('source', 'expression', 'mapping', 'scope')}
    global_blocks, admission, repairs, actions = [], [], [], []
    source, expression, mapping, scope = (statuses[k] for k in ('source', 'expression', 'mapping', 'scope'))
    preparation = ((axes.get('mapping') or {}).get('preflight') or {}) if mapping_enabled else {}
    mapping_repair = 'ONTOLOGY_MAPPING_REPAIRABLE' in preparation.get('repairable_reason_codes', [])
    endpoint_repair = ('PROPOSITION_ENDPOINT_REQUIRES_REVISION' in preparation.get('repairable_reason_codes', [])
                       and any(not row.get('missing_information') for row in preparation.get('relation_candidates', []))
                       and not _required_definition_missing(guard))
    if endpoint_repair and source != 'contradicted':
        repairs.append('PROPOSITION_ENDPOINT_REQUIRES_REVISION')
        actions.append('semantic_revision_required')
    allowed = {'source': {'supported', 'contradicted', 'insufficient', 'unresolved'},
               'expression': {'standard', 'semantic_revision', 'lossless_normalization', 'unresolved'},
               'mapping': {'valid', 'unmapped', 'conflict', 'unassigned', 'context_incomplete'},
               'scope': {'include', 'exclude', 'unclear'}}
    if any(v not in allowed[k] for k, v in statuses.items() if mapping_enabled or k != 'mapping'):
        global_blocks.append('UNKNOWN_AXIS_STATE')
    if not complete:
        global_blocks.append('REVIEW_INCOMPLETE')
    if scope == 'unclear':
        global_blocks.append('SCOPE_REVIEW')
    if source in {'unresolved', 'insufficient'}:
        admission.append('SOURCE_OR_EVIDENCE_UNRESOLVED')
        actions.append('source_review' if source == 'unresolved' else 'evidence_insufficient')
    if expression in {'semantic_revision', 'lossless_normalization'} and source != 'contradicted':
        repairs.append('EXPRESSION_REVISION_NEEDED')
        actions.append('normalization_required' if expression == 'lossless_normalization' else 'semantic_revision_required')
    elif expression == 'unresolved':
        # A missing expression judgment alone is not an evidence-bound patch
        # target. Explicit raw repair reason codes remain available to routing.
        actions.append('expression_review')
    unmapped = mapping_enabled and mapping == 'unmapped' and guard.get('status') == 'unmapped'
    if unmapped:
        actions.append('ontology_alignment')
    elif mapping_enabled and mapping != 'valid' and scope != 'exclude':
        if endpoint_repair:
            pass  # Endpoint decomposition is reviewed before a new mapping.
        elif mapping_repair or (guard.get('relation_known') and not guard.get('type_unknown')
                                and not _required_definition_missing(guard)):
            repairs.append('ONTOLOGY_MAPPING_REPAIRABLE')
        else:
            global_blocks.append('ONTOLOGY_MAPPING_UNRESOLVED')
        actions.append('mapping_review')
    return {'axes_global_blocking': sorted(set(global_blocks)), 'axes_admission_blocking': admission,
            'axes_repairable': sorted(set(repairs)), 'axes_definitive_reject': scope == 'exclude',
            'axes_contradicted': source == 'contradicted',
            'endpoint_revision_required': endpoint_repair,
            'mapping_material_repairable': mapping_repair,
            'ready_for_alignment': complete and source == 'supported' and expression == 'standard'
                and scope == 'include' and unmapped,
            'ready_for_admission': (complete and source == 'supported' and expression == 'standard'
                and scope == 'include' and (not mapping_enabled or mapping == 'valid')), 'pending_actions': sorted(set(actions + [x.lower() for x in global_blocks])),
            'review_axes': deepcopy(axes if mapping_enabled else {**axes, 'mapping': {'status': 'not_applicable'}})}


def routing_global_blockers(guard, evidence, consensus, axes, gaps=None):
    """Threshold-independent blockers shared by live routing and policy fitting."""
    gaps, blockers = gaps or {}, []
    if consensus.get('conflict_level') == 'hard' or gaps.get('unresolved_counterevidence') or gaps.get('unresolved_support_conflict'):
        blockers.append('HARD_CONFLICT')
    for key in ('version_stale', 'validation_missing', 'ontology_not_checked', 'protected_evidence_omitted',
                'unreviewed_discovered_evidence', 'ontology_disagreement'):
        if gaps.get(key) and (guard.get('mode') != 'disabled' or not key.startswith('ontology_')):
            blockers.append(key.upper())
    if not evidence.get('items'):
        blockers.append('EVIDENCE_MISSING')
    if not evidence.get('anchor_validation_complete') or any(i.get('anchor_valid') is not True for i in evidence.get('items', [])):
        blockers.append('EVIDENCE_ANCHOR_UNVERIFIED')
    if consensus.get('responded_votes', 0) < min(2, int(consensus.get('required_votes') or 3)):
        blockers.append('INSUFFICIENT_RESPONSES')
    blockers.extend(axes.get('axes_global_blocking') or [])
    if _required_definition_missing(guard):
        blockers.append('ONTOLOGY_DEFINITION_MISSING')
    elif (guard.get('mode') != 'disabled' and (guard.get('hard_failure') or guard.get('type_unknown')) and guard.get('status') != 'unmapped'
          and not (axes.get('endpoint_revision_required') or axes.get('mapping_material_repairable'))):
        blockers.append('ONTOLOGY_STRUCTURE_CONFLICT' if guard.get('hard_failure') else 'ONTOLOGY_MAPPING_UNRESOLVED')
    return blockers


def compute_proposed_route(*, guard, evidence, consensus, probability, gaps=None, admission_policy=None,
                           axes_signal=None, scope_signal=None, knowledge_value=None, auto_revision_count=0,
                           malformed_required_fields=False, repair_targets=None):
    p, c, gaps = admission_policy or {}, consensus, gaps or {}
    axes, scope = axes_signal or {}, scope_signal or {}
    value = getattr(probability, 'probability', probability)
    status = getattr(probability, 'status', 'ok' if finite_probability(value) else 'unavailable')
    repairs = sorted(set(c.get('repairable_reason_codes') or []) | set(axes.get('axes_repairable') or []))
    targets = list(repair_targets or repairs)
    count = int(auto_revision_count)
    maximum = max(0, int(p.get('max_auto_revisions', 1)))

    def result(decision, reasons=(), *, basis=None, tier=None):
        return {'decision': decision, 'reason_codes': list(dict.fromkeys(reasons)),
                'admission_basis': basis, 'route_tier': tier or
                {'auto_accept': 'high', 'auto_revise': 'medium_revised', 'auto_reject': 'low', 'manual_review': 'uncertain', 'pending_ontology_alignment': 'alignment'}[decision],
                'repair_targets': targets, 'auto_revision_count': count}

    def branch(branch, decision, reasons=(), **kwargs):
        return result(decision, reasons, **kwargs) if p.get(BRANCH_FLAGS[branch]) else result('manual_review', ['AUTOMATIC_ROUTE_DISABLED'])

    if malformed_required_fields:
        return result('auto_reject', ['MALFORMED_REQUIRED_FIELDS'])
    blockers = []
    if not p.get('auto_routing_enabled') or p.get('manually_disabled'):
        blockers.append('POLICY_DISABLED')
    if status == 'incompatible':
        blockers.append('CALIBRATOR_INCOMPATIBLE')
    if p.get('policy_origin') == 'calibrated' and p.get('calibrator_ready'):
        if (not p.get('calibrator_artifact_sha256') or
                p.get('policy_calibrator_artifact_sha256') != p.get('calibrator_artifact_sha256') or
                p.get('policy_feature_schema_version') != p.get('feature_schema_version')):
            blockers.append('CALIBRATOR_POLICY_MISMATCH')
    blockers.extend(routing_global_blockers(guard,evidence,c,axes,gaps))
    if blockers:
        # Repairing an explicitly source-grounded expression is distinct from
        # admitting it. Unresolved scope is checked again on the new revision.
        if (set(blockers)=={'SCOPE_REVIEW'} and targets and p.get('targeted_revision_before_scope_resolution')
                and p.get('auto_revise_enabled') and count<maximum
                and c.get('core_source_support_result')=='supported'
                and c.get('responded_votes',0)>=int(c.get('required_votes') or 3)
                and c.get('distinct_family_count',0)>=int(c.get('minimum_distinct_families') or 3)):
            return result('auto_revise',['SOURCE_GROUNDED_REPAIR_REQUIRES_SCOPE_RECHECK'])
        return result('manual_review', blockers)
    kv = knowledge_value_signal(knowledge_value, p)
    if scope.get('excluded') or axes.get('axes_definitive_reject') or kv['status'] == 'low':
        return branch('reject', 'auto_reject', ['LOW_KNOWLEDGE_VALUE' if kv['status'] == 'low' else 'EXCLUDED_KNOWLEDGE_SCOPE'])
    if (guard.get('mode') != 'disabled' and guard.get('status') == 'unmapped' and not guard.get('hard_failure')
            and axes.get('ready_for_alignment') and c.get('independent_review_completed')
            and not gaps.get('critical_issues_unresolved')
            and set(targets) <= {'ONTOLOGY_MAPPING_REPAIRABLE'}):
        return result('pending_ontology_alignment', ['ONTOLOGY_ALIGNMENT_PENDING'])
    calibrated = status == 'ok' and finite_probability(value)
    accept_valid = calibrated and p.get('accept_validated')
    reject_valid = calibrated and p.get('reject_validated')
    fallback = bool(p.get('cold_start_fallback_enabled') and status in {'ok', 'unavailable'})
    high, low = p.get('high_threshold'), p.get('low_threshold')
    admission_blocked = bool(axes.get('axes_admission_blocking'))
    soft_recheck=bool(count and p.get('recheck_soft_abstention_enabled'))
    rule_high = (c.get('accept_review_completed') and c.get('conflict_level') in ({'none','soft'} if soft_recheck else {'none'})
                 and c.get('invalid_votes', 0) == 0 and guard.get('status') == 'pass'
                 and axes.get('ready_for_admission') and not targets)
    rule_low = bool(c.get('reject_review_completed') and not admission_blocked)
    accept_fallback = fallback and not accept_valid and (not reject_valid or value > low)
    reject_fallback = fallback and not reject_valid and (not accept_valid or value < high)
    if (not admission_blocked and not targets and guard.get('status') == 'pass' and axes.get('ready_for_admission')
            and not gaps.get('identity_unresolved') and not gaps.get('critical_issues_unresolved') and (
                accept_valid and value >= high or accept_fallback and rule_high)):
        return branch('accept', 'auto_accept', basis='calibrated' if accept_valid else 'rule_fallback')
    source = (c.get('source_support_consensus') or {}).get('result')
    if targets and source != 'contradicted' and count < maximum and c.get('responded_votes', 0) >= min(2, int(c.get('required_votes') or 3)):
        if p.get('auto_revise_enabled'):
            return result('auto_revise', repairs or ['TARGETED_REVISION_REQUIRED'])
        return result('manual_review', ['AUTOMATIC_ROUTE_DISABLED'])
    if (axes.get('axes_contradicted') and p.get('allow_contradicted_reject_without_threshold') or
            not admission_blocked and (reject_valid and value <= low or reject_fallback and rule_low)):
        return branch('reject', 'auto_reject', ['SOURCE_CONTRADICTS' if axes.get('axes_contradicted') else 'LOW_CONFIDENCE'])
    medium = (accept_valid and reject_valid and low < value < high or
              fallback and c.get('revise_review_completed') and (not accept_valid or value < high)
              and (not reject_valid or value > low))
    if medium and count < maximum and (targets or c.get('conflict_level') == 'soft') and (not admission_blocked or targets):
        return branch('revise', 'auto_revise', ['MEDIUM_CONFIDENCE_REVISION'])
    return result('manual_review', ['AUTO_REVISE_UNRESOLVED' if count >= maximum else
                  'SOURCE_OR_EVIDENCE_UNRESOLVED' if admission_blocked else 'POLICY_THRESHOLD_NOT_MET'])
NO_FIX_PLACEHOLDERS = {"", "无", "无需修改", "不需要修改", "none", "null", "n/a"}


def batch_screening_verdict(row, policy, *, allow_insufficient_reject=False):
    """Return a settleable direction from one evidence-bound compact response."""
    if not row or (row.get("suggested_fix") or "").strip().casefold() not in NO_FIX_PLACEHOLDERS:
        return None
    if (row["verdict"] == "valid" and row["confidence"] >= policy["fast_accept_min_confidence"]
            and row.get("evidence_quote")
            and (row["source_status"], row["expression_status"], row["scope_status"])
            == ("supported", "standard", "include")):
        return "valid"
    if (row["verdict"] == "invalid" and row["confidence"] >= policy["fast_reject_min_confidence"]
            and (row["source_status"] == "contradicted" or row["scope_status"] == "exclude"
                 or (allow_insufficient_reject and row["source_status"] == "insufficient"))):
        return "invalid"
    return None
