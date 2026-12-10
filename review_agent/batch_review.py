"""Evidence-bound bulk screening ahead of the standard candidate review."""
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from threading import Event
import time
from typing import Optional

from document.hierarchy_index import load_document_index
from ontologyBuild.ontology_adapter import normalize_name
from . import batch_protocol as protocol
from .contracts import sha256_json
from .ontology_guard import OntologyGuard, load_snapshot
from .output_structure import resolve_profile
from .prefilter import partition
from .request_execution import judge_typed
from .tiered_routing import batch_screening_verdict, finite_probability


WAITING = {"pending_ontology_alignment", "awaiting_ontology_review", "awaiting_ontology_release"}


def settings(config):
    prefilter = config.get("prefilter") or {}
    batch = config.get("batch_review") or {}
    if not (prefilter.get("enabled") or batch.get("enabled")):
        return None
    cascade = {"tier1_slot": "judge_c", "tier2_slot": "judge_a", "tier3_slot": "judge_b",
               "fast_accept_min_confidence": .85, "fast_reject_min_confidence": .85,
               "audit_sample_rate": .05, "audit_min_agreement": .95,
               **(config.get("cascade_routing") or {})}
    batch = {"group_by": "source_chunk_id", "max_candidates_per_batch": 10,
             "max_evidence_chars_per_batch": 3000, "contract_version": protocol.VERSION,
             "fallback_split_on_partial_failure": True, "max_output_tokens": 4096,
             **batch}
    budget = config.get("budget") or {}
    policy = {"prefilter": prefilter, "batch": batch, "cascade": cascade,
              "require_explicit_mapping": (config.get("ontology_guard") or {}).get("require_explicit_mapping", False),
              "parallel": budget.get("max_parallel_batches", 8),
              "timeout": budget.get("batch_total_timeout_seconds", 300),
              "per_call_timeout": budget.get("batch_per_call_timeout_seconds", 120),
              "allow_model_reject": bool((config.get("routing") or {}).get("semantic_auto_reject_enabled"))}
    if batch.get("enabled"):
        for field, value, lower, upper in (
            ("max_candidates_per_batch", batch["max_candidates_per_batch"], 8, 15),
            ("max_evidence_chars_per_batch", batch["max_evidence_chars_per_batch"], 1, 3000),
            ("max_output_tokens", batch["max_output_tokens"], 256, 16384),
            ("max_parallel_batches", policy["parallel"], 1, 32),
        ):
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(f"{field} must be between {lower} and {upper}")
        if (batch["group_by"] not in {"source_chunk_id", "section_id", "document_section_id"}
                or batch["contract_version"] != protocol.VERSION):
            raise ValueError("unsupported batch review grouping or contract")
        for key in ("fast_accept_min_confidence", "fast_reject_min_confidence", "audit_sample_rate", "audit_min_agreement"):
            if not finite_probability(cascade[key]):
                raise ValueError(f"{key} must be a finite probability")
        if any(type(policy[k]) not in (int, float) or not 0 < policy[k] < float("inf")
               for k in ("timeout", "per_call_timeout")):
            raise ValueError("batch review timeouts must be positive and finite")
    return policy


def policy_hash(policy, config, members):
    signatures = [(m["id"], m["model_id"], m["model_family"],
                   getattr(m.get("client"), "base_url", ""), getattr(m.get("client"), "thinking_mode", None),
                   getattr(m.get("client"), "stream_responses", False)) for m in members]
    return sha256_json([policy, config.get("mode", "shadow"), signatures, protocol.PROMPT_HASH,
                        protocol.RESPONSE_SCHEMA])


@dataclass(frozen=True)
class Prepared:
    candidate: dict
    start: int
    end: int
    section: str
    chunk_rank: int
    relation: Optional[str]
    low_risk: bool
    mapping_needs_review: bool

    @property
    def id(self):
        return self.candidate["candidate_id"]


class SourcePackets:
    def __init__(self, manifest, policy):
        self.manifest = manifest
        self.policy = policy
        self.limit = policy["batch"]["max_evidence_chars_per_batch"]
        index = load_document_index(manifest["document_path"], manifest["source_index_hash"], require_verified=True)
        self.text = index["source_snapshot"]["canonical_text"]
        self.chunks = {c["chunk_id"]: (i, c) for i, c in enumerate(index["chunks"])}
        self.guard = OntologyGuard(load_snapshot(manifest["ontology_path"], manifest["ontology_hash"]))
        self.guard.require_relation_definition = True
        self.high_risk = set(policy["cascade"].get("high_risk_relation_ids") or ())

    def prepare(self, candidate):
        if (candidate.get("contract_version") != "extraction_candidate_v4"
                or any(candidate.get(k) != self.manifest.get(k) for k in
                       ("document_id", "source_index_hash", "ontology_release_id", "ontology_version", "profile_hash"))
                or candidate.get("document_version") != self.manifest["source_hash"]
                or candidate.get("ontology_path") not in {None, self.manifest["ontology_path"]}
                or candidate["source_chunk_id"] not in self.chunks):
            return None
        rank, chunk = self.chunks[candidate["source_chunk_id"]]
        start, end = chunk["document_start"], chunk["document_end"]
        if end - start > self.limit:
            scope = candidate.get("source_scope") or {}
            start, end = scope.get("core_start"), scope.get("core_end")
        if (type(start) is not int or type(end) is not int or not chunk["document_start"] <= start < end <= chunk["document_end"]
                or end - start > self.limit or not self.text[start:end].strip()):
            return None
        triple = candidate["triple"]
        mapped = triple.get("relation_id")
        relation = mapped if mapped in self.guard.relations else self.guard.alias_to_relation.get(
            normalize_name(triple.get("surface_relation") or ""))
        check = self.guard.check(candidate) if mapped in self.guard.relations else {}
        routine = (not candidate.get("pending_extension_id") and candidate.get("workflow_state")
                   not in WAITING | {"revision_required", "auto_revision_pending"})
        low_risk = routine and mapped not in self.high_risk and check.get("status") == "pass"
        mapping_needs_review = routine and (not check or (check.get("status") == "unknown" and not check.get("hard_failure")))
        return Prepared(candidate, start, end, chunk["section_id"], rank, relation, low_risk, mapping_needs_review)

    def groups(self, prepared):
        result, current, occupied = [], [], {}
        partition_key = self.policy["batch"]["group_by"]
        capacity = self.policy["batch"]["max_candidates_per_batch"]
        sizes = defaultdict(int)
        for item in prepared:
            sizes[item.chunk_rank] += 1
        evidence_chars = 0
        for item in sorted(prepared, key=lambda r: (r.chunk_rank, r.start, r.end,
                                                     r.candidate.get("source_ordinal", 0), r.id)):
            span = (item.start, item.end)
            extra = 0 if span in occupied else item.end - item.start
            if current:
                prev = current[-1]
                same_section = prev.section == item.section
                same_group = (prev.chunk_rank == item.chunk_rank or (same_section
                              and (partition_key != "source_chunk_id" or
                                   (item.chunk_rank == prev.chunk_rank + 1 and sizes[item.chunk_rank] <= 2
                                    and sizes[prev.chunk_rank] <= 2))))
                if not same_group or len(current) == capacity or evidence_chars + extra > self.limit:
                    result.append(current)
                    current, occupied, evidence_chars = [], {}, 0
                    extra = item.end - item.start
            current.append(item)
            occupied[span] = True
            evidence_chars += extra
        return [*result, current] if current else result

    def payload(self, group):
        sources, candidates, relations = {}, [], {}
        for item in group:
            span = (item.start, item.end)
            source = sources.setdefault(span, {"source_id": f"s{len(sources) + 1}",
                                               "text": self.text[item.start:item.end]})
            triple = item.candidate["triple"]
            candidates.append({"candidate_id": item.id, "source_id": source["source_id"],
                               "head": triple["head"], "tail": triple["tail"],
                               "relation": triple.get("surface_relation") or triple.get("relation"),
                               "ontology_relation": item.relation,
                               **{k: triple[k] for k in ("head_type", "tail_type", "tail_kind", "value", "unit", "datatype",
                                                         "language", "qualifiers", "qualifier_status", "semantic_context")
                                  if triple.get(k) is not None}})
            if item.relation and item.relation not in relations:
                relation = self.guard.relations[item.relation]
                definition = relation.get("definition") or relation.get("description") or relation.get("definitions")
                relations[item.relation] = {"id": item.relation, "label": relation.get("label"),
                                            "definition": str(definition or "")[:360],
                                            "domain": relation.get("domain"), "range": relation.get("range"),
                                            "kind": relation.get("kind")}
        return {"version": protocol.VERSION, "ontology": list(relations.values()),
                "sources": list(sources.values()), "candidates": candidates}


class Screening:
    def __init__(self, repository, manifest, config, policy, slots, namespace, cancelled):
        self.repository = repository
        self.source = SourcePackets(manifest, policy)
        self.policy = policy
        self.slots = slots
        self.namespace = namespace
        self.cancelled = cancelled
        self.paused = Event()
        self.transport = {v["id"]: resolve_profile(v, config, protocol.RESPONSE_SCHEMA) for v in slots}

    def request(self, group, tier, deadline, stats):
        voter = self.slots[tier - 1]
        pending = deque([group] if group else [])
        results, blocked = {}, {}
        while pending and not self.paused.is_set() and not self.cancelled() and time.time() < deadline:
            subset = pending.popleft()
            payload = self.source.payload(subset)
            identity = [payload, [[v.id, v.candidate["revision"], v.start, v.end] for v in subset],
                        self.source.manifest["source_index_hash"], self.source.manifest["ontology_version"], tier]
            proposal = {"batch_id": "review_batch_" + sha256_json(identity)[:32],
                        "run_id": self.source.manifest["run_id"],
                        "candidate_revisions": {item.id: item.candidate["revision"] for item in subset},
                        "request_cache_namespace": self.namespace, "tier": tier, "input": payload,
                        "output_transport": self.transport[voter["id"]]}
            actual_voter = {**voter, "max_output_tokens": min(self.policy["batch"]["max_output_tokens"],
                                                            max(512, 300 * len(subset) + 128)),
                            "request_timeout_seconds": self.policy["per_call_timeout"]}
            binding = {"batch_id": proposal["batch_id"], "model_id": voter["model_id"], "voter_id": voter["id"],
                       "model_family": voter["model_family"], "model_identity": voter["model_identity"]}

            def validate_cached(value):
                results = value.get("usable_results")
                return [] if isinstance(results, dict) and results and protocol.accepted_rows(list(results.values()), payload) == results else ["invalid cached batch result"]

            vote = judge_typed(actual_voter, proposal, self.repository, task_type=protocol.TASK_TYPE, binding=binding,
                invoke=lambda feedback: protocol.judge_once(actual_voter, proposal, feedback),
                validate_cached=validate_cached, prompt_hash=protocol.PROMPT_HASH,
                timeout=self.policy["per_call_timeout"], deadline_epoch=deadline)
            stats["model_calls"] += vote.get("actual_calls", 0)
            if vote.get("pause_job"):
                stats["paused"] = True
                self.paused.set()
                break
            rows = vote.get("usable_results") or {}
            for cid, row in rows.items():
                results[cid] = {"row": row, "tier": tier, "batch_id": proposal["batch_id"],
                                **{k: vote.get(k) for k in ("request_key", "response_id", "model_id",
                                                           "returned_model_id", "model_family", "voter_id")}}
            missing = [item for item in subset if item.id not in rows]
            if vote.get("outcome_unknown") or vote.get("remote_outcome_unknown"):
                blocked.update((item.id, {"batch_id": proposal["batch_id"], "request_key": vote.get("request_key"),
                                          "tier": tier}) for item in missing)
            elif (missing and len(subset) > 1 and vote.get("split_allowed")
                  and self.policy["batch"]["fallback_split_on_partial_failure"]):
                middle = (len(missing) + 1) // 2
                pending.extend(chunk for chunk in (missing[:middle], missing[middle:]) if chunk)
                stats["split_requests"] += 1
        return results, blocked

    def evaluate(self, group):
        stats = dict(model_calls=0, split_requests=0, sample_selected=0, sample_checked=0,
                     sample_agreed=0, paused=False)
        deadline = time.time() + self.policy["timeout"]
        cascade = self.policy["cascade"]
        terminal, history, blocked = {}, defaultdict(list), {}
        sampled = set()
        for tier in (1, 2, 3):
            remaining = [item for item in group if item.id not in terminal and item.id not in blocked]
            if tier == 3:
                remaining = [item for item in remaining if item.low_risk]
            if not remaining or stats["paused"]:
                break
            rows, unknown = self.request(remaining, tier, deadline, stats)
            blocked.update(unknown)
            for item in remaining:
                if item.id in rows:
                    history[item.id].append(rows[item.id])
                records = history[item.id]
                directions = [batch_screening_verdict(entry["row"], cascade) for entry in records]
                direction = directions[-1] if directions and item.id in rows else None
                if direction == "invalid" and not self.policy["allow_model_reject"]:
                    direction = None
                if tier == 1 and cascade.get("enabled") and item.low_risk and direction:
                    probability = int(sha256_json([item.candidate["run_id"], item.id, item.candidate["revision"]])[:12], 16) / 16**12
                    if probability < cascade["audit_sample_rate"]:
                        sampled.add(item.id)
                        stats["sample_selected"] += 1
                    else:
                        terminal[item.id] = (direction, "tier1_fast_accept" if direction == "valid" else "tier1_fast_reject", records)
                if tier == 3 and item.id in sampled and len(records) == 3:
                    stats["sample_checked"] += 1
                    stats["sample_agreed"] += len(set(directions)) == 1 and direction is not None
                if tier >= 2 and item.low_risk and direction and (cascade.get("enabled") or tier == 3):
                    if tier == 2 and item.id in sampled:
                        continue
                    agrees = directions.count(direction)
                    if agrees >= 2 and (item.id not in sampled or agrees == 3):
                        terminal[item.id] = (direction, f"tier{tier}_agreement", records)
                if (tier == 2 and cascade.get("enabled") and item.mapping_needs_review and len(records) == 2
                        and self.policy["require_explicit_mapping"]):
                    # Source and expression can be settled independently of formal mapping.
                    # Keep this as a mapping handoff with both original observations.
                    votes = [entry["row"] for entry in records]
                    if all(row["evidence_quote"] and not row["suggested_fix"]
                           and row["source_status"] == "supported" and row["expression_status"] == "standard"
                           and row["scope_status"] == "include" and row["verdict"] != "invalid"
                           and row["mapping_status"] in {"valid", "unmapped", "unclear"}
                           and row["confidence"] >= cascade["fast_accept_min_confidence"] for row in votes):
                        terminal[item.id] = ("mapping_review", "tier2_mapping_review", records)
        return terminal, history, blocked, stats


def run_screening(repository, request_repository, manifest, config, policy, configured, candidates,
                  *, execution_id, job_binding, force, cancelled, on_result):
    """Return the candidates still needing the established single-item workflow."""
    mode = config.get("mode", "shadow")
    fingerprint = policy_hash(policy, config, configured)
    prefilter = policy["prefilter"]
    rejected, reps, duplicates = partition(candidates, prefilter) if prefilter.get("enabled") else ([], candidates, {})
    fallback = []
    totals = dict(model_calls=0, split_requests=0, sample_selected=0, sample_checked=0, sample_agreed=0,
                  prefilter_rejected=0, deduplicated=0, mapping_review=0, settled=0, paused=False)

    def interrupted(candidate, blocking_request):
        reason = "BATCH_PROVIDER_OUTCOME_UNKNOWN"
        audit_id = repository.record_batch_interruption(candidate, {"mode": mode,
            "job_id": (job_binding or {}).get("job_id"), "execution_id": execution_id,
            "response_contract_version": protocol.VERSION, "independent_review_completed": False,
            "execution_failure": {"reason_code": reason, **blocking_request}}, job_binding=job_binding)
        on_result({"candidate_id": candidate["candidate_id"], "revision": candidate["revision"],
                   "audit_id": audit_id, "status": "interrupted", "reason_code": reason}, totals)

    def persist(candidate, direction, tier, history, *, issues=(), parent=None, parent_audit=None):
        cid = candidate["candidate_id"]
        decision = "auto_reject" if direction == "invalid" and mode == "active" else "manual_review"
        context = {"mode": mode, "job_id": (job_binding or {}).get("job_id"), "execution_id": execution_id,
                   "batch_screening_policy_hash": fingerprint, "response_contract_version": protocol.VERSION,
                   "review_completion_status": "batch_screening_completed", "independent_review_completed": False,
                   "review_tier": tier}
        annotation = {"candidate_id": cid, "revision": candidate["revision"], "review_tier": tier,
                      "screening_verdict": direction, "batch_id": history[-1]["batch_id"] if history else None,
                      "batch_observations": history, "dedup_parent_candidate_id": parent,
                      "dedup_parent_audit_id": parent_audit,
                      "source_index_hash": candidate.get("source_index_hash"),
                      "ontology_version": candidate.get("ontology_version")}
        audit_id = repository.record_batch_screening(candidate,
            {**annotation, "decision": decision, "workflow_state": (
                "review_completed" if decision == "auto_reject" else
                "mapping_review" if direction == "mapping_review" else "manual_review"),
             "independent_review_completed": False,
             "reason_codes": ["PREFILTER_STRUCTURAL_INVALID", *issues] if issues else ["BATCH_SCREENING_" + direction.upper()]},
            {**context, **annotation}, job_binding=job_binding)
        if audit_id:
            totals["settled"] += 1
            totals["deduplicated"] += parent is not None
            totals["prefilter_rejected"] += bool(issues)
            totals["mapping_review"] += direction == "mapping_review"
            on_result({"candidate_id": cid, "revision": candidate["revision"], "audit_id": audit_id,
                       "status": "screened", "review_tier": tier}, totals)
        else:
            fallback.append(candidate)
        return audit_id

    for candidate, issues in rejected:
        if cancelled():
            return candidates, totals
        persist(candidate, "invalid", "prefilter", [], issues=issues)
    if not policy["batch"].get("enabled") or not reps or cancelled():
        return fallback + reps + [c for children in duplicates.values() for c in children], totals
    by_slot = {v["id"]: v for v in configured}
    slot_ids = [policy["cascade"][f"tier{i}_slot"] for i in (1, 2, 3)]
    if (len(set(slot_ids)) != 3 or not all(slot in by_slot for slot in slot_ids)
            or len({by_slot[slot]["model_family"] for slot in slot_ids}) != 3):
        raise ValueError("batch cascade requires three distinct configured model families")
    if manifest.get("candidate_contract_version") != "extraction_candidate_v4":
        return fallback + reps + [c for children in duplicates.values() for c in children], totals
    screen = Screening(request_repository, manifest, config, policy, [by_slot[x] for x in slot_ids],
                       execution_id if force else "batch_default", cancelled)
    with repository.connect() as connection:
        unresolved = {(row[0], row[1]): {"request_key": row[2], "batch_id": row[3], "tier": row[4]}
                      for row in connection.execute(
            """SELECT member.key,member.value,a.request_key,json_extract(a.metadata_json,'$.proposal.batch_id'),
                      json_extract(a.metadata_json,'$.proposal.tier') FROM request_attempts a
               JOIN json_each(a.metadata_json,'$.proposal.candidate_revisions') member
               WHERE a.state IN ('running','unknown')
               AND json_extract(a.metadata_json,'$.task_type')=?
               AND json_extract(a.metadata_json,'$.proposal.run_id')=?""", (protocol.TASK_TYPE, manifest["run_id"]))}
    prepared = []
    for candidate in reps:
        cid, revision = candidate["candidate_id"], candidate["revision"]
        if (cid, revision) in unresolved:
            for row in (candidate, *duplicates.get(cid, [])):
                interrupted(row, unresolved[(cid, revision)])
        elif (candidate.get("human_status") == "pending" and candidate.get("import_status") == "not_queued"
                and (item := screen.source.prepare(candidate))):
            prepared.append(item)
        else:
            fallback.extend([candidate, *duplicates.get(candidate["candidate_id"], [])])
    groups = iter(screen.source.groups(prepared))
    with ThreadPoolExecutor(max_workers=policy["parallel"], thread_name_prefix="review-screen") as executor:
        active = {}
        for _ in range(policy["parallel"]):
            if cancelled() or not (group := next(groups, None)):
                break
            active[executor.submit(screen.evaluate, group)] = group
        while active:
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for task in done:
                group = active.pop(task)
                terminal, history, blocked, stats = task.result()
                for key in stats.keys() - {"paused"}:
                    totals[key] += stats[key]
                totals["paused"] |= stats["paused"]
                for item in group:
                    related = duplicates.get(item.id, [])
                    if cancelled():
                        fallback.extend([item.candidate, *related])
                    elif item.id in terminal:
                        direction, tier, observations = terminal[item.id]
                        if parent_audit := persist(item.candidate, direction, tier, observations):
                            for child in related:
                                persist(child, direction, tier, observations, parent=item.id, parent_audit=parent_audit)
                        else:
                            fallback.extend(related)
                    elif item.id in blocked:
                        for candidate in (item.candidate, *related):
                            interrupted(candidate, blocked[item.id])
                    else:
                        fallback.extend({**candidate, "_batch_screening": {
                            "observations": history.get(item.id, []),
                            "representative_candidate_id": item.id,
                            "reason": "STAGGERED_REVIEW_REQUIRES_STANDARD_AUDIT"}}
                            for candidate in (item.candidate, *related))
                on_result(None, totals)
                if not totals["paused"] and not cancelled() and (group := next(groups, None)):
                    active[executor.submit(screen.evaluate, group)] = group
    fallback.extend(candidate for group in groups for item in group
                    for candidate in (item.candidate, *duplicates.get(item.id, [])))
    checked = totals["sample_checked"]
    totals["sample_agreement"] = totals["sample_agreed"] / checked if checked else None
    totals["sample_alert"] = checked > 0 and totals["sample_agreement"] < policy["cascade"]["audit_min_agreement"]
    totals["paused"] |= screen.paused.is_set()
    on_result(None, totals)
    return fallback, totals
