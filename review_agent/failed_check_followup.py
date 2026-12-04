"""Deterministic follow-up asks only unresolved claim questions, never a new ballot."""
import time
from copy import deepcopy
from .contracts import sha256_json

class FollowupBudget:
    def __init__(self,budget,config):
        self.budget=budget
        self.config={**config,'focused_review_retries':0}
        self.deadline_epoch=budget.shared.deadline_epoch
        self.case_ids=budget.shared.case_ids
    def remaining_calls(self):return min(self.budget.max_llm_calls-self.budget.llm_calls,self.budget.shared.remaining_calls())
    def remaining_seconds(self):return min(self.budget.shared.remaining_seconds(),max(0.,self.deadline_epoch-time.time()))
    def reserve_calls(self,n):return self.budget.allow_llm(n)
    def refund_calls(self,n):return self.budget.refund_llm(n)
    def tokens(self,attempt):return self.budget.shared.tokens(attempt)

def run(owner,lifecycle,proposal,votes,bundle,budget,config,*,only_checks=None):
    from .disputes import build_report
    from .dispute_review import review
    from .resolution_state import VERSION,resolve_review_state,update_issue_ledger
    from .focused_delivery import VERSION as delivery_version
    # Preserve every old material item. If the evidence budget dropped one, stop.
    old={e['evidence_id'] for e in proposal['evidence_bundle']['items']}
    if not old<={e['evidence_id'] for e in bundle['items']}:return []
    report=build_report(proposal,votes)
    adapted=FollowupBudget(budget,{**config,'focused_delivery_version':delivery_version,
        'max_focused_repairs_per_seat':1,'focused_review_max_output_tokens':2048})
    results=[]
    for dispute in report['disputes']:
        if only_checks is not None and dispute['check'] not in only_checks:continue
        if dispute['status'] not in {'open','human_review'}:continue
        if adapted.remaining_calls()<len(owner.validators) or adapted.remaining_seconds()<=0:break
        result=review(owner.repository,proposal,dispute,bundle,owner.validators,owner.committee,adapted,
            ontology_context=proposal.get('ontology_context'),
            mapping_ready=(proposal.get('mapping_preflight') or {}).get('judgment_ready',False),
            resolution_policy=VERSION)
        results.append(result)
    if results:
        lifecycle.bundle=deepcopy(bundle)
        lifecycle.context.update(resolution_snapshots_enabled=True,
            focused_review_results=results,resolution_bundle=deepcopy(bundle),
            failed_check_followup={'version':'failed_checks_only_v1','original_votes_hash':sha256_json(votes),
                                   'whole_candidate_ballots_repeated':False})
        snapshot=resolve_review_state(proposal,votes,results,lifecycle.issues,owner.committee,bundle=bundle)
        update_issue_ledger(lifecycle,proposal,votes,owner.committee,snapshot)
    return results
