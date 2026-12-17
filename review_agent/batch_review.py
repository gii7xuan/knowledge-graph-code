"""Evidence-bound bulk screening ahead of the standard candidate review."""
from collections import defaultdict, deque
import json
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from threading import Event
import time

from document.hierarchy_index import load_document_index
from . import batch_protocol as protocol
from .contracts import sha256_json
from .admission import BATCH_PROJECTION_NORMALIZATION, allows_open_relations
from .repository import UnprocessableEntityError
from .ontology_guard import OntologyGuard, load_snapshot
from .output_structure import resolve_profile
from .prefilter import partition
from .synonym_normalizer import DEFAULT_PATH, normalizer_for, read_table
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
              "ontology_guard": config.get("ontology_guard") or {},
              "synonym_normalization": config.get("synonym_normalization") or {},
              "parallel": budget.get("max_parallel_batches", 8),
              "local_parallel": budget.get("max_parallel_local_batches", 4),
              "timeout": budget.get("batch_total_timeout_seconds", 300),
              "per_call_timeout": budget.get("batch_per_call_timeout_seconds", 120),
              "allow_model_reject": bool((config.get("routing") or {}).get("semantic_auto_reject_enabled"))}
    if batch.get("enabled"):
        for field, value, lower, upper in (
            ("max_candidates_per_batch", batch["max_candidates_per_batch"], 8, 15),
            ("max_evidence_chars_per_batch", batch["max_evidence_chars_per_batch"], 1, 12000),
            ("max_output_tokens", batch["max_output_tokens"], 256, 16384),
            ("max_parallel_batches", policy["parallel"], 1, 32),
            ("max_parallel_local_batches", policy["local_parallel"], 1, 4),
        ):
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(f"{field} must be between {lower} and {upper}")
        if (batch["group_by"] not in {"source_chunk_id", "section_id", "document_section_id", "packed"}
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
    normalization = policy["synonym_normalization"]
    table = read_table(normalization.get("config_path") or DEFAULT_PATH) if normalization.get("enabled") else {}
    routes = config.get("routing") or {}
    return sha256_json(["global_cascade_v2", BATCH_PROJECTION_NORMALIZATION, policy,
                        config.get("mode", "shadow"), signatures, protocol.PROMPT_HASH,
                        protocol.RESPONSE_SCHEMA, table,
                        {key: routes.get(key) for key in ("auto_routing_enabled", "auto_accept_enabled", "manually_disabled")}])


@dataclass(frozen=True)
class Prepared:
    candidate: dict
    start: int
    end: int
    section: str
    chunk_rank: int
    low_risk: bool

    @property
    def id(self):
        return self.candidate["candidate_id"]


class SourcePackets:
    def __init__(self, manifest, policy):
        self.manifest = manifest
        self.policy = policy
        self.limit = policy["batch"]["max_evidence_chars_per_batch"]
        index = load_document_index(manifest["document_path"], manifest["source_index_hash"], require_verified=True)
        self.index = index
        self.text = index["source_snapshot"]["canonical_text"]
        self.chunks = {c["chunk_id"]: (i, c) for i, c in enumerate(index["chunks"])}
        guard_config = policy["ontology_guard"]
        self.guard = None
        if guard_config.get("enabled", True):
            self.guard = OntologyGuard(load_snapshot(manifest["ontology_path"], manifest["ontology_hash"]))
            self.guard.require_explicit_mapping = guard_config.get("require_explicit_mapping", False)
            self.guard.require_relation_definition = guard_config.get("require_relation_definition", False)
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
        waiting = {"revision_required", "auto_revision_pending", "semantic_revision_required", "normalization_required"}
        if self.guard is not None:
            waiting |= WAITING
        routine = not candidate.get("pending_extension_id") and candidate.get("workflow_state") not in waiting
        guard_passed = self.guard is None or self.guard.check(candidate).get("status") == "pass"
        low_risk = routine and mapped not in self.high_risk and guard_passed
        return Prepared(candidate, start, end, chunk["section_id"], rank, low_risk)

    def groups(self, prepared, *, cross_section=False):
        result, current, occupied = [], [], {}
        partition_key = self.policy["batch"]["group_by"]
        cross_section = cross_section or partition_key == "packed"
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
                same_group = (cross_section or prev.chunk_rank == item.chunk_rank or (same_section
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
        sources, candidates = {}, []
        for item in group:
            span = (item.start, item.end)
            source = sources.setdefault(span, {"source_id": f"s{len(sources) + 1}",
                                               "text": self.text[item.start:item.end]})
            triple = item.candidate["triple"]
            candidates.append({"candidate_id": item.id, "source_id": source["source_id"],
                               "head": triple["head"], "tail": triple["tail"],
                               "relation": triple.get("surface_relation") or triple.get("relation"),
                               **{k: triple[k] for k in ("head_type", "tail_type", "tail_kind", "value", "unit", "datatype",
                                                         "language", "qualifiers", "qualifier_status", "semantic_context")
                                  if triple.get(k) is not None}})
        return {"version": protocol.VERSION, "sources": list(sources.values()), "candidates": candidates}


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
        self.receipts = defaultdict(list)
        if previous := config.get("_resume_batch_namespace"):
            self.load_receipts(previous)

    def load_receipts(self, namespace):
        """Recover settled rows from the interrupted execution, even if its cache write failed."""
        with self.repository.connect() as connection:
            attempts = connection.execute("""
                SELECT request_key, metadata_json, result_json FROM request_attempts
                WHERE state='completed'
                  AND json_extract(metadata_json,'$.task_type')=?
                  AND json_extract(metadata_json,'$.proposal.run_id')=?
                  AND json_extract(metadata_json,'$.proposal.request_cache_namespace')=?
                ORDER BY started_at DESC
            """, (protocol.TASK_TYPE, self.source.manifest["run_id"], namespace)).fetchall()
        for attempt in attempts:
            packet = json.loads(attempt["metadata_json"])["proposal"]
            vote = json.loads(attempt["result_json"])
            tier = packet["tier"]
            if (vote.get("response_status") != "ok" or tier not in {1, 2, 3}
                    or any(vote.get(k) != self.slots[tier - 1][k] for k in ("model_id", "model_family", "model_identity"))
                    or vote.get("voter_id") != self.slots[tier - 1]["id"]):
                continue
            payload = packet["input"]
            if payload.get("version") != protocol.VERSION:
                continue
            rows = protocol.accepted_rows(list((vote.get("usable_results") or {}).values()), payload)
            sources = {source["source_id"]: source["text"] for source in payload["sources"]}
            for item in payload["candidates"]:
                cid = item["candidate_id"]
                if cid in rows:
                    observation = {"row": rows[cid], "tier": tier, "batch_id": packet["batch_id"],
                        "request_key": attempt["request_key"],
                        **{k: vote.get(k) for k in ("response_id", "model_id", "returned_model_id", "model_family", "voter_id")}}
                    self.receipts[(cid, packet["candidate_revisions"][cid], tier)].append(
                        ({k: v for k, v in item.items() if k != "source_id"}, sources[item["source_id"]], observation))

    def recovered_row(self, item, tier):
        receipts = self.receipts.get((item.id, item.candidate["revision"], tier))
        if not receipts:
            return None
        current = self.source.payload([item])
        expression = {k: v for k, v in current["candidates"][0].items() if k != "source_id"}
        text = current["sources"][0]["text"]
        return next((row for saved, source, row in receipts if saved == expression and source == text), None)

    def request(self, group, tier, deadline, stats):
        voter = self.slots[tier - 1]
        results, blocked = {}, {}
        unseen = []
        for item in group:
            if row := self.recovered_row(item, tier):
                results[item.id] = row
                stats["cached_rows"] += 1
            else:
                unseen.append(item)
        pending = deque([unseen] if unseen else [])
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
            calls = vote.get("actual_calls", 0)
            stats["model_calls"] += calls
            stats["model_candidates"] += calls * len(subset)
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

    def evaluate_tier(self, group, tier):
        stats = dict(model_calls=0, model_candidates=0, cached_rows=0, split_requests=0, paused=False)
        rows, blocked = self.request(group, tier, time.time() + self.policy["timeout"], stats)
        return rows, blocked, stats


def _tier_results(screen, items, tier, workers, cancelled):
    """Limit queued work and yield each group as soon as it settles."""
    groups = iter(screen.source.groups(items, cross_section=tier > 1))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"review-tier{tier}") as executor:
        active = {}

        def submit():
            if not cancelled() and not screen.paused.is_set() and (group := next(groups, None)):
                active[executor.submit(screen.evaluate_tier, group, tier)] = group

        for _ in range(workers):
            submit()
        while active:
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                group = active.pop(future)
                yield group, *future.result()
                submit()


def _settled_direction(history, tier, sampled, policy):
    """An insufficient-source rejection always needs both follow-up seats."""
    cascade = policy["cascade"]
    latest = history.get(tier)
    if latest is None:
        return None
    direction = batch_screening_verdict(latest["row"], cascade)
    if direction == "invalid" and not policy["allow_model_reject"]:
        return None
    if tier == 1:
        return direction if cascade.get("enabled") and not sampled else None
    if tier == 2 and (sampled or not cascade.get("enabled")):
        return None
    votes = [batch_screening_verdict(entry["row"], cascade) for entry in history.values()]
    if direction and votes.count(direction) >= (3 if sampled else 2):
        return direction
    if (tier == 3 and not sampled and policy["allow_model_reject"]
            and {2, 3} <= history.keys()
            and all(history[seat]["row"]["source_status"] == "insufficient"
                    and batch_screening_verdict(history[seat]["row"], cascade, allow_insufficient_reject=True) == "invalid"
                    for seat in (2, 3))):
        return "invalid"
    return None


def run_screening(repository, request_repository, manifest, config, policy, configured, candidates,
                  *, execution_id, job_binding, force, cancelled, on_result):
    """Return the candidates still needing the established single-item workflow."""
    mode = config.get("mode", "shadow")
    fingerprint = policy_hash(policy, config, configured)
    prefilter = policy["prefilter"]
    normalization = policy["synonym_normalization"]
    normalizer = normalizer_for(normalization, manifest.get("ontology_path")) if normalization.get("enabled") else None
    rejected, reps, duplicates = (partition(candidates, prefilter, normalizer=normalizer)
                                   if prefilter.get("enabled") else ([], candidates, {}))
    fallback = []
    routing = config.get("routing") or {}
    admission_policy = {
        "ontology_guard_enabled": policy["ontology_guard"].get("enabled", True),
        "synonym_normalization": normalization,
        "auto_routing_enabled": bool(routing.get("auto_routing_enabled") and not routing.get("manually_disabled")),
        "auto_accept_enabled": bool(routing.get("auto_accept_enabled")),
        "batch_projection_normalization": BATCH_PROJECTION_NORMALIZATION,
        "cascade": policy["cascade"],
    }
    totals = dict(model_calls=0, cached_rows=0, split_requests=0, sample_selected=0, sample_checked=0, sample_agreed=0,
                  prefilter_rejected=0, deduplicated=0, settled=0, paused=False,
                  fallback=0, low_risk_bypassed=0, admission_fallback_reasons={}, tiers={})

    def queue_fallback(candidate, history=(), *, reason=None, error=None, parent=None, children=()):
        entry = dict(candidate)
        if reason:
            entry["_batch_screening"] = {"observations": list(history),
                "representative_candidate_id": parent or candidate["candidate_id"], "reason": reason}
            if error:
                entry["_batch_screening"]["admission_error"] = error
        if children:
            entry["_dedup_children"] = list(children)
        fallback.append(entry)
        totals["fallback"] += 1 + len(children)

    def admission_fallback(candidate, history, error, *, parent=None, children=()):
        reasons = totals["admission_fallback_reasons"]
        for code in error.split(", "):
            reasons[code] = reasons.get(code, 0) + 1
        queue_fallback(candidate, history, reason="BATCH_ADMISSION_REJECTED", error=error,
                       parent=parent, children=children)

    def interrupted(candidate, blocking_request):
        reason = "BATCH_PROVIDER_OUTCOME_UNKNOWN"
        audit_id = repository.record_batch_interruption(candidate, {"mode": mode,
            "job_id": (job_binding or {}).get("job_id"), "execution_id": execution_id,
            "response_contract_version": protocol.VERSION, "independent_review_completed": False,
            "execution_failure": {"reason_code": reason, **blocking_request}}, job_binding=job_binding)
        on_result({"candidate_id": candidate["candidate_id"], "revision": candidate["revision"],
                   "audit_id": audit_id, "status": "interrupted", "reason_code": reason}, totals)

    def persist(candidate, direction, tier, history, *, issues=(), parent=None, parent_audit=None, span=None,
                children=()):
        cid = candidate["candidate_id"]
        decision = "auto_reject" if direction == "invalid" and mode == "active" else "manual_review"
        context = {"mode": mode, "job_id": (job_binding or {}).get("job_id"), "execution_id": execution_id,
                   "batch_screening_policy_hash": fingerprint, "response_contract_version": protocol.VERSION,
                   "review_completion_status": "batch_screening_completed", "independent_review_completed": False,
                   "review_tier": tier, "ontology_guard_enabled": admission_policy["ontology_guard_enabled"]}
        annotation = {"candidate_id": cid, "revision": candidate["revision"], "review_tier": tier,
                      "screening_verdict": direction, "batch_id": history[-1]["batch_id"] if history else None,
                      "batch_observations": history, "dedup_parent_candidate_id": parent,
                      "dedup_parent_audit_id": parent_audit,
                      "source_index_hash": candidate.get("source_index_hash"),
                      "ontology_version": candidate.get("ontology_version")}
        result = {**annotation, "decision": decision, "workflow_state": (
            "review_completed" if decision == "auto_reject" else "manual_review"),
            "independent_review_completed": False,
            "reason_codes": ["PREFILTER_STRUCTURAL_INVALID", *issues] if issues else ["BATCH_SCREENING_" + direction.upper()]}
        prepared = None
        if (direction == "valid" and mode == "active" and allows_open_relations(admission_policy)
                and admission_policy["auto_routing_enabled"] and admission_policy["auto_accept_enabled"]):
            result.update(decision="auto_accept", workflow_state="review_completed", admission_basis="batch_screening_v2",
                          admission_policy=admission_policy, batch_screening_policy_hash=fingerprint)
            try:
                prepared = repository.prepare_batch_admission(candidate, result, history, screen.source.index,
                                                               admission_policy, span)
            except UnprocessableEntityError as exc:
                admission_fallback(candidate, history, str(exc) or "ADMISSION_REJECTED", parent=parent, children=children)
                return None
            result["admission"] = prepared["result"]
        try:
            audit_id = repository.record_batch_screening(candidate, result, {**context, **annotation},
                job_binding=job_binding, prepared_admission=prepared, explain_ineligible=True)
        except UnprocessableEntityError as exc:
            admission_fallback(candidate, history, str(exc) or "BATCH_COMMIT_NOT_APPLIED", parent=parent, children=children)
            return None
        if audit_id:
            totals["settled"] += 1
            totals["deduplicated"] += parent is not None
            totals["prefilter_rejected"] += bool(issues)
            on_result({"candidate_id": cid, "revision": candidate["revision"], "audit_id": audit_id,
                       "status": "screened", "review_tier": tier}, totals)
        else:
            admission_fallback(candidate, history, "BATCH_COMMIT_NOT_APPLIED", parent=parent, children=children)
        return audit_id

    for candidate, issues in rejected:
        if cancelled():
            return candidates, totals
        persist(candidate, "invalid", "prefilter", [], issues=issues)
    if not policy["batch"].get("enabled") or not reps or cancelled():
        for candidate in reps:
            queue_fallback(candidate, children=duplicates.get(candidate["candidate_id"], ()))
        return fallback, totals
    by_slot = {v["id"]: v for v in configured}
    slot_ids = [policy["cascade"][f"tier{i}_slot"] for i in (1, 2, 3)]
    if (len(set(slot_ids)) != 3 or not all(slot in by_slot for slot in slot_ids)
            or len({by_slot[slot]["model_family"] for slot in slot_ids}) != 3):
        raise ValueError("batch cascade requires three distinct configured model families")
    if manifest.get("candidate_contract_version") != "extraction_candidate_v4":
        for candidate in reps:
            queue_fallback(candidate, children=duplicates.get(candidate["candidate_id"], ()))
        return fallback, totals
    screen = Screening(request_repository, manifest, config, policy, [by_slot[x] for x in slot_ids],
                       execution_id if force else "batch_default", cancelled)
    with repository.connect() as connection:
        unresolved = {(row[0], row[1]): {"request_key": row[2], "batch_id": row[3], "tier": row[4]}
                      for row in connection.execute(
            """SELECT member.key,member.value,a.request_key,json_extract(a.metadata_json,'$.proposal.batch_id'),
                      json_extract(a.metadata_json,'$.proposal.tier') FROM request_attempts a
               JOIN json_each(a.metadata_json,'$.proposal.candidate_revisions') member
               WHERE a.state IN ('running','unknown')
               AND json_extract(a.metadata_json,'$.task_type') IN (?, 'candidate_batch_review_v1')
               AND json_extract(a.metadata_json,'$.proposal.run_id')=?""", (protocol.TASK_TYPE, manifest["run_id"]))}
    prepared = []
    for candidate in reps:
        cid, revision = candidate["candidate_id"], candidate["revision"]
        children = []
        for child in duplicates.get(cid, []):
            if request := unresolved.get((child["candidate_id"], child["revision"])):
                interrupted(child, request)
                continue
            child_item = screen.source.prepare(child)
            if child_item and child_item.low_risk:
                children.append(child)
            elif child_item:
                totals["low_risk_bypassed"] += 1
                queue_fallback(child, reason="BATCH_LOW_RISK_GATE")
            else:
                queue_fallback(child)
        duplicates[cid] = children
        if (cid, revision) in unresolved:
            for row in (candidate, *children):
                interrupted(row, unresolved[(cid, revision)])
            continue
        if candidate.get("human_status") == "pending" and candidate.get("import_status") == "not_queued":
            item = screen.source.prepare(candidate)
            if item and item.low_risk:
                prepared.append(item)
                continue
            if item:
                totals["low_risk_bypassed"] += 1
                queue_fallback(candidate, reason="BATCH_LOW_RISK_GATE", children=children)
                continue
        queue_fallback(candidate, children=children)

    history = defaultdict(dict)
    sampled, finished = set(), set()
    remaining = prepared
    for tier in (1, 2, 3):
        if not remaining or totals["paused"] or cancelled():
            break
        label = f"tier{tier}"
        stage = dict(groups=0, model_calls=0, model_candidates=0, average_candidates_per_call=None)
        totals["tiers"][label] = stage
        workers = policy["parallel"] if tier == 1 else policy["local_parallel"]
        for group, rows, blocked, stats in _tier_results(screen, remaining, tier, workers, cancelled):
            for key in ("model_calls", "cached_rows", "split_requests"):
                totals[key] += stats[key]
            stage["groups"] += 1
            for key in ("model_calls", "model_candidates"):
                stage[key] += stats[key]
            if stage["model_calls"]:
                stage["average_candidates_per_call"] = stage["model_candidates"] / stage["model_calls"]
            totals["paused"] |= stats["paused"]
            for item in group:
                children = duplicates.get(item.id, [])
                if cancelled():
                    continue
                if item.id in blocked:
                    for candidate in (item.candidate, *children):
                        interrupted(candidate, blocked[item.id])
                    finished.add(item.id)
                    continue
                if item.id in rows:
                    history[item.id][tier] = rows[item.id]
                records = history[item.id]
                cascade = policy["cascade"]
                if tier == 1 and _settled_direction(records, tier, False, policy):
                    probability = int(sha256_json([item.candidate["run_id"], item.id, item.candidate["revision"]])[:12], 16) / 16**12
                    if probability < cascade["audit_sample_rate"]:
                        sampled.add(item.id)
                        totals["sample_selected"] += 1
                direction = _settled_direction(records, tier, item.id in sampled, policy)
                if tier == 3 and item.id in sampled and len(records) == 3:
                    totals["sample_checked"] += 1
                    totals["sample_agreed"] += direction is not None
                if direction:
                    finished.add(item.id)
                    review_tier = (f"tier1_fast_{'accept' if direction == 'valid' else 'reject'}"
                                   if tier == 1 else f"tier{tier}_agreement")
                    observations = list(records.values())
                    span = (item.start, item.end)
                    if parent_audit := persist(item.candidate, direction, review_tier, observations, span=span,
                                               children=children):
                        for child in children:
                            persist(child, direction, review_tier, observations, parent=item.id,
                                    parent_audit=parent_audit, span=span)
            on_result(None, totals)
        remaining = [item for item in remaining if item.id not in finished]

    for item in remaining:
        queue_fallback(item.candidate, history[item.id].values(),
                       reason="STAGGERED_REVIEW_REQUIRES_STANDARD_AUDIT", children=duplicates.get(item.id, ()))
    checked = totals["sample_checked"]
    totals["sample_agreement"] = totals["sample_agreed"] / checked if checked else None
    totals["sample_alert"] = checked > 0 and totals["sample_agreement"] < policy["cascade"]["audit_min_agreement"]
    totals["paused"] |= screen.paused.is_set()
    on_result(None, totals)
    return fallback, totals
