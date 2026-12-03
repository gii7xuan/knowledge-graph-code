"""Explicit operator controls, checked by disposable workers before new work.

Controls are scoped to one exact batch execution and run. They are never read
from source documents or model output and do not change frozen reviews.
"""
import json
import time


def control_path(repository):
    return repository.database_path.with_suffix('.run_control.json')


def requested_drain(repository,payload):
    path=control_path(repository)
    if not path.exists():return None
    controls=json.loads(path.read_text(encoding='utf-8-sig'))
    if controls.get('version')!='review_run_control_v1':return None
    entry=(controls.get('executions') or {}).get(payload['execution_id'])
    if (not entry or entry.get('run_id')!=payload['run_id'] or entry.get('action')!='drain_for_mode_switch'
            or entry.get('source_mode')!=payload['config'].get('mode')):
        return None
    return entry


def in_flight(repository,execution_id):
    with repository.connect() as connection:
        audits=connection.execute("SELECT COUNT(*) FROM audit_runs WHERE status='running' "
            "AND json_extract(context_json,'$.execution_id')=?",(execution_id,)).fetchone()[0]
        requests=connection.execute("SELECT COUNT(*) FROM request_attempts r JOIN audit_runs a ON "
            "a.audit_id=json_extract(r.metadata_json,'$.binding.audit_id') WHERE r.state='running' "
            "AND json_extract(a.context_json,'$.execution_id')=?",(execution_id,)).fetchone()[0]
    return audits,requests


def drain_before_new_candidate(repository,payload,*,quiet_seconds=3,poll_seconds=.2):
    control=requested_drain(repository,payload)
    if control is None:return None
    quiet_since=None
    while True:
        audits,requests=in_flight(repository,payload['execution_id'])
        if audits==0 and requests==0:
            if quiet_since is None:quiet_since=time.monotonic()
            if time.monotonic()-quiet_since>=quiet_seconds:
                return {'status':'paused','reason_code':'OPERATOR_MODE_SWITCH_DRAINED',
                    'target_mode':control['target_mode'],'control_id':control['control_id'],
                    'in_flight_audits':0,'in_flight_requests':0}
        else:quiet_since=None
        if time.time()>=payload['deadline_epoch']:
            raise TimeoutError('mode-switch drain deadline reached; in-flight requests remain fenced')
        time.sleep(poll_seconds)
