"""Delete an explicitly selected stopped shadow round without losing billing fences."""
import json
from .contracts import canonical_json


def _receipt(value):
    if not isinstance(value,dict):value={}
    keep=('response_status','actual_calls','input_tokens','output_tokens','retryable','not_sent',
          'outcome_unknown','remote_outcome_unknown','worker_terminated','response_id','gateway_request_id')
    result={key:value[key] for key in keep if key in value}
    if value.get('error_code') in {'REQUEST_TIMEOUT_RETRYABLE','REQUEST_TIMEOUT_EXPIRED',
        'HARD_REQUEST_TIMEOUT','GATEWAY_REQUEST_OUTCOME_UNKNOWN','DISPATCH_OUTCOME_UNKNOWN'}:
        result['error_code']=value['error_code']
    result['results_deleted']=True
    return result


def reset_stopped_shadow_results(repository,run_ids):
    """No backups or semantic judgments retained; source revisions are immutable.

    Resolved cache entries are removed. Unknown/running reservations and opaque
    request-family hashes remain fenced; request attempts retain only counts and
    transport states. Case cost counters are not reset.
    """
    run_ids=tuple(dict.fromkeys(run_ids))
    if not run_ids:raise ValueError('explicit run IDs are required')
    report={'deleted_rows':{},'redacted_attempts':0,'removed_resolved_cache_entries':0,
            'preserved_unresolved_fences':0,'case_cost_counters_preserved':True}
    with repository.transaction(immediate=True) as connection:
        connection.execute('CREATE TEMP TABLE reset_candidates(candidate_id TEXT PRIMARY KEY)')
        connection.execute('INSERT INTO reset_candidates SELECT candidate_id FROM candidates WHERE run_id IN ('+
                           ','.join('?' for _ in run_ids)+')',run_ids)
        before=connection.execute('SELECT COUNT(*) FROM candidate_revisions WHERE candidate_id IN reset_candidates').fetchone()[0]
        report['source_revisions']=before
        connection.execute('CREATE TEMP TABLE reset_audits(audit_id TEXT PRIMARY KEY)')
        connection.execute('INSERT INTO reset_audits SELECT audit_id FROM audit_runs WHERE candidate_id IN reset_candidates')
        if connection.execute("SELECT 1 FROM audit_runs WHERE audit_id IN reset_audits AND (mode!='shadow' OR status='running') LIMIT 1").fetchone():
            raise ValueError('only stopped shadow audits can be reset by this operation')
        for table in ('decisions','review_events','admission_bundles','auto_revision_tasks','revision_drafts'):
            if connection.execute('SELECT 1 FROM '+table+' WHERE candidate_id IN reset_candidates LIMIT 1').fetchone():
                raise ValueError('authoritative/human/revision data requires a separately scoped reset: '+table)
        attempts=connection.execute("SELECT * FROM request_attempts r WHERE EXISTS (SELECT 1 FROM reset_audits a "
            "WHERE instr(r.metadata_json,'\"'||a.audit_id||'\"')>0)").fetchall()
        if any(row['state']=='running' for row in attempts):raise ValueError('old provider requests must settle before deleting results')
        keys={row['request_key'] for row in attempts}
        keys.update(row[0] for row in connection.execute("SELECT request_key FROM validation_requests "
            "WHERE json_extract(vote_json,'$.audit_id') IN reset_audits"))
        for row in attempts:
            metadata=json.loads(row['metadata_json']);binding=metadata.get('binding') or {}
            minimal={key:metadata[key] for key in ('task_type','service_key','generation','case_ids') if key in metadata}
            minimal['binding']={key:binding[key] for key in ('audit_id','candidate_id','document_id','voter_id',
                'model_id','model_identity','model_family','round_id','proposal_digest') if key in binding}
            minimal['results_deleted']=True
            connection.execute('UPDATE request_attempts SET metadata_json=?,result_json=?,raw_response_ref=NULL WHERE attempt_id=?',
                (canonical_json(minimal),canonical_json(_receipt(json.loads(row['result_json'] or '{}'))),row['attempt_id']))
            connection.execute('UPDATE request_attempt_events SET detail_json=? WHERE attempt_id=?',
                               (canonical_json({'results_deleted':True}),row['attempt_id']))
        report['redacted_attempts']=len(attempts)
        for key in keys:
            row=connection.execute('SELECT * FROM validation_requests WHERE request_key=?',(key,)).fetchone()
            if not row:continue
            value=json.loads(row['vote_json'] or '{}')
            if row['status'] in {'running','unknown'} or value.get('outcome_unknown'):
                connection.execute('UPDATE validation_requests SET vote_json=? WHERE request_key=?',
                                   (canonical_json(_receipt(value)),key))
                report['preserved_unresolved_fences']+=1
            else:
                connection.execute('DELETE FROM validation_requests WHERE request_key=?',(key,))
                report['removed_resolved_cache_entries']+=1
        for table in ('shadow_audit_observations','validator_attempts','validator_votes','review_response_corrections',
                      'dispute_focus_reviews','recovery_authorizations','planner_steps','agent_tool_calls',
                      'agent_checkpoints','issue_events','proposals','audit_runs'):
            cursor=connection.execute('DELETE FROM '+table+' WHERE audit_id IN reset_audits')
            report['deleted_rows'][table]=cursor.rowcount
        after=connection.execute('SELECT COUNT(*) FROM candidate_revisions WHERE candidate_id IN reset_candidates').fetchone()[0]
        if before!=after:raise RuntimeError('source revisions changed during result reset')
        if connection.execute('SELECT 1 FROM audit_runs WHERE candidate_id IN reset_candidates LIMIT 1').fetchone():
            raise RuntimeError('old audit results remain')
    return report
