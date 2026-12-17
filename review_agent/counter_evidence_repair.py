"""Recover counterevidence judgments from citations already present in a ballot."""
from copy import deepcopy


def _ids(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def allowed_ids(proposal):
    return {item['evidence_id'] for item in (proposal.get('evidence_bundle') or {}).get('items', [])}


def repair(raw, allowed):
    if not isinstance(raw, dict) or not isinstance(raw.get('dimensions'), dict):
        return raw, None
    dims = raw['dimensions']
    support, counter = dims.get('triple_support'), dims.get('counterevidence')
    assessments = raw.get('evidence_assessments')
    if (not isinstance(support, dict) or not isinstance(counter, dict) or not isinstance(assessments, list)
            or any(not isinstance(item, dict) for item in assessments)
            or any(item.get('role') == 'counter' for item in assessments)):
        return raw, None

    resolved = counter.get('status') in ('pass', 'not_applicable')
    if support.get('status') == 'contradicted':
        positive = {item['evidence_id'] for item in assessments
                    if item.get('role') == 'support' and isinstance(item.get('evidence_id'), str)}
        citations = _ids(counter.get('evidence_ids')) + _ids(support.get('evidence_ids'))
        promoted = list(dict.fromkeys(eid for eid in citations if eid in allowed and eid not in positive))
        updated = deepcopy(raw)
        updated_counter = updated['dimensions']['counterevidence']
        if promoted:
            updated_assessments = updated['evidence_assessments']
            by_id = {item['evidence_id']: item for item in updated_assessments
                     if isinstance(item.get('evidence_id'), str)}
            for eid in promoted:
                if eid in by_id:
                    by_id[eid]['role'] = 'counter'
                else:
                    updated_assessments.append({'evidence_id': eid, 'role': 'counter',
                                                'note': 'Cited by the model in its contradiction judgment'})
            for key in ('primary_evidence_ids', 'counterevidence_reviewed_ids'):
                if isinstance(updated.get(key), list):
                    updated[key] = [eid for eid in updated[key] if eid not in promoted]
            if resolved:
                updated_counter['status'] = 'fail'
            if updated_counter.get('evidence_ids') == []:
                updated_counter['evidence_ids'] = promoted.copy()
            return updated, {'counter_evidence_repair': 'promoted_counter_role', 'repaired_counter_ids': promoted}

        updated['dimensions']['triple_support']['status'] = 'insufficient'
        if (resolved or counter.get('status') == 'fail') and counter.get('evidence_ids') == []:
            updated_counter['status'] = 'unknown'
        return updated, {'counter_evidence_repair': 'downgraded_to_insufficient'}

    if resolved and counter.get('evidence_ids') == []:
        # A dismissed potential counterexample explicitly records material inspected.
        reviewed = list(dict.fromkeys(eid for eid in _ids(raw.get('counterevidence_reviewed_ids')) if eid in allowed))
        updated = deepcopy(raw)
        updated_counter = updated['dimensions']['counterevidence']
        if reviewed:
            updated_counter['evidence_ids'] = reviewed
            return updated, {'counter_evidence_repair': 'reused_reviewed_counterevidence', 'repaired_counter_ids': reviewed}
        updated_counter['status'] = 'unknown'
        return updated, {'counter_evidence_repair': 'downgraded_counterevidence_to_unknown'}
    return raw, None


def replay(raw, vote, recorded, proposal=None):
    """Check the stored trace against the original body and any frozen evidence available."""
    trace = {key: vote[key] for key in ('counter_evidence_repair', 'repaired_counter_ids') if key in vote}
    if not trace:
        return raw
    # A normalized ballot retains those citations. Callers with the proposal also verify bundle membership.
    dimensions = recorded['dimensions']
    allowed = (allowed_ids(proposal) if proposal is not None else
               set(dimensions['triple_support']['evidence_ids'] + dimensions['counterevidence']['evidence_ids']
                   + recorded['counterevidence_reviewed_ids']))
    updated, expected = repair(raw, allowed)
    if trace != expected:
        raise ValueError('counterevidence repair differs from original response')
    return updated
