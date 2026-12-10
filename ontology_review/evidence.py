"""Reopen exact source proposals and verify immutable document coordinates."""
from document.hierarchy_index import load_document_index
from evidence.verification import verify_evidence_bundle, make_evidence_bundle
from review_agent.proposal_resolver import selected_proposal
from review_agent.agent_state import AgentStopped


def load_sources(repository, task):
    evidence, documents, candidates, case_ids = {}, {}, {}, []
    active = {(s["candidate_id"], s["revision"]): s for s in task["subscriptions"] if s["status"] == "active"}
    for trigger in task["trigger_candidates"]:
        key = (trigger["candidate_id"], trigger["revision"])
        subscription = active.get(key)
        if not subscription: continue
        current = repository.get_candidate(key[0])
        if (current["revision"] != key[1] or current["row_version"] != subscription["expected_row_version"]
                or current["human_status"] not in {"pending", "confirmed"}): continue
        candidate = repository.get_revision(*key)
        allowed_bases = {task["base_release_id"], *[b["base_release_id"] for b in task.get("base_history", [])]}
        if candidate.get("ontology_release_id") not in allowed_bases:
            raise ValueError("extension source binding mismatch")
        if bundle_id := trigger.get("human_bundle_id"):
            bundle = repository.admission_bundle(bundle_id)
            decision = repository.latest_decision(key[0]) or {}
            if (bundle["kind"] != "human" or bundle["candidate_id"] != key[0]
                    or bundle["revision"] != decision.get("revision") or decision.get("decision") != "human_confirm"
                    or decision.get("human_bundle_id") != bundle_id
                    or bundle["bundle_hash"] != trigger["source_proposal_digest"]
                    or bundle["bundle_hash"] != subscription["source_proposal_digest"]
                    or bundle["source_index_hash"] != candidate.get("source_index_hash")):
                raise ValueError("extension human evidence binding mismatch")
            source_bundle = bundle["evidence_bundle"]
        else:
            audit = repository.get_audit(key[0], trigger["audit_id"])
            proposal = next((p for p in audit["rounds"] if p["round_id"] == trigger["round_id"]), None)
            if not proposal: raise ValueError("extension source proposal not found")
            proposal, _ = selected_proposal(repository, candidate, {"audit_id": trigger["audit_id"],
                "selected_round_id": trigger["round_id"], "selected_proposal_digest": trigger["source_proposal_digest"],
                "selected_evidence_hash": trigger["evidence_hash"], "committee_version": proposal["committee_version"]})
            source_bundle = proposal["evidence_bundle"]
        manifest = repository.get_run(candidate["run_id"])
        document = load_document_index(manifest["document_path"], candidate.get("source_index_hash") or manifest.get("source_index_hash"),
                                       require_verified=candidate.get("contract_version") == "extraction_candidate_v4")
        verified = verify_evidence_bundle(make_evidence_bundle(source_bundle["items"], []), document, candidate)
        if verified.get("rejected_items") or not verified["items"]: raise ValueError("extension source anchor verification failed")
        for item in verified["items"]: evidence[item["evidence_id"]] = item
        documents[key[0]], candidates[key[0]] = document, candidate
        case_ids.append(repository.ensure_case(key[0]))
    if not candidates: raise AgentStopped("extension_has_no_current_subscribers")
    for item in task.get("review_evidence", []):
        if item["evidence_id"] in evidence: continue
        owner = next((identity for identity, candidate in candidates.items() if candidate["document_id"] == item.get("document_id") and candidate["document_version"] == item.get("document_version")), None)
        if owner is None: raise ValueError("previous modeling evidence has no current verified source owner")
        verified = verify_evidence_bundle(make_evidence_bundle([item], []), documents[owner], candidates[owner])
        if verified.get("rejected_items") or not verified["items"]: raise ValueError("previous modeling evidence is no longer verifiable")
        evidence[item["evidence_id"]] = verified["items"][0]
    return list(evidence.values()), documents, candidates, sorted(set(case_ids))
