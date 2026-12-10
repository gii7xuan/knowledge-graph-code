"""Isolated provider request process. Input is an anonymous pipe, output is fenced SQLite."""
import json
import sys
import time
import os
from collections import OrderedDict
from .repository import ReviewRepository
from .llm_clients import OpenAICompatibleClient


def execute(descriptor, clients=None):
    repository=ReviewRepository(descriptor['database'])
    attempt=repository.request_attempt(descriptor['attempt_id'])
    client_key=json.dumps(descriptor['client'],sort_keys=True)
    reused=clients is not None and client_key in clients
    client=clients.pop(client_key) if reused else OpenAICompatibleClient(**descriptor['client'])
    if clients is not None:
        clients[client_key]=client
        while len(clients)>16:
            _,old=clients.popitem(last=False)
            close=getattr(getattr(old,'_client',None),'close',None)
            if close:close()
    voter={**descriptor['voter'],'client':client,
           'max_output_tokens':descriptor['max_output_tokens']}
    voter['client'].client_request_id=descriptor['attempt_id']
    proposal,feedback=attempt['metadata']['proposal'],attempt['metadata'].get('feedback')
    if attempt['state'] not in {'running','unknown'}: return
    provider_started_at=time.time()
    try:
        if provider_started_at>=attempt['deadline_at']:
            vote={**attempt['metadata']['binding'],'response_status':'api_error','error_code':'REQUEST_NOT_SENT',
                  'error':'deadline reached before provider dispatch','retryable':True,'not_sent':True,'actual_calls':0}
        elif repository.service_pause(attempt['metadata']['service_key']):
            vote={**attempt['metadata']['binding'],'response_status':'api_error','error_code':'SERVICE_PAUSED',
                  'error':'model service paused before dispatch','pause_job':True,'retryable':False,
                  'not_sent':True,'actual_calls':0}
        elif descriptor['task_type']=='auto_review_model_task':
            from .auto_revision import judge_auto_once
            vote=judge_auto_once(voter,proposal,feedback)
        elif descriptor['task_type']=='triple_review':
            from .validators import _judge_validator_once
            vote=_judge_validator_once(voter,proposal,feedback)
        elif descriptor['task_type']=='ontology_review':
            from ontology_review.validators import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='ontology_competency_review':
            from ontology_review.semantic_competency import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='ontology_vote_clarification':
            from ontology_review.clarification import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='candidate_revision_review':
            from .revision_service import judge_revision_once
            vote=judge_revision_once(voter,proposal,feedback)
        elif descriptor['task_type'] in {'candidate_dispute_review','candidate_dispute_repair'}:
            from .dispute_review import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='planner_action':
            from .planner_requests import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='candidate_batch_review_v1':
            from .batch_protocol import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='candidate_semantic_recheck_v1':
            from .semantic_recheck import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='ontology_coverage_assessment_v1':
            from .ontology_coverage import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='ontology_definition_audit_v1':
            from ontology_review.definition_audit import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='synthetic_channel_probe_v1':
            from .channel_probe import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='source_candidate_extraction_v1':
            from extract_triplets.audited_requests import judge_once
            vote=judge_once(voter,proposal,feedback)
        elif descriptor['task_type']=='source_candidate_extraction_v2':
            from extract_triplets.streaming_extraction import judge_once
            voter['on_stream_progress']=lambda response:repository.record_extraction_progress(
                descriptor['attempt_id'],descriptor['owner'],response)
            vote=judge_once(voter,proposal,feedback)
        else:
            raise ValueError('unknown frozen request task_type')
    except Exception as exc:
        from .execution import api_error_fields
        vote={**attempt['metadata']['binding'],'response_status':'api_error','error':str(exc),**api_error_fields(exc)}
    vote.update(provider_started_at=provider_started_at,
                queue_time_ms=int((provider_started_at-attempt['started_at'])*1000))
    vote['client_request_id']=descriptor['attempt_id']
    vote.setdefault('transport_metrics',{})
    if vote['transport_metrics'] is None:vote['transport_metrics']={}
    vote['transport_metrics']['client_request_id']=descriptor['attempt_id']
    if clients is not None:
        vote['transport_metrics'].update(request_worker_pid=os.getpid(),http_client_reused=reused,
                                         request_execution_mode='persistent_pool_v1')
    if vote.get('pause_job'):
        repository.pause_model_service(attempt['metadata']['service_key'],vote)
    repository.finish_request_attempt(descriptor['attempt_id'],descriptor['owner'],vote,
                                      late=time.time()>attempt['deadline_at'])


def main():
    if '--persistent' not in sys.argv:
        execute(json.loads(sys.stdin.buffer.read().decode('utf-8')))
        return
    clients=OrderedDict()
    try:
        for line in sys.stdin.buffer:
            descriptor=json.loads(line.decode('utf-8'))
            execute(descriptor,clients)
            # A worker is reusable only after settlement has returned. The
            # supervisor discards this worker if it crashes or misses deadline.
            print(json.dumps({'attempt_id':descriptor['attempt_id']}),flush=True)
    finally:
        for client in clients.values():
            close=getattr(getattr(client,'_client',None),'close',None)
            if close:close()


if __name__=='__main__': main()
