"""Fixed-committee, evidence-aware vote aggregation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from .contracts import ConsensusResult, ResponseStatus, ValidatorVerdict


@dataclass(frozen=True)
class Committee:
    voter_ids: List[str]
    required_votes: int = 3
    minimum_distinct_families: int = 3
    version: str = "committee_v1"
    weighting_policy: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        if self.weighting_policy is not None:
            from .vote_weighting import normalize_policy
            object.__setattr__(self, 'weighting_policy', normalize_policy(dict(self.weighting_policy), len(self.voter_ids)))
            if self.weighting_policy and self.weighting_policy.get('seat_weights') and set(self.weighting_policy['seat_weights'])!=set(self.voter_ids):
                raise ValueError('explicit seat weights differ from frozen committee voter IDs')
        if len(set(self.voter_ids)) != len(self.voter_ids):
            raise ValueError("committee voter ids must be unique")
        if self.required_votes < 1 or self.required_votes > len(self.voter_ids):
            raise ValueError("required_votes must be within committee size")
        if self.minimum_distinct_families < 1 or self.minimum_distinct_families > len(self.voter_ids):
            raise ValueError("minimum_distinct_families must be within committee size")


def aggregate_votes(
    votes: Iterable[Mapping[str, Any]],
    committee: Committee,
    *,
    proposal_digest: Optional[str] = None,
    unresolved_counterevidence: bool = False,
    unresolved_support_conflict: bool = False,
    proposal: Optional[Mapping[str, Any]] = None,
    admission_blocked: bool = False,
) -> Dict[str, Any]:
    """Count at most one contract-valid vote for every frozen voter slot."""
    votes = list(votes)
    if proposal and proposal.get("committee_policy_hash"):
        from .contracts import sha256_json
        from .vote_weighting import committee_policy
        policy = committee_policy(committee)
        if sha256_json(policy) != proposal["committee_policy_hash"]:
            raise ValueError("current committee thresholds differ from frozen proposal")
    accepted_voters = set(committee.voter_ids)
    unique: Dict[str, Mapping[str, Any]] = {}
    open_schema = bool(proposal and proposal.get("ontology_check", {}).get("mode") == "disabled")
    duplicate_attempts = 0
    invalid_attempts = 0
    for vote in votes:
        voter_id = str(vote.get("voter_id") or "")
        if voter_id not in accepted_voters:
            invalid_attempts += 1
            continue
        if voter_id in unique:
            duplicate_attempts += 1
            continue
        if proposal_digest and vote.get("proposal_digest") != proposal_digest:
            invalid_attempts += 1
            continue
        if proposal is not None:
            from .response_contract import CONTRACT_VERSION
            candidate = proposal["candidate"]
            expected = {"task_type": "triple_review", "task_id": candidate["candidate_id"],
                        "source_snapshot_hash": candidate.get("source_snapshot_id"),
                        "object_revision": candidate["revision"], "audit_id": proposal["audit_id"],
                        "round_id": proposal["round_id"], "response_contract_version": proposal.get('response_contract_version',CONTRACT_VERSION),
                        "evidence_hash": proposal["evidence_bundle"]["evidence_hash"],
                        **{key: proposal.get(key) for key in ("source_index_hash", "document_version", "ontology_version",
                                "ontology_release_id", "profile_hash", "committee_version", "committee_policy_hash", "prompt_version")}}
            if proposal.get('response_contract_version')in {'validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'}:
                expected.update({k:proposal.get(k) for k in ('correction_policy_version','correction_policy_hash')})
            if proposal.get('response_contract_version')in {'validator_response_v6_3','validator_response_v7','validator_response_v8'}:
                expected.update({k:proposal.get(k) for k in ('ontology_context_hash','ontology_context_policy_hash')})
            if any(vote.get(key) != value for key, value in expected.items()):
                invalid_attempts += 1
                continue
            member = next((m for m in proposal.get("committee_members", []) if m["id"] == voter_id), None)
            if member and (vote.get("model_id") != member.get("model_id") or vote.get("model_family") != member.get("model_family")
                    or vote.get("model_identity") != str(member.get("model_identity") or member.get("model_id") or "").casefold()):
                invalid_attempts += 1
                continue
            if vote.get("response_status") == "ok":
                from .response_contract import RESPONSE_SCHEMA, validate_response
                from evidence.verification import verify_vote_references
                from .validator_contracts import validate_vote,proposal_errors
                if (validate_vote(vote,proposal.get('response_contract_version')) or proposal_errors(vote,proposal)
                        or verify_vote_references(vote, proposal["evidence_bundle"]["items"]).get("response_status") != "ok"):
                    invalid_attempts += 1
                    continue
        unique[voter_id] = vote

    counts = {"valid": 0, "invalid": 0, "uncertain": 0, "error": 0, "missing": 0}
    counted_votes = []
    families: Set[str] = set()
    verdict_families: Dict[str, Set[str]] = {"valid": set(), "invalid": set(), "uncertain": set()}
    material_counter_ids: Set[str] = set()
    material_support_ids: Set[str] = set()
    seen_models: Set[str] = set()
    duplicate_model_votes = 0
    for voter_id in committee.voter_ids:
        vote = unique.get(voter_id)
        if vote is None:
            counts["missing"] += 1
            continue
        if vote.get("response_status") != ResponseStatus.OK.value:
            counts["error"] += 1
            continue
        model_identity = str(vote.get("model_identity") or vote.get("model_id") or "").strip().casefold()
        reported = str(vote.get("returned_model_id") or "").strip().casefold()
        identities = {value for value in (model_identity, reported) if value}
        if identities & seen_models:
            counts["error"] += 1
            duplicate_model_votes += 1
            continue
        seen_models.update(identities)
        verdict = vote.get("verdict")
        if verdict not in {item.value for item in ValidatorVerdict}:
            counts["error"] += 1
            continue
        counts[verdict] += 1
        counted_votes.append(vote)
        family = str(vote.get("model_family") or "").strip()
        if family:
            families.add(family)
            verdict_families[verdict].add(family)
        if proposal and proposal.get('response_contract_version') in {'validator_response_v6','validator_response_v6_1','validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'}:
            material_counter_ids.update(vote.get('counter_evidence_ids') or [])
            if vote.get('source_support')=='supported': material_support_ids.update(vote.get('supporting_evidence_ids') or [])
        elif verdict == ValidatorVerdict.INVALID.value:
            material_counter_ids.update(vote.get("counter_evidence_ids") or [])
        if verdict == ValidatorVerdict.VALID.value:
            material_support_ids.update(vote.get("supporting_evidence_ids") or [])

    # A verified minority conflict is retained even when the caller omitted a flag.
    unresolved_counterevidence = bool(unresolved_counterevidence or (
        counts["valid"] > 0 and material_counter_ids
    ))
    unresolved_support_conflict = bool(unresolved_support_conflict or (
        counts["invalid"] > 0 and material_support_ids and material_counter_ids
    ))
    valid_diversity_ready = len(verdict_families["valid"]) >= committee.minimum_distinct_families
    invalid_diversity_ready = len(verdict_families["invalid"]) >= committee.minimum_distinct_families
    diversity_ready = len(families) >= committee.minimum_distinct_families
    if counts["valid"] >= committee.required_votes and valid_diversity_ready and not unresolved_counterevidence:
        result = ConsensusResult.ACCEPT.value
    elif counts["invalid"] >= committee.required_votes and invalid_diversity_ready and not unresolved_support_conflict:
        result = ConsensusResult.REJECT.value
    else:
        result = ConsensusResult.UNRESOLVED.value

    result_payload = {
        "committee_size": len(committee.voter_ids),
        "required_votes": committee.required_votes,
        "valid_votes": counts["valid"],
        "invalid_votes": counts["invalid"],
        "uncertain_votes": counts["uncertain"],
        "error_votes": counts["error"],
        "missing_votes": counts["missing"],
        "duplicate_attempts": duplicate_attempts,
        "duplicate_model_votes": duplicate_model_votes,
        "invalid_attempts": invalid_attempts,
        "distinct_family_count": len(families),
        "valid_distinct_family_count": len(verdict_families["valid"]),
        "invalid_distinct_family_count": len(verdict_families["invalid"]),
        "diversity_ready": diversity_ready,
        "result": result,
        "unresolved_counterevidence": bool(unresolved_counterevidence),
        "unresolved_support_conflict": bool(unresolved_support_conflict),
        "counter_evidence_ids": sorted(material_counter_ids),
        "supporting_evidence_ids": sorted(material_support_ids),
    }
    from .tiered_routing import completion_signals
    if proposal and (proposal.get('admission_policy') or {}).get('tiered_routing'):
        from .revision_patch import expression_diagnostics
        if not expression_diagnostics(proposal['candidate'])['expression_complete']:
            result_payload['repairable_reason_codes'] = ['QUALIFIER_INCOMPLETE']
        preparation = proposal.get('mapping_preflight') or {}
        result_payload['repairable_reason_codes'] = sorted(set(result_payload.get('repairable_reason_codes', []))
            | set(preparation.get('repairable_reason_codes', [])))
    result_payload.update(completion_signals(result_payload, counted_votes,
        required_votes=committee.required_votes, minimum_families=committee.minimum_distinct_families))
    if proposal is not None:
        source_votes, contradiction_votes, source_families, contradiction_families = [], [], set(), set()
        triple = proposal["candidate"].get("triple", {})
        expression_complete = (proposal["candidate"].get("contract_version") != "extraction_candidate_v4" or
            (triple.get("qualifiers", {}).get("polarity") in {"positive", "negative"}
             and not any(value == "unknown" for value in triple.get("qualifier_status", {}).values())))
        from evidence.units import can_support
        is_v5 = proposal.get('response_contract_version')in {'validator_response_v5','validator_response_v5_1','validator_response_v5_2','validator_response_v6','validator_response_v6_1','validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'}
        evidence_ids = {item["evidence_id"] for item in proposal["evidence_bundle"]["items"]
                        if item.get("anchor_valid") is True and (not is_v5 or can_support(item))}
        used_models = set()
        eligible = []
        for voter_id in committee.voter_ids:
            vote = unique.get(voter_id)
            if not vote or vote.get("response_status") != "ok": continue
            identity = str(vote.get("model_identity") or vote.get("model_id") or "").strip().casefold()
            reported = str(vote.get("returned_model_id") or "").strip().casefold()
            identities = {value for value in (identity, reported) if value}
            if not identity or identities & used_models: continue
            used_models.update(identities)
            eligible.append(vote)
            checks = {c["check"]: c for c in vote.get("checks", [])}
            cited = set(vote.get("supporting_evidence_ids") or [])
            from .response_contract_v5 import SOURCE_CHECKS
            required_checks = SOURCE_CHECKS if is_v5 else ('triple_support','qualifiers','relation_direction')
            source_ready = all(checks.get(name, {}).get("status") in {"pass", "not_applicable"}
                and bool(set(checks.get(name, {}).get("evidence_ids") or []) & evidence_ids)
                for name in required_checks)
            if is_v5: source_ready = source_ready and vote.get('expression_status')=='faithful'
            source_ready = source_ready and checks.get("counterevidence", {}).get("status") in {"pass", "not_applicable"}
            if vote.get("source_support") == "supported" and source_ready and expression_complete and cited and cited <= evidence_ids:
                source_votes.append(voter_id)
                source_families.add(vote.get("model_family"))
            counter_ids = set(vote.get("counter_evidence_ids") or [])
            if vote.get("source_support") == "contradicted" and counter_ids and counter_ids <= evidence_ids:
                contradiction_votes.append(voter_id)
                contradiction_families.add(vote.get("model_family"))
        source_ready = len(source_votes) >= committee.required_votes and len(source_families-{None, ""}) >= committee.minimum_distinct_families
        contradiction_ready = len(contradiction_votes) >= committee.required_votes and len(contradiction_families-{None, ""}) >= committee.minimum_distinct_families
        current_counters = {eid for vote in eligible for eid in vote.get("counter_evidence_ids", [])}
        source_result = ("supported" if source_ready and not current_counters and not unresolved_counterevidence and not unresolved_support_conflict
                         else "contradicted" if contradiction_ready and not source_votes and not unresolved_support_conflict else "unresolved")
        admission_ready = (source_result == "supported" and counts["valid"] >= committee.required_votes and valid_diversity_ready
                           and proposal.get("ontology_check", {}).get("status") == "pass"
                           and not unresolved_counterevidence and not unresolved_support_conflict and not admission_blocked)
        if proposal.get('response_contract_version') in {'validator_response_v5_1','validator_response_v5_2','validator_response_v6','validator_response_v6_1','validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'}:
            admission_ready = admission_ready and (open_schema or all(v.get('mapping',{}).get('relation_id')==triple.get('relation_id') for v in eligible))
        result_payload.update(source_support_consensus={"result": source_result, "support_votes": len(source_votes),
            "contradiction_votes": len(contradiction_votes), "support_voter_ids": source_votes,
            "committee_size": len(committee.voter_ids), "required_votes": committee.required_votes},
            admission_consensus={"result": "accept_consensus" if admission_ready else "unresolved"},
            eligible_voter_ids=[v["voter_id"] for v in eligible])
        from .revision_patch import expression_diagnostics
        result_payload.update(expression_diagnostics(proposal['candidate']))
        result_payload['raw_source_support_votes']=[{'voter_id':v['voter_id'],'source_support':v.get('source_support')} for v in eligible]
        if is_v5:
            expressions={v.get('expression_status') for v in eligible}
            scopes={v.get('knowledge_scope') for v in eligible}
            mappings={v.get('mapping',{}).get('status') for v in eligible}
            all_seats=len(eligible)==len(committee.voter_ids)
            result_payload['expression_status']=('needs_revision' if 'needs_revision' in expressions or not expression_complete else
                'faithful' if all_seats and expressions=={'faithful'} else 'unresolved')
            result_payload['knowledge_scope']=next(iter(scopes)) if all_seats and len(scopes)==1 else 'unresolved'
            result_payload['scope_confirmed']=all_seats and len(scopes)==1 and scopes!={'unresolved'} and all(
                any(c.get('check')=='knowledge_scope' and c.get('status') in {'pass','not_applicable'} and c.get('evidence_ids')
                    for c in v.get('checks',[])) for v in eligible)
            result_payload['mapping_status']=next(iter(mappings)) if all_seats and len(mappings)==1 else 'ambiguous'
            if proposal.get('response_contract_version') in {'validator_response_v5_1','validator_response_v5_2','validator_response_v6','validator_response_v6_1','validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'}:
                guard=proposal.get('ontology_check',{})
                assigned=triple.get('relation_id')
                same_id=all(v.get('mapping',{}).get('relation_id')==assigned for v in eligible)
                result_payload['effective_mapping_status']=(
                    'not_applicable' if open_schema else 'constraint_conflict' if guard.get('status')=='fail' else
                    'unassigned' if guard.get('status')!='pass' or not same_id else result_payload['mapping_status'])
            result_payload['core_source_support_result']=('supported' if all_seats and
                all(v.get('source_support')=='supported' and next((c.get('status') for c in v.get('checks',[]) if c.get('check')=='triple_support'),None)=='pass' for v in eligible)
                else source_result)
        result_payload["result"] = ("accept_consensus" if admission_ready else "reject_consensus" if source_result == "contradicted"
                                    and not unresolved_support_conflict else "unresolved")
        if not open_schema and proposal.get('response_contract_version')in {'validator_response_v6_3','validator_response_v7','validator_response_v8'}:
            from .ontology_context import frozen_context
            context=frozen_context(proposal)
            result_payload['ontology_coverage_review']={'context_hash':proposal['ontology_context_hash'],
                'full_catalog_included':context['full_catalog_included'],
                'global_gap_confirmable':context['full_catalog_included']}
    if proposal is not None and proposal.get('response_contract_version') in {'validator_response_v7','validator_response_v8'}:
        result_payload['raw_source_support_consensus'] = dict(result_payload.get('source_support_consensus') or {})
        # Source opinions now exist. Complete each action branch before axes;
        # no axis result or rule bucket feeds back into these raw signals.
        result_payload.update(completion_signals(result_payload, counted_votes,
            required_votes=committee.required_votes, minimum_families=committee.minimum_distinct_families))
        from .review_axes import aggregate_axes
        axes = aggregate_axes(eligible, proposal, result_payload)
        result_payload['review_axes'] = axes
        result_payload['expression_status'] = {'standard': 'faithful', 'lossless_normalization': 'normalization_required',
            'semantic_revision': 'needs_revision', 'unresolved': 'unresolved'}[axes['expression']['status']]
        source = axes['source']['status']
        result_payload['source_support_consensus']['result'] = source if source != 'insufficient' else 'unresolved'
        result_payload['source_support_consensus']['support_voter_ids'] = [v['voter_id'] for v in eligible if v['review_axes']['source']['status'] == 'supported']
        result_payload['source_support_consensus']['support_votes'] = len(result_payload['source_support_consensus']['support_voter_ids'])
        result_payload['source_support_consensus']['contradiction_voter_ids'] = [v['voter_id'] for v in eligible if v['review_axes']['source']['status'] == 'contradicted']
        result_payload['source_support_consensus']['contradiction_votes'] = len(result_payload['source_support_consensus']['contradiction_voter_ids'])
        tiered = bool((proposal.get('admission_policy') or {}).get('tiered_routing'))
        if tiered:
            result_payload['knowledge_scope'] = axes['scope'].get('knowledge_scope', 'unresolved')
            result_payload['scope_confirmed'] = axes['scope'].get('classification_confirmed', False)
        admission_quorum = (bool(result_payload.get('accept_review_completed')) and not admission_blocked
            and not unresolved_counterevidence and not unresolved_support_conflict) if tiered else (
            result_payload['admission_consensus']['result'] == 'accept_consensus')
        ready = (admission_quorum and
                 axes['source']['status'] == 'supported' and axes['expression']['status'] == 'standard' and
                 (open_schema or axes['mapping']['status'] == 'valid') and axes['scope']['status'] == 'include')
        result_payload['admission_consensus']['result'] = 'accept_consensus' if ready else 'unresolved'
        result_payload['result'] = ('accept_consensus' if ready else 'reject_consensus' if
            axes['source']['status'] == 'contradicted' and all(v.get('source_support') == 'contradicted' for v in eligible) else 'unresolved')
    if proposal is not None and 'dispute_policy' in proposal:
        from .disputes import frozen,build_report
        frozen(proposal)
        report=build_report(proposal,list(unique.values()),result_payload.get('eligible_voter_ids',[]))
        result_payload['dispute_report']=report
        if any(d['status']=='open' for d in report['disputes']):
            result_payload['result']='unresolved'
            result_payload['admission_consensus']={'result':'unresolved'}
    if committee.weighting_policy is not None and proposal is not None:
        from .review_observability import summarize_dimensions
        from .vote_weighting import apply_to_consensus, annotate_disputes
        report = summarize_dimensions(votes, proposal, committee)
        result_payload = apply_to_consensus(result_payload, report, proposal,
            admission_blocked=admission_blocked or unresolved_counterevidence or unresolved_support_conflict)
        if result_payload.get('dispute_report'):
            annotate_disputes(result_payload['dispute_report'], report)
            if any(d['status'] in {'open', 'human_review'} for d in result_payload['dispute_report']['disputes']):
                result_payload['result'] = 'unresolved'
                result_payload['admission_consensus'] = {'result': 'unresolved'}
    axes = result_payload.get('review_axes') or {}
    if (proposal is not None and (proposal.get('ontology_check') or {}).get('status') == 'unmapped'
            and axes.get('mapping', {}).get('status') != 'conflict'
            and not any((v.get('review_axes') or {}).get('mapping', {}).get('status') == 'conflict' for v in eligible)):
        axes.setdefault('mapping', {})['status'] = 'unmapped'
    if (proposal is not None and (proposal.get('ontology_check') or {}).get('status') == 'unmapped'
            and len(result_payload.get('eligible_voter_ids', [])) >= committee.required_votes
            and result_payload.get('distinct_family_count', 0) >= committee.minimum_distinct_families
            and axes.get('source', {}).get('status') == 'supported'
            and axes.get('expression', {}).get('status') == 'standard'
            and axes.get('scope', {}).get('status') == 'include'
            and axes.get('mapping', {}).get('status') == 'unmapped'
            and not unresolved_counterevidence and not unresolved_support_conflict):
        # An unresolved mapping verdict does not erase completed fact opinions.
        result_payload['independent_review_completed'] = True
        result_payload['fact_review_completed'] = True
    return result_payload


aggregate = aggregate_votes
