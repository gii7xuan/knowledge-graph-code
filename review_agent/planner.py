"""One real JSON-model action per step; observations are supplied by the runtime."""

import queue
import threading
import time

from .agent_state import AgentStopped
from .execution import api_error_fields
from .planner_contracts import SYSTEM_PROMPT, ActionError, validate_action
from .validators import _parse_content
from .contracts import sha256_json


def bounded_json(client, payload, timeout, *, should_stop=None, max_tokens=1024, system_prompt=SYSTEM_PROMPT):
    output = queue.Queue(maxsize=1)

    def invoke():
        try:
            output.put((client.complete_json(payload, system_prompt=system_prompt, max_tokens=max_tokens), None))
        except Exception as exc:
            output.put((None, exc))

    began = time.monotonic()
    threading.Thread(target=invoke, name="bounded-planner-request", daemon=True).start()
    while time.monotonic() - began < timeout:
        if should_stop and should_stop():
            raise AgentStopped("cancelled_or_revision_changed")
        try:
            item = output.get(timeout=min(.05, max(.001, timeout - (time.monotonic() - began))))
            if time.monotonic() - began < timeout:
                return item
        except queue.Empty:
            pass
    return None, TimeoutError("planner request exceeded hard deadline")


class LLMPlanner:
    def __init__(self, client, *, max_retries=1, max_output_tokens=1024, system_prompt=SYSTEM_PROMPT, action_validator=validate_action,
                 repository=None, request_settings=None):
        self.client, self.max_retries = client, min(1, max(0, int(max_retries)))
        self.max_output_tokens = int(max_output_tokens)
        self.system_prompt, self.action_validator = system_prompt, action_validator
        self.repository, self.request_settings = repository, dict(request_settings or {})

    def next_action(self, state, budget, tools, *, should_stop=None, reserve_validation_calls=0, on_request=None):
        attempts, feedback = [], None
        for _ in range(self.max_retries + 1):
            if budget.remaining_calls() <= reserve_validation_calls or not budget.reserve_calls(1):
                break
            try:
                payload = state.planner_input(budget, tools)
            except Exception:
                budget.refund_calls(1)  # No provider request has been prepared.
                raise
            if feedback:
                payload["correction_feedback"] = feedback
                payload['output_instruction']='仅返回一个简短 JSON 工具动作；不要输出分析过程、说明段落或 Markdown。'
            if self.repository is not None:
                from .planner_requests import proposal_for, request, current_action
                voter = {**self.request_settings, 'id': 'planner', 'client': self.client,
                    'model_id': self.client.model_id, 'model_family': self.client.model_family,
                    'max_output_tokens': self.max_output_tokens, 'request_channel': 'planner'}
                voter['case_ids']=list(getattr(budget,'case_ids',[]))
                try:
                    proposal = proposal_for(state, payload, tools, system_prompt=self.system_prompt,voter=voter)
                except Exception:
                    budget.refund_calls(1)  # Local contract construction, not a paid/unknown request.
                    raise
                if on_request:on_request(payload, attempts, request_proposal=proposal)
                wait = min(float(budget.config.get('planner_timeout_seconds',
                    budget.config.get('per_call_timeout_seconds', 45))), budget.remaining_seconds())
                receipt = request(self.repository, voter, proposal, wait)
                attempt = {k: v for k, v in receipt.items() if k != 'attempts'}
                attempt.update(attempt_no=len(attempts)+1, input_state=payload)
                if receipt.get('actual_calls') == 0:
                    budget.refund_calls(1)
                budget.tokens(attempt)
                attempts.append(attempt)
                if should_stop and should_stop():
                    raise AgentStopped('cancelled_or_revision_changed')
                action, action_error = current_action(receipt, proposal, state, self.action_validator)
                if action is not None:
                    return {'action': action, 'status': 'ok', 'attempts': attempts,
                            'request_proposal': proposal}
                if isinstance(action_error,dict):
                    return {'action':None,'status':'policy_rejected','policy_feedback':action_error,
                        'attempts':attempts,'error':action_error['error'],'request_proposal':proposal}
                attempt['error'] = action_error
                # State drift and unknown outcomes never become a new format request.
                if receipt.get('response_status') != 'invalid_action' or action_error == 'stale_planner_state':
                    break
                compact=proposal.get('version') in {'planner_choice_v1','planner_choice_v2'}
                feedback = {'error': action_error, 'previous_attempt_id': receipt.get('attempt_id'),
                    'instruction': ('Return one legal choice_id and parameters for the same unresolved task; preserve uncertainty.'
                        if compact else 'Return one legal action for the same unresolved task; preserve uncertainty.'),
                    'output_schema': proposal['payload'].get('output_schema') if compact else payload.get('output_schema')}
                continue
            if on_request:
                on_request(payload, attempts)
            began = time.monotonic()
            response, error = bounded_json(self.client, payload,
                min(float(budget.config.get('planner_timeout_seconds',budget.config.get("per_call_timeout_seconds", 45))), budget.remaining_seconds()),
                should_stop=should_stop, max_tokens=self.max_output_tokens, system_prompt=self.system_prompt)
            attempt = {"attempt_no": len(attempts) + 1,
                       "latency_ms": int((time.monotonic() - began) * 1000),
                       "input_state": payload, "input_hash": sha256_json(payload)}
            action = None
            if response is not None:
                attempt.update(input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                    raw_response=response.content,returned_model_id=getattr(response,'returned_model_id',None),
                    response_id=getattr(response,'response_id',None),
                    finish_reason=getattr(response,'finish_reason',None),reasoning_tokens=getattr(response,'reasoning_tokens',None))
                try:
                    if getattr(response,'finish_reason',None) in {'length','max_tokens'}:
                        raise ValueError('planner output truncated at token limit')
                    action = self.action_validator(_parse_content(response.content))
                    attempt["response_status"] = "ok"
                except (ValueError, TypeError) as exc:
                    attempt.update(response_status="invalid_action", error=str(exc))
                    if hasattr(exc,'feedback'):
                        budget.tokens(attempt);attempts.append(attempt)
                        return {'action':None,'status':'policy_rejected','policy_feedback':exc.feedback,
                            'attempts':attempts,'error':str(exc)}
            else:
                timed_out = isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower()
                attempt.update(response_status="timeout" if timed_out else "api_error",
                               error=str(error), **api_error_fields(error))
                if timed_out:
                    attempt.update(retryable=False, outcome_unknown=True)
            budget.tokens(attempt)
            attempts.append(attempt)
            if action is not None:
                return {"action": action, "status": "ok", "attempts": attempts}
            feedback = {"error": attempt.get("error"),
                "instruction": "严格按 output_schema 返回四个顶层键，仅选 available_tools；证据 ID 逐字选择 valid_evidence_ids，不得编造观察。",
                "valid_evidence_ids":payload.get('valid_evidence_ids',[]),
                'output_schema':payload.get('output_schema'),
                "blocked_tools":payload.get('blocked_tools',{}),"required_obligations":payload.get('required_obligations',[])}
            # Only a completed malformed action gets one format retry. Unknown
            # transport outcomes are never resubmitted as a format repair.
            if attempt.get("response_status") != 'invalid_action':
                break
        return {"action": None, "status": "failed", "attempts": attempts,
                "error": attempts[-1].get("error") if attempts else "planner call budget exhausted"}
