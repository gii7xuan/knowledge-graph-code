"""Durable batch ontology gaps, separate from the truth of a source fact."""
import json
from collections import defaultdict
from uuid import uuid4

from .contracts import canonical_json, sha256_json
from ontologyBuild.ontology_adapter import normalize_name


def initialize_alignment(c):
    c.execute('''CREATE TABLE IF NOT EXISTS ontology_gap_registry(
        gap_key TEXT NOT NULL, candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
        revision INTEGER NOT NULL, kind TEXT NOT NULL, audit_id TEXT NOT NULL,
        record_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', extension_id TEXT,
        PRIMARY KEY(gap_key,candidate_id,revision))''')
    c.execute('CREATE INDEX IF NOT EXISTS ontology_gap_status ON ontology_gap_registry(status,kind)')


def fact_ontology_check(candidate, ontology):
    from .ontology_guard import OntologyGuard, load_snapshot
    guard = OntologyGuard(load_snapshot(ontology))
    guard.batch_alignment = True
    result = guard.check(candidate)
    triple = candidate["triple"]
    hints = candidate.get("extraction_hints") or {}
    elements = result.setdefault("unmapped_elements", [])
    if triple.get("relation_id") not in guard.relations:
        surface = triple.get("surface_relation") or triple.get("relation") or triple.get("relation_label") or triple.get("relation_id")
        if surface:
            elements.append({"kind": "relation", "value": surface})
    for side in ("head", "tail"):
        if side == "tail" and triple.get("tail_kind") == "literal":
            continue
        field = side + "_type"
        assigned = triple.get(field)
        if normalize_name(assigned) not in guard.class_index:
            value = assigned if assigned and str(assigned).casefold() != "unknown" else (
                hints.get(field + "_candidate") or triple.get(side))
            if value:
                elements.append({"kind": field, "value": value})
    if result["status"] in {"fail", "unknown"} and not elements and result.get("relation_id"):
        elements.append({"kind": "constraint", "value": result["relation_id"]})
    result["unmapped_elements"] = list({(e["kind"], e["value"]): e for e in elements}.values())
    return result


def record_gaps(c, candidate, audit_id, result, *, human_bundle=None):
    """Called inside the decision transaction; revisions never inflate frequency."""
    guard = result.get('guard') or {}
    elements = list(guard.get('unmapped_elements') or result.get('unmapped_elements') or [])
    if 'RELATION_DEFINITION_MISSING_WARNING' in guard.get('reason_codes', []):
        elements.append({'kind': 'definition', 'value': guard['relation_id']})
    for element in elements:
        if not element.get('value'):
            continue
        triple = candidate['triple']
        key = sha256_json([candidate.get('ontology_release_id'), candidate['ontology_version'],
            element['kind'], normalize_name(element['value']),
            triple.get('head_type'), triple.get('tail_type'), triple.get('tail_kind', 'entity')])
        record = {'element': element, 'triple': triple,
            'fact_review': {k: result.get(k) for k in ('review_axes', 'selected_round_id',
                'selected_proposal_digest', 'selected_evidence_hash', 'committee_version')},
            'evidence': (result.get('evidence_bundle') or {}).get('items', [])}
        if human_bundle:
            record.update(human_bundle_id=human_bundle["bundle_id"], ontology_reason_codes=guard.get("reason_codes", []))
            record['fact_review']['selected_proposal_digest'] = human_bundle["bundle_hash"]
        c.execute('''INSERT INTO ontology_gap_registry(gap_key,candidate_id,revision,kind,audit_id,record_json)
            VALUES(?,?,?,?,?,?) ON CONFLICT(gap_key,candidate_id,revision) DO UPDATE SET
            audit_id=excluded.audit_id,record_json=excluded.record_json''',
            (key, candidate['candidate_id'], candidate['revision'], element['kind'], audit_id or '', canonical_json(record)))
    return [element for element in elements if element.get('value')]


def dispatch_alignment(repository, run_id, config):
    """Freeze one bounded multi-gap task per release; enqueue only after all subscriptions exist.

    Reuses the ontology Agent's complete-schema search, multi-operation delta,
    independent review and publication outbox. Unselected gaps stay durable.
    """
    if config.get('mode') != 'active' or not (config.get('ontology_alignment') or {}).get('enabled', True):
        return []
    if not (config.get('ontology_extension') or {}).get('enabled'):
        return []
    limit = max(1, min(16, int((config.get('ontology_alignment') or {}).get('max_clusters_per_task', 8))))
    created = []
    with repository.transaction(immediate=True) as c:
        rows = c.execute('''SELECT g.*,r.candidate_json,c.row_version,c.workflow_state FROM ontology_gap_registry g
            JOIN candidates c ON c.candidate_id=g.candidate_id AND c.current_revision=g.revision
            JOIN candidate_revisions r ON r.candidate_id=g.candidate_id AND r.revision=g.revision
            JOIN decisions d ON d.decision_id=c.latest_decision_id AND d.active=1
            WHERE c.run_id=? AND c.human_status IN ('pending','confirmed') AND c.pending_extension_id IS NULL
            AND (CASE WHEN json_extract(g.record_json,'$.human_bundle_id') IS NOT NULL
                 THEN d.final_decision='human_confirm' AND json_extract(d.decision_json,'$.human_bundle_id')=json_extract(g.record_json,'$.human_bundle_id')
                 ELSE d.audit_id=g.audit_id END)
            AND g.status='pending' AND (g.kind='definition' OR c.workflow_state='pending_ontology_alignment')
            ORDER BY g.gap_key,g.candidate_id''', (run_id,)).fetchall()
        bases = defaultdict(list)
        eligible_cases = {}
        for row in rows:
            cid = row['candidate_id']
            if cid not in eligible_cases:
                case_id = repository._ensure_case(c, cid, config.get('case_budget'))
                limits, usage = c.execute("SELECT limits_json,usage_json FROM review_cases WHERE case_id=?",
                                          (case_id,)).fetchone()
                eligible_cases[cid] = (case_id if json.loads(usage).get('extension_requests', 0)
                                       < json.loads(limits)['extension_requests'] else None)
            if not eligible_cases[cid]:
                continue
            candidate = json.loads(row['candidate_json'])
            if not all(candidate.get(k) for k in ('ontology_release_id', 'ontology_version', 'profile_hash')):
                continue  # Preserve gaps until an immutable release is available.
            bases[(candidate['ontology_release_id'], candidate['ontology_version'], candidate['profile_hash'])].append(row)
        for base, members in bases.items():
            clusters = defaultdict(list)
            for row in members:
                clusters[row['gap_key']].append(row)
            keys = sorted(clusters, key=lambda k: (-len(clusters[k]), k))[:limit]
            selected = [r for k in keys for r in clusters[k]]
            # One candidate may contribute several missing terms; subscribe once.
            by_candidate = {r['candidate_id']: r for r in selected}
            extension_id = 'ext_' + uuid4().hex
            gap_list = [{'gap_key': k, 'frequency': len(clusters[k]),
                'candidate_ids': sorted({r['candidate_id'] for r in clusters[k]}),
                'element': json.loads(clusters[k][0]['record_json'])['element'],
                'examples': [json.loads(r['record_json'])['triple'] for r in clusters[k][:4]]} for k in keys]
            triggers = []
            for row in by_candidate.values():
                record = json.loads(row['record_json'])
                review = record['fact_review']
                triggers.append({'candidate_id': row['candidate_id'], 'revision': row['revision'],
                    'audit_id': row['audit_id'], 'round_id': review['selected_round_id'],
                    'source_proposal_digest': review['selected_proposal_digest'],
                    'evidence_hash': review['selected_evidence_hash'],
                    'evidence_ids': [e['evidence_id'] for e in record['evidence']], 'proposed_changes': {}})
                if record.get('human_bundle_id'):
                    triggers[-1]['human_bundle_id'] = record['human_bundle_id']
            task = {'extension_id': extension_id, 'contract_version': 'ontology_delta_v1', 'delta_revision': 1,
                'base_release_id': base[0], 'base_ontology_version': base[1], 'base_profile_hash': base[2],
                'change_kind': 'batch_alignment', 'description': 'Batch ontology alignment: search existing schema; '
                    'reuse terms via aliases or propose one minimal multi-operation extension. '
                    'Use retain_open_candidates for long-tail facts that need no core schema change.',
                'proposed_changes': {'gaps': gap_list}, 'trigger_candidates': triggers,
                'evidence_ids': sorted({eid for t in triggers for eid in t['evidence_ids']}),
                'status': 'proposed', 'risk_category': 'additive_draft', 'ontology_review_executed': False}
            c.execute('''INSERT INTO ontology_extension_tasks(extension_id,gap_key,base_release_id,
                base_ontology_version,base_profile_hash,status,task_json) VALUES(?,?,?,?,?,'proposed',?)''',
                (extension_id, sha256_json(['batch_alignment', extension_id]), *base, canonical_json(task)))
            for row in by_candidate.values():
                case = eligible_cases[row['candidate_id']]
                repository._charge_cases(c, [case], {'extension_requests': 1},
                    'extension_subscription:' + case + ':' + extension_id, 'ontology_alignment', extension_id)
                review = json.loads(row['record_json'])['fact_review']
                c.execute('INSERT INTO ontology_extension_subscriptions VALUES(?,?,?,?,?,\'active\')',
                    (extension_id, row['candidate_id'], row['revision'], row['row_version'] + 1, review['selected_proposal_digest']))
                c.execute('UPDATE candidates SET pending_extension_id=?,row_version=row_version+1 WHERE candidate_id=?',
                    (extension_id, row['candidate_id']))
                for selected_row in selected:
                    if selected_row['candidate_id'] == row['candidate_id']:
                        c.execute("UPDATE ontology_gap_registry SET status='submitted',extension_id=? WHERE gap_key=? AND candidate_id=? AND revision=? AND status='pending'",
                            (extension_id, selected_row['gap_key'], row['candidate_id'], row['revision']))
            repository.enqueue_job_in_transaction(c, 'ontology_extension',
                {'extension_id': extension_id, 'audit_id': 'ontology_audit_' + uuid4().hex})
            created.append(extension_id)
    return created
