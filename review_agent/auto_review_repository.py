"""SQLite transactions for automatic revision handoff and shadow observations."""
import json
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from .contracts import canonical_json, sha256_json


# Keep workbench totals and filters on the same definition of a result.
REVIEW_BUCKET = """CASE
    WHEN c.human_status='rejected' OR d.final_decision IN ('reject','auto_reject','rejected','human_reject') THEN 'rejected'
    WHEN c.human_status='accepted' OR d.final_decision='human_accept' THEN 'human_accept'
    WHEN d.final_decision='human_confirm' THEN 'human_confirm'
    WHEN d.final_decision IN ('auto_accept','auto_revise','manual_review') THEN d.final_decision
    END"""
REVIEW_BUCKETS = ('auto_accept', 'auto_revise', 'manual_review', 'human_confirm', 'human_accept', 'rejected')
INLINE_REVISION_LEASE_SECONDS = 210


def inline_lease_expiry():
    return (datetime.now(timezone.utc) + timedelta(seconds=INLINE_REVISION_LEASE_SECONDS)).isoformat(
        timespec='seconds').replace('+00:00', 'Z')


def initialize_auto_review(c):
    c.execute('''CREATE TABLE IF NOT EXISTS auto_revision_task_history(
        task_id TEXT NOT NULL,parent_audit_id TEXT NOT NULL,record_json TEXT NOT NULL,
        archived_epoch REAL NOT NULL,PRIMARY KEY(task_id,parent_audit_id))''')
    c.execute('''CREATE TABLE IF NOT EXISTS shadow_audit_observations(
        audit_id TEXT PRIMARY KEY REFERENCES audit_runs(audit_id), candidate_id TEXT NOT NULL,
        revision INTEGER NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS auto_revision_tasks(
        task_id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, base_revision INTEGER NOT NULL,
        baseline_row_version INTEGER NOT NULL, parent_audit_id TEXT NOT NULL,
        status TEXT NOT NULL, payload_json TEXT NOT NULL, draft_id TEXT, draft_hash TEXT,
        applied_revision INTEGER, recheck_task_id TEXT, result_json TEXT NOT NULL DEFAULT '{}',
        attempts INTEGER NOT NULL DEFAULT 0, updated_epoch REAL NOT NULL,
        UNIQUE(candidate_id, base_revision))''')
    c.execute('CREATE INDEX IF NOT EXISTS auto_revision_tasks_status ON auto_revision_tasks(status, updated_epoch)')


class AutoReviewRepository:
    @staticmethod
    def _decision_filter(clauses, values, selected):
        if not selected or selected == 'all':
            return
        if selected == 'pending_ontology_alignment':
            clauses.append("c.workflow_state='pending_ontology_alignment'")
            return
        if selected in REVIEW_BUCKETS:
            clauses.append("(SELECT " + REVIEW_BUCKET + " FROM (SELECT 1) "
                           "LEFT JOIN decisions d ON d.decision_id=c.latest_decision_id AND d.active=1)=?")
            values.append(selected)
            return
        routes = {'auto_accept_direct':'auto_accept', 'auto_accept_revised':'auto_accept', 'auto_reject':'auto_reject'}
        if selected not in routes:
            from .repository import ValidationError
            raise ValidationError('unknown review decision filter')
        clause = "EXISTS(SELECT 1 FROM decisions d WHERE d.decision_id=c.latest_decision_id AND d.active=1 AND d.final_decision=?"
        values.append(routes[selected])
        if selected.startswith('auto_accept_'):
            clause += " AND COALESCE(json_extract(d.decision_json,'$.auto_revised'),0)=" + ('1' if selected.endswith('revised') else '0')
        clauses.append(clause + ')')

    def review_bucket_counts(self, run_ids):
        counts = dict.fromkeys(('total', *REVIEW_BUCKETS), 0)
        if not run_ids:
            return counts
        with self.connect() as connection:
            for row in connection.execute(
                "SELECT " + REVIEW_BUCKET + " AS bucket, COUNT(*) AS n FROM candidates c "
                "LEFT JOIN decisions d ON d.decision_id=c.latest_decision_id AND d.active=1 "
                "WHERE c.run_id IN (" + ','.join('?' for _ in run_ids) + ") GROUP BY bucket", run_ids
            ):
                counts['total'] += row['n']
                if row['bucket']:
                    counts[row['bucket']] = row['n']
        return counts

    def commit_shadow_audit_observation(self, candidate_id, revision, audit_id, result, *, _connection=None):
        from .repository import utc_now, ConflictError
        with (self.transaction(immediate=True) if _connection is None else nullcontext(_connection)) as c:
            audit = c.execute('SELECT candidate_id,revision,mode FROM audit_runs WHERE audit_id=?', (audit_id,)).fetchone()
            if not audit or audit['mode'] != 'shadow' or audit['candidate_id'] != candidate_id or audit['revision'] != revision:
                raise ConflictError('shadow observation must bind an exact shadow audit')
            observation = {**result, 'shadow_decision': result['decision'], 'authoritative': False,
                           'proposed_reason_codes':list(result.get('reason_codes') or [])}
            c.execute('INSERT OR IGNORE INTO shadow_audit_observations VALUES(?,?,?,?,?)',
                      (audit_id, candidate_id, revision, canonical_json(observation), utc_now()))
            c.execute("UPDATE audit_runs SET status='completed',features_json=?,calibrated_probability=?,calibration_status=?,completed_at=? WHERE audit_id=? AND status='running'",
                      (canonical_json(result.get('features', {})), result.get('calibrated_probability'),
                       result.get('calibration_status', 'unavailable'), utc_now(), audit_id))
        return True

    def _enqueue_auto_revision(self, c, candidate_id, revision, audit_id, baseline_row_version, result, context):
        task_id = 'auto_revision_' + sha256_json([candidate_id, revision])[:32]
        payload = {'result': dict(result), 'context': dict(context)}
        c.execute('''INSERT OR IGNORE INTO auto_revision_tasks(task_id,candidate_id,base_revision,
            baseline_row_version,parent_audit_id,status,payload_json,updated_epoch) VALUES(?,?,?,?,?,'auto_revision_pending',?,?)''',
                  (task_id, candidate_id, revision, baseline_row_version, audit_id, canonical_json(payload), time.time()))
        task = c.execute('SELECT * FROM auto_revision_tasks WHERE task_id=?', (task_id,)).fetchone()
        if (task['parent_audit_id']!=audit_id and task['applied_revision'] is None
                and task['status'] in {'failed_escalated','aborted_human_modified','superseded_by_newer_audit'}):
            # A newly committed audit may retry a failed revision. Keep the old
            # attempt and its costs; never renew an active or applied task.
            c.execute('INSERT OR IGNORE INTO auto_revision_task_history VALUES(?,?,?,?)',
                (task_id,task['parent_audit_id'],canonical_json(dict(task)),time.time()))
            c.execute("UPDATE auto_revision_tasks SET baseline_row_version=?,parent_audit_id=?,status='auto_revision_pending',"
                "payload_json=?,draft_id=NULL,draft_hash=NULL,applied_revision=NULL,recheck_task_id=NULL,result_json='{}',attempts=0,updated_epoch=? WHERE task_id=?",
                (baseline_row_version,audit_id,canonical_json(payload),time.time(),task_id))
            task=c.execute('SELECT * FROM auto_revision_tasks WHERE task_id=?',(task_id,)).fetchone()
        if task['status'] == 'auto_revision_pending' and task['parent_audit_id'] == audit_id:
            job_id = self.enqueue_job_in_transaction(c, 'auto_revise',
                {'task_id': task_id, 'mode': 'active', 'parent_audit_id': audit_id})
            if owner := context.get('inline_revision_owner'):
                c.execute("""UPDATE jobs SET status='running',lease_owner=?,lease_token=?,lease_expires_at=?
                    WHERE job_id=? AND status='queued' AND cancel_requested=0""",
                    (owner, uuid4().hex, inline_lease_expiry(), job_id))
        return task_id

    def inline_revision_jobs(self, owner, batch_job_id=None):
        """Return owned work and reclaim unfinished handoffs when a batch resumes."""
        from .repository import utc_now
        with self.transaction(immediate=True) as c:
            if batch_job_id:
                c.execute("""UPDATE jobs SET status='running',lease_owner=?,lease_token=?,lease_expires_at=?,updated_at=?
                    WHERE job_type='auto_revise' AND status IN ('queued','paused') AND cancel_requested=0 AND EXISTS (
                        SELECT 1 FROM auto_revision_tasks t JOIN audit_runs a ON a.audit_id=t.parent_audit_id
                        WHERE t.task_id=json_extract(jobs.payload_json,'$.task_id')
                        AND t.parent_audit_id=json_extract(jobs.payload_json,'$.parent_audit_id')
                        AND t.status LIKE 'auto_revision_%'
                        AND json_extract(a.context_json,'$.job_id')=?
                        AND json_extract(a.context_json,'$.inline_revision_owner') IS NOT NULL)""",
                    (owner, uuid4().hex, inline_lease_expiry(), utc_now(), batch_job_id))
            return [dict(row) for row in c.execute("""SELECT j.job_id, j.lease_token, t.task_id,
                t.candidate_id,t.parent_audit_id FROM jobs j JOIN auto_revision_tasks t
                ON t.task_id=json_extract(j.payload_json,'$.task_id')
                AND t.parent_audit_id=json_extract(j.payload_json,'$.parent_audit_id')
                WHERE j.job_type='auto_revise' AND j.lease_owner=? AND j.status='running'
                AND j.cancel_requested=0 AND j.lease_expires_at>? AND t.status LIKE 'auto_revision_%'
                ORDER BY t.updated_epoch,t.task_id""", (owner, utc_now()))]

    def inline_revision_baselines(self, connection, batch_job_id):
        return {(row['candidate_id'], row['base_revision'], row['baseline_row_version'])
                for row in connection.execute("""SELECT t.candidate_id,t.base_revision,t.baseline_row_version
                    FROM auto_revision_tasks t JOIN audit_runs a ON a.audit_id=t.parent_audit_id
                    WHERE t.status LIKE 'auto_revision_%' AND json_extract(a.context_json,'$.job_id')=?
                    AND json_extract(a.context_json,'$.inline_revision_owner') IS NOT NULL""", (batch_job_id,))}

    def renew_inline_revision_jobs(self, owner):
        from .repository import utc_now
        with self.transaction(immediate=True) as c:
            c.execute("""UPDATE jobs SET lease_expires_at=? WHERE job_type='auto_revise'
                AND status='running' AND lease_owner=? AND lease_expires_at>? AND cancel_requested=0""",
                (inline_lease_expiry(), owner, utc_now()))

    def release_inline_revision_jobs(self, owner, *, paused=False):
        from .repository import utc_now
        with self.transaction(immediate=True) as c:
            c.execute("""UPDATE jobs SET status=?,lease_owner=NULL,lease_token=NULL,
                lease_expires_at=NULL,updated_at=? WHERE job_type='auto_revise'
                AND status='running' AND lease_owner=?""", ('paused' if paused else 'queued', utc_now(), owner))

    def auto_revision_task(self, task_id):
        from .repository import NotFoundError
        with self.connect() as c:
            row = c.execute('SELECT * FROM auto_revision_tasks WHERE task_id=?', (task_id,)).fetchone()
        if not row:
            raise NotFoundError('automatic revision task not found')
        return {**dict(row), 'payload': json.loads(row['payload_json']), 'result': json.loads(row['result_json'])}

    def _reconcile_auto_revision_application(self, c, task):
        if not task['draft_id'] or not task['draft_hash']:
            return None
        draft=c.execute("SELECT * FROM revision_drafts WHERE draft_id=? AND draft_hash=? AND status='applied'",
                        (task['draft_id'],task['draft_hash'])).fetchone()
        if not draft:
            return None
        receipt=json.loads(draft['result_json']).get('application_result') or {}
        if receipt.get('parent_task_id')!=task['task_id'] or receipt.get('new_revision')!=task['base_revision']+1:
            return None
        job=c.execute('SELECT 1 FROM jobs WHERE job_id=?',(receipt.get('reaudit_job_id'),)).fetchone()
        if not job:
            frozen=json.loads(draft['draft_json'])
            receipt['reaudit_job_id']=self.enqueue_job_in_transaction(c,'audit',{
                'run_id':frozen['before']['run_id'],'candidate_ids':[task['candidate_id']],
                'revision_draft_id':task['draft_id'],'force':False,'auto_recheck':True,'mode':'active',
                'target_revision':receipt['new_revision'],'recheck_baseline_row_version':task['baseline_row_version']+1,
                'parent_task_id':task['task_id'],'parent_audit_id':task['parent_audit_id']})
            result=json.loads(draft['result_json']);result['application_result']=receipt
            c.execute('UPDATE revision_drafts SET result_json=? WHERE draft_id=?',(canonical_json(result),task['draft_id']))
        c.execute("UPDATE auto_revision_tasks SET status='applied',applied_revision=?,recheck_task_id=?,result_json=?,updated_epoch=? WHERE task_id=?",
                  (receipt['new_revision'],receipt['reaudit_job_id'],canonical_json(receipt),time.time(),task['task_id']))
        return receipt

    def reconcile_auto_revision_application(self, task_id):
        with self.transaction(immediate=True) as c:
            task=c.execute('SELECT * FROM auto_revision_tasks WHERE task_id=?',(task_id,)).fetchone()
            return self._reconcile_auto_revision_application(c,task) if task else None

    def update_auto_revision_task(self, task_id, status, *, draft_id=None, draft_hash=None, result=None,parent_audit_id=None):
        with self.transaction(immediate=True) as c:
            if parent_audit_id is not None:
                parent=c.execute('SELECT parent_audit_id FROM auto_revision_tasks WHERE task_id=?',(task_id,)).fetchone()
                if not parent or parent[0]!=parent_audit_id:
                    from .repository import ConflictError
                    raise ConflictError('automatic revision task was superseded by a newer audit')
            c.execute("""UPDATE auto_revision_tasks SET status=?,draft_id=COALESCE(?,draft_id),
                draft_hash=COALESCE(?,draft_hash),result_json=?,updated_epoch=? WHERE task_id=? AND status NOT IN
                ('applied','failed_escalated','superseded_by_newer_audit','aborted_human_modified')""",
                      (status, draft_id, draft_hash, canonical_json(result or {}), time.time(), task_id))

    def _escalate_auto_review(self, candidate_id, revision, expected, audit_id, reasons, detail, *, task_id=None):
        from .repository import utc_now
        with self.transaction(immediate=True) as c:
            current = c.execute('SELECT * FROM candidates WHERE candidate_id=?', (candidate_id,)).fetchone()
            audit = c.execute('SELECT rowid,* FROM audit_runs WHERE audit_id=?', (audit_id,)).fetchone()
            if (not current or not audit or audit['mode'] != 'active'
                    or audit['candidate_id']!=candidate_id or audit['revision']!=revision):
                return {'status': 'not_authoritative'}
            newer = c.execute("SELECT 1 FROM audit_runs WHERE candidate_id=? AND revision=? AND mode='active' AND rowid>? LIMIT 1",
                              (candidate_id, revision, audit['rowid'])).fetchone()
            valid = (current['current_revision'] == revision and current['row_version'] == expected
                     and current['human_status'] == 'pending' and not newer)
            if task_id:
                task = c.execute('SELECT * FROM auto_revision_tasks WHERE task_id=?', (task_id,)).fetchone()
                if (not task or task['candidate_id']!=candidate_id or task['base_revision']!=revision
                        or task['parent_audit_id']!=audit_id or task['baseline_row_version']!=expected):
                    return {'status':'frozen_baseline_mismatch'}
                if task is not None and task['applied_revision'] is not None:
                    return {'status': 'applied', 'new_revision': task['applied_revision'], 'reaudit_job_id': task['recheck_task_id']}
                valid = valid and task is not None and task['status'] not in {
                    'applied', 'failed_escalated', 'aborted_human_modified', 'superseded_by_newer_audit'}
            elif json.loads(audit['context_json']).get('started_row_version')!=expected:
                return {'status':'frozen_baseline_mismatch'}
            if not valid:
                state = 'superseded_by_newer_audit' if newer else 'aborted_human_modified'
                if task_id:
                    c.execute("UPDATE auto_revision_tasks SET status=?,updated_epoch=? WHERE task_id=? AND applied_revision IS NULL AND status!='failed_escalated'",
                              (state, time.time(), task_id))
                return {'status': state}
            old = c.execute('SELECT * FROM decisions WHERE candidate_id=? AND active=1 ORDER BY decision_version DESC LIMIT 1', (candidate_id,)).fetchone()
            version = c.execute('SELECT COALESCE(MAX(decision_version),0)+1 FROM decisions WHERE candidate_id=?', (candidate_id,)).fetchone()[0]
            decision_id = 'decision_' + uuid4().hex
            result = {'candidate_id': candidate_id, 'revision': revision, 'audit_id': audit_id,
                      'decision_id': decision_id, 'decision_version': version, 'decision': 'manual_review',
                      'workflow_state': 'manual_review', 'reason_codes': list(reasons),
                      'decision_source': 'auto_revise_escalation' if task_id else 'recheck_failure_escalation',
                      'parent_audit_id': audit_id, 'failure_detail': detail}
            c.execute('UPDATE decisions SET active=0 WHERE candidate_id=? AND active=1', (candidate_id,))
            c.execute('''INSERT INTO decisions(decision_id,candidate_id,revision,audit_id,decision_version,
                route,final_decision,reason_codes_json,decision_json,supersedes_decision_id,created_at)
                VALUES(?,?,?,?,?,'manual_review','manual_review',?,?,?,?)''',
                      (decision_id, candidate_id, revision, audit_id, version, canonical_json(list(reasons)),
                       canonical_json(result), old['decision_id'] if old else None, utc_now()))
            c.execute("UPDATE candidates SET latest_decision_id=?,workflow_state='manual_review',row_version=row_version+1,updated_at=? WHERE candidate_id=?",
                      (decision_id, utc_now(), candidate_id))
            if self.has_graph_history(c,candidate_id):
                self.mark_graph_dirty(c,candidate_id,'auto_review_failure_escalation')
            if task_id:
                c.execute("UPDATE auto_revision_tasks SET status='failed_escalated',result_json=?,updated_epoch=? WHERE task_id=?",
                          (canonical_json(result), time.time(), task_id))
            c.execute("UPDATE audit_runs SET status=CASE WHEN status='running' THEN 'failed' ELSE status END WHERE audit_id=?", (audit_id,))
        return {'status': 'failed_escalated', 'decision': result}

    def escalate_failed_revision_to_manual_review(self, candidate_id, base_revision, frozen_expected_row_version,
                                                  task_id, reason_codes, failure_detail=None):
        task = self.auto_revision_task(task_id)
        return self._escalate_auto_review(candidate_id, base_revision, frozen_expected_row_version,
            task['parent_audit_id'], reason_codes, failure_detail, task_id=task_id)

    def escalate_failed_recheck_to_manual_review(self, candidate_id, target_revision, frozen_expected_row_version,
                                                 recheck_audit_id, reason_codes, failure_detail=None):
        return self._escalate_auto_review(candidate_id, target_revision, frozen_expected_row_version,
                                         recheck_audit_id, reason_codes, failure_detail)
