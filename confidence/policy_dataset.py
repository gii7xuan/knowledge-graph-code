"""Document-group splits and frozen routing inputs for calibration replay."""
from review_agent.tiered_routing import finite_probability, knowledge_value_signal, routing_global_blockers


def split_rows(rows, manifest):
    groups = {name: set(manifest.get(name + '_document_ids') or []) for name in ('train','calibration','test')}
    if not all(groups.values()):
        raise ValueError('train, calibration and test document groups must all be nonempty')
    names = list(groups)
    for i, name in enumerate(names):
        if any(groups[name] & groups[other] for other in names[i+1:]):
            raise ValueError('split manifest leaks document groups')
    result = {name: [] for name in names}
    candidate_groups = {}
    for row in rows:
        membership = [name for name in names if row.get('document_id') in groups[name]]
        if len(membership) != 1:
            raise ValueError('every row requires one declared document partition')
        name = membership[0]
        candidate_id = row.get('candidate_id')
        if candidate_id and candidate_groups.setdefault(candidate_id, name) != name:
            raise ValueError('candidate revisions leak across partitions')
        result[name].append(row)
    return result


def static_gate(row, branch):
    """No score, threshold, validation flag or cold-start flag enters this gate."""
    axes, guard, consensus = row.get('axes_signal'), row.get('guard'), row.get('consensus')
    if not isinstance(axes, dict) or not isinstance(guard, dict) or not isinstance(consensus, dict):
        raise ValueError('policy replay requires frozen axes, guard and consensus')
    evidence={'items':[{'anchor_valid':True}], 'anchor_validation_complete':row.get('evidence_anchor_complete',False)}
    if routing_global_blockers(guard,evidence,consensus,axes,row.get('routing_gaps')) or not consensus.get('independent_review_completed'):
        return False
    gaps=row.get('routing_gaps') or {}
    scope = row.get('scope_signal') or {}
    if scope.get('excluded') or axes.get('axes_definitive_reject') or knowledge_value_signal(row.get('knowledge_value'))['status'] == 'low':
        return False
    targets = row.get('repair_targets') or consensus.get('repairable_reason_codes') or axes.get('axes_repairable')
    maximum=max(0,int((row.get('admission_policy') or {}).get('max_auto_revisions',1)))
    if targets and (consensus.get('source_support_consensus') or {}).get('result') != 'contradicted' and row.get('auto_revision_count',0)<maximum:
        return False
    if axes.get('axes_admission_blocking'):
        return False
    if branch == 'accept':
        return bool(guard.get('status') == 'pass' and axes.get('ready_for_admission') and
                    consensus.get('accept_review_completed') and not targets and not gaps.get('identity_unresolved')
                    and not gaps.get('critical_issues_unresolved'))
    return True


def evaluate_routes(rows, policy):
    from types import SimpleNamespace
    from review_agent.tiered_routing import compute_proposed_route, merge_admission_policy
    from confidence.risk_policy import RiskPolicy
    parsed = RiskPolicy(policy)
    totals, buckets = 0., {}
    for row in rows:
        sampling = row.get('sampling_probability',1.)
        if not finite_probability(sampling) or sampling <= 0:
            raise ValueError('sampling probability must be in (0,1]')
        weight = 1. / sampling
        totals += weight
        frozen = merge_admission_policy(parsed.policy, {'auto_routing_enabled':True,'auto_accept_enabled':True,
            'auto_revise_enabled':True,'semantic_auto_reject_enabled':True,'cold_start_fallback_enabled':False,
            'allow_contradicted_reject_without_threshold':True})
        frozen.update(calibrator_ready=True,calibrator_artifact_sha256=row['calibrator_artifact_sha256'])
        route = compute_proposed_route(guard=row['guard'],
            evidence={'items':[{'anchor_valid':True}], 'anchor_validation_complete':row.get('evidence_anchor_complete',False)},
            consensus=row['consensus'],probability=SimpleNamespace(probability=row['calibrated_probability'],status=row.get('calibration_status','ok')),
            admission_policy=frozen,axes_signal=row['axes_signal'],scope_signal=row.get('scope_signal'),
            gaps=row.get('routing_gaps') or {},
            knowledge_value=row.get('knowledge_value'),auto_revision_count=row.get('auto_revision_count',0),repair_targets=row.get('repair_targets'))
        decision=route['decision']
        name=('auto_accept (auto_revised)' if row.get('revision_source')=='auto_revise' else 'auto_accept (direct)') if decision=='auto_accept' else (
            'auto_reject (probability)' if decision=='auto_reject' and route.get('reason_codes')==['LOW_CONFIDENCE'] else
            'auto_reject (semantic/scope)' if decision=='auto_reject' else decision)
        bucket=buckets.setdefault(name,{'count':0,'weighted_count':0.,'weighted_correct':0.})
        bucket['count']+=1;bucket['weighted_count']+=weight
        if decision in {'auto_accept','auto_reject'}:
            bucket['weighted_correct']+=weight*int(row['label']==(1 if decision=='auto_accept' else 0))
    for name,bucket in buckets.items():
        bucket['coverage']=bucket['weighted_count']/totals if totals else 0.
        bucket['precision']=bucket.pop('weighted_correct')/bucket['weighted_count'] if name.startswith(('auto_accept','auto_reject')) else None
    return {'sample_count':len(rows),'buckets':buckets,'weighting':'inverse_sampling_probability'}
