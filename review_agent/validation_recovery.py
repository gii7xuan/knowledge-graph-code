"""Recover technical failures selected by the server, preserving every valid vote."""
import copy
from .validators import judge_independently, model_request_count


def recovery_plan(state, repository, *, allow_permanent_failure=False):
    validation=state.current_validation()
    if not validation: return {'recoverable_voter_ids':[], 'unknown_voter_ids':[]}
    votes={v['voter_id']:v for v in validation['votes']}
    recoverable,unknown=[],[]
    blocked=[]
    targeted=state.context.get('response_contract_version')in {'validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'}
    policy=state.context.get('correction_policy') or {}
    if targeted and not policy:
        # Checkpoint context may omit a policy that is still frozen in the round.
        # Never invent permissions for an already frozen review.
        audit=repository.get_audit(state.candidate['candidate_id'],state.audit_id)
        proposal=next((p for p in audit['rounds'] if p['round_id']==validation['round_id']),{})
        policy=proposal.get('correction_policy') or {}
    for member in state.context.get('committee_members',[]):
        vote=votes.get(member['id'])
        if vote and vote.get('response_status')=='ok': continue
        entry=repository.validation_request(vote['request_key']) if vote and vote.get('request_key') else None
        if (vote and vote.get('error_code')=='PERMANENT_API_ERROR' and not allow_permanent_failure
                and not (entry and entry['status']=='completed')):
            continue
        if entry and entry['status'] in {'running','unknown'}:
            unknown.append(member['id'])
        elif vote and vote.get('outcome_unknown') and not (entry and entry['status']=='completed'):
            unknown.append(member['id'])
        else:
            if targeted and not (entry and entry['status']=='completed'):
                reason=vote.get('correction_stop_reason') if vote and vote.get('correction_terminal') else None
                if not reason and vote and vote.get('response_status') in {'invalid_contract','invalid_json','invalid_reference'}:
                    from .correction_repository import allowance
                    reason=allowance(repository,vote.get('request_key'),state.candidate,policy) if policy else 'frozen correction policy unavailable'
                if reason:
                    blocked.append({'voter_id':member['id'],'reason':reason});continue
            recoverable.append(member['id'])
    return {'recoverable_voter_ids':recoverable,'unknown_voter_ids':unknown,
            'valid_votes_immutable':True,'selection_by':'server_frozen_roster',
            **({'blocked_voters':blocked} if targeted else {})}


def recover_validation(runtime):
    state,budget=runtime.state,runtime.budget
    plan=recovery_plan(state,runtime.repository)
    if not plan['recoverable_voter_ids']:
        return {'status':'waiting_request_reconciliation','recovery':plan,'model_calls':0}
    validation=state.current_validation()
    proposal=next(p for p in runtime.repository.get_audit(state.candidate['candidate_id'],state.audit_id)['rounds']
                  if p['round_id']==validation['round_id'])
    previous={v['voter_id']:v for v in validation['votes']}
    voters=[]
    for voter in runtime.orchestrator.validators:
        if voter['id'] not in plan['recoverable_voter_ids']:continue
        current=dict(voter)  # Keep the live client; isolate generation changes.
        if previous.get(voter['id'],{}).get('response_status')=='output_incomplete':
            tokens=int(current.get('max_output_tokens',4096))
            frozen=next((g.get('max_output_tokens') for g in proposal.get('validator_generation',[])
                         if g.get('voter_id')==voter['id']),None)
            if frozen is not None:tokens=max(tokens,int(frozen))
            cap=int(budget.config.get('validation_recovery_max_output_tokens',16384))
            current['max_output_tokens']=max(tokens,min(tokens*2,cap))
        voters.append(current)
    count=len(voters)
    retries=min(max(0,int(budget.config.get('max_retries_per_request',1))),
                max(0,(budget.remaining_calls()-count)//max(1,count)))
    reserved=count*(1+retries)
    if not budget.reserve_calls(reserved):
        return {'status':'budget_exhausted','error':'no remaining call budget for failed seats'}
    runtime.checkpoint('recovering_validation')
    votes=judge_independently(voters,proposal,max_retries=retries,
        per_call_timeout_seconds=float(budget.config.get('per_call_timeout_seconds',120)),
        repository=runtime.repository,deadline_epoch=budget.deadline_epoch)
    budget.refund_calls(reserved-sum(model_request_count(v) for v in votes))
    merged={v['voter_id']:copy.deepcopy(v) for v in validation['votes']}
    for vote in votes:
        for attempt in vote.get('attempts') or [vote]: budget.tokens(attempt)
        runtime.repository.record_recovered_vote(state.audit_id,proposal,vote)
        merged[vote['voter_id']]=vote
    return runtime.tools.accept_validation(proposal,list(merged.values()),state.validation_key())
