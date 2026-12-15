"""Reuse an authoritative single review for the same expression and source."""
from .prefilter import duplicate_key
from .repository import UnprocessableEntityError


def reuse_single_review(repository, child, parent_candidate, parent_decision, *, job_binding, execution_id):
    """Record inherited authority without generating child committee votes."""
    parent_id = parent_candidate["candidate_id"]
    decision = parent_decision.get("decision")
    if decision not in {"auto_accept", "auto_reject"} or parent_decision.get("revision") != parent_candidate["revision"]:
        return None
    parent_key = duplicate_key(parent_candidate)
    if not parent_key or parent_key != duplicate_key(child):
        return None
    if any(child.get(k) != parent_candidate.get(k) for k in ("document_id", "source_snapshot_id",
            "source_chunk_id", "source_scope", "fact_namespace", "domain")):
        return None
    if child.get("workflow_state") in {"revision_required", "auto_revision_pending", "semantic_revision_required",
                                       "normalization_required", "superseded_by_split", "excluded_by_scope"}:
        return None
    result = {"candidate_id": child["candidate_id"], "revision": child["revision"], "decision": decision,
              "workflow_state": "review_completed", "review_tier": "dedup_single_review",
              "reason_codes": ["DUPLICATE_REVIEW_REUSED", *parent_decision.get("reason_codes", [])],
              "independent_review_completed": False, "dedup_parent_candidate_id": parent_id,
              "dedup_parent_audit_id": parent_decision["audit_id"],
              "dedup_parent_decision_id": parent_decision["decision_id"]}
    context = {"mode": "active", "job_id": (job_binding or {}).get("job_id"), "execution_id": execution_id,
               "ontology_guard_enabled": (parent_decision.get("guard") or {}).get("mode") != "disabled",
               "review_completion_status": "duplicate_review_reused", **result}
    try:
        prepared = None
        if decision == "auto_accept":
            result["admission_basis"] = "duplicate_review_v1"
            prepared = repository.prepare_duplicate_admission(child, parent_candidate, result)
            result["admission"] = prepared["result"]
        return repository.record_batch_screening(child, result, context, job_binding=job_binding,
                                                 prepared_admission=prepared)
    except (UnprocessableEntityError, KeyError, ValueError, OSError):
        return None
