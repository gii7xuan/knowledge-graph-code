"""Business service shared by HTTP, the standalone page, and CLI."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .feedback import FeedbackService
from .evidence_view import evidence_view
from .jobs import JobRunner
from .llm_clients import OpenAICompatibleClient
from .memory import ReviewMemory
from .ontology_guard import OntologyGuard, load_snapshot
from .orchestrator import ReviewOrchestrator
from .repository import ConflictError, NotFoundError, ReviewRepository, ValidationError, sqlite_busy
from .model_settings import validator_settings, configured_planner, create_planner_client
from .scope_policy import DEFAULT_POLICY, validate_policy
from .semantic_clarification import pending as clarification_pending
from .failure_policy import failure_display


def public_candidate(candidate, config=None):
    from .revision_patch import expression_diagnostics
    from .admission import allows_open_relations, relation_review_policy
    candidate={**candidate,**expression_diagnostics(candidate),
               'allow_open_relations': allows_open_relations(relation_review_policy(config or {}))}
    if candidate.get("fact_key_state") == "provisional":
        return {**candidate, "fact_key": None}
    if candidate.get("contract_version") != "extraction_candidate_v4":
        return {**candidate, "semantics_status": "legacy_semantics_unverified"}
    return candidate


def request_summaries(repository,votes):
    rows=[]
    for key in dict.fromkeys(v.get('request_key') for v in votes if v.get('request_key')):
        for attempt in repository.request_history(key):
            result=attempt.get('result',{})
            rows.append({**{k:attempt.get(k) for k in ('attempt_id','request_key','state','started_at','deadline_at','response_received_at','provider_request_id','usage_state')},
                         **{k:result.get(k) for k in ('model_id','input_tokens','output_tokens','latency_ms','queue_time_ms','error_code')}})
    return rows


ROOT = Path(__file__).resolve().parents[1]


class ServiceUnavailableError(RuntimeError):
    pass


class AuditModelsPaused(ServiceUnavailableError):
    def __init__(self, models):
        self.models = models
        names = '、'.join(model['model_id'] for model in models)
        super().__init__(f'审核模型 {names} 已暂停。请处理服务商账户问题后，重新检查模型。')


def load_config(path: Optional[Any] = None) -> Dict[str, Any]:
    config_path = Path(path or os.environ.get("KG_REVIEW_CONFIG", ROOT / "config" / "review_agent.json"))
    if not config_path.exists():
        example = ROOT / "config" / "review_agent.example.json"
        config_path = example if example.exists() else config_path
    if not config_path.exists():
        return {"mode": "active", "database_path": "runs/v3/review.sqlite3", "validators": [],
                "routing": {"auto_accept_enabled": False}}
    from .configuration import normalize_config
    return normalize_config(json.loads(config_path.read_text(encoding="utf-8")))


class ReviewService:
    def __init__(
        self, repository: ReviewRepository, *, config: Optional[Mapping[str, Any]] = None,
        orchestrator: Any = None, job_runner: Any = None, ontology_guard: Any = None,
    ):
        self.repository = repository
        self.config = dict(config or {})
        self.orchestrator = orchestrator
        self.job_runner = job_runner
        self.feedback = FeedbackService(repository, ontology_guard=ontology_guard,config=self.config)

    def config_status(self) -> Dict[str, Any]:
        from confidence.calibrator import load_calibrator
        from confidence.risk_policy import load_policy

        def resolved_path(value: Any) -> Optional[Path]:
            if not value:
                return None
            path = Path(value)
            return path if path.is_absolute() else ROOT / path

        slots = []
        for item in self.config.get("validators") or []:
            settings = validator_settings(item)
            model, family = settings["model"], settings["family"]
            has_api_key = bool(settings["api_key"])
            has_base_url = bool(settings["base_url"])
            slots.append({"id": item.get("id"),
                          "configured": bool(model and family and has_api_key and has_base_url),
                          "model": model, "model_identity": settings["model_identity"], "family": family, "has_api_key": has_api_key,
                          "has_base_url": has_base_url})
        calibration = self.config.get("calibration") or {}
        model_path = resolved_path(calibration.get("model_path"))
        policy_path = resolved_path(calibration.get("policy_path"))
        calibrator_ready = False
        policy_ready = False
        calibrator = None
        tiered='auto_routing_enabled' in (self.config.get('routing') or {})
        if model_path and model_path.is_file():
            try:
                calibrator = load_calibrator(str(model_path))
                calibrator_ready = bool(
                    calibrator.ready and calibrator.feature_schema_version == calibration.get(
                        "feature_schema_version", "review_features_v3"
                    )
                )
                from .batch import versions_for
                versions = versions_for(self.config)
                strategy=self.config.get('planner') or {}
                versions['configured_strategy']=strategy.get('strategy','deterministic')
                versions['executed_strategy']='llm_react' if strategy.get('enabled') and strategy.get('strategy')=='llm_react' else 'deterministic'
                from .memory_scope import resolve_scope,scope_hash
                versions['memory_scope_hash']=scope_hash(resolve_scope(self.config))
                calibrator_ready = calibrator_ready and not calibrator.compatibility_reasons(versions,
                    feature_schema_version=calibration.get('feature_schema_version','review_features_v3'))
            except Exception:
                calibrator_ready = False
        if policy_path and policy_path.is_file():
            try:
                policy=load_policy(str(policy_path))
                policy_ready = bool(policy.ready)
                if tiered:
                    policy_ready=bool(policy_ready and calibrator_ready and calibrator
                        and policy.policy.get('calibrator_artifact_sha256')==calibrator.artifact_sha256
                        and policy.policy.get('feature_schema_version')==calibrator.feature_schema_version)
            except Exception:
                policy_ready = False
        consensus = self.config.get("consensus") or {}
        planner = self.config.get("planner") or {}
        planner_connection = configured_planner(self.config)
        configured_strategy = planner.get("strategy", "deterministic")
        planner_ready = bool(planner.get("enabled") and all(planner_connection.get(k)
            for k in ("model", "family", "api_key", "base_url")))
        latest_strategy = None
        try:
            with self.repository.connect() as connection:
                row = connection.execute("SELECT context_json FROM audit_runs ORDER BY created_at DESC,rowid DESC LIMIT 1").fetchone()
                if row:
                    latest_strategy = json.loads(row["context_json"]).get("executed_strategy")
        except Exception:
            pass
        configured_slots = [item for item in slots if item["configured"]]
        distinct_families = len({item["family"] for item in configured_slots})
        distinct_slot_ids = len({item["id"] for item in configured_slots if item.get("id")})
        distinct_models = len({item["model_identity"] for item in configured_slots})
        committee_size = int(consensus.get("committee_size", 4))
        required_votes = int(consensus.get("required_votes", 3))
        minimum_families = int(consensus.get("minimum_distinct_families", 3))
        committee_ready = (
            committee_size >= 1
            and 1 <= required_votes <= committee_size
            and 1 <= minimum_families <= committee_size
            and len(configured_slots) == committee_size
            and distinct_slot_ids == len(configured_slots)
            and distinct_families >= minimum_families
            and distinct_models == committee_size
        )
        return {
            "mode": self.config.get("mode", "active"),
            "validator_contract_version": self.config.get('validator_contract_version'),
            "field_spec_version": ('review_fields_v1' if self.config.get('validator_contract_version') == 'validator_response_v8' else None),
            "revision_loop_version": "revision_loop_v1",
            "scope_policy": validate_policy(self.config.get('scope_policy') or DEFAULT_POLICY),
            "planner_failure_policy": (self.config.get('planner') or {}).get('failure_policy'),
            "dispute_review_enabled": bool(self.config.get('validator_contract_version')=='validator_response_v8' and (self.config.get('dispute_review') or {}).get('enabled')),
            "ontology_context_mode": ('dynamic_subset' if self.config.get('validator_contract_version')in {'validator_response_v6_3','validator_response_v7','validator_response_v8'}
                                      else 'legacy_full_catalog'),
            "mapping_preflight_enabled": bool(self.config.get('validator_contract_version') in {'validator_response_v7','validator_response_v8'}
                                              and (self.config.get('mapping_preflight') or {}).get('enabled')),
            "planner_strategy": (self.config.get("planner") or {}).get("strategy", "deterministic"),
            "configured_strategy": configured_strategy, "last_executed_strategy": latest_strategy,
            "planner_ready": planner_ready, "planner_model": planner_connection["model"],
            "planner_family": planner_connection["family"], "planner_readiness_scope": "configuration_only_not_live_health",
            "validators": slots,
            "committee_ready": committee_ready, "distinct_model_families": distinct_families,
            "calibrator_ready": calibrator_ready,
            "policy_ready": policy_ready,
            "auto_accept_enabled": bool((self.config.get("routing") or {}).get("auto_accept_enabled", False)),
            "batch_review_enabled": bool((self.config.get("batch_review") or {}).get("enabled")),
            "batch_review_contract": (self.config.get("batch_review") or {}).get("contract_version"),
            "manual_fact_confirmation_enabled": True,
        }

    def runs(self, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        page, page_size = max(1, int(page)), min(100, max(1, int(page_size)))
        items = self.repository.list_runs(limit=page_size, offset=(page - 1) * page_size)
        return {"items": items, "page": page, "page_size": page_size}

    def queue_items(self, run_id, *, status=None, relation_id=None, page=1, page_size=20,
                    workflow_state=None, decision_filter=None):
        """Queue summaries never load proposal payloads, evidence or revision history."""
        page, page_size = max(1, int(page)), min(100, max(1, int(page_size)))
        self.repository.get_run(run_id)
        total = self.repository.count_candidates(run_id, human_status=status, relation_id=relation_id,
            workflow_state=workflow_state, decision_filter=decision_filter)
        candidates = self.repository.list_candidates(run_id, human_status=status, relation_id=relation_id,
            workflow_state=workflow_state, decision_filter=decision_filter, limit=page_size, offset=(page-1)*page_size)
        if not candidates:
            return {'items': [], 'total': total, 'page': page, 'page_size': page_size}
        with self.repository.connect() as connection:
            ids = [item['candidate_id'] for item in candidates]
            decisions = {}
            for row in connection.execute('SELECT candidate_id,decision_json FROM decisions WHERE active=1 AND candidate_id IN (' + ','.join('?' for _ in ids) + ') ORDER BY decision_version DESC', ids):
                decisions.setdefault(row['candidate_id'], json.loads(row['decision_json']))
            audits = connection.execute('SELECT audit_id,candidate_id,revision,status FROM audit_runs WHERE candidate_id IN (' + ','.join('?' for _ in ids) + ') ORDER BY created_at DESC,rowid DESC', ids).fetchall()
            latest = {}
            by_id = {}
            for audit in audits:
                latest.setdefault(audit['candidate_id'], audit)
                by_id[audit['audit_id']] = audit
            rows = []
            for item in candidates:
                decision = decisions.get(item['candidate_id'])
                audit = by_id.get((decision or {}).get('audit_id')) if (decision or {}).get('audit_id') else latest.get(item['candidate_id'])
                tally = {'accept': 0, 'total': 0}
                if audit and audit['revision'] == item['revision']:
                    if (decision or {}).get('selected_proposal_digest'):
                        selected_round = decision.get('selected_round_id')
                        digest = decision['selected_proposal_digest']
                    else:
                        proposal = connection.execute('SELECT round_id,proposal_digest FROM proposals WHERE audit_id=? ORDER BY round_id DESC LIMIT 1', (audit['audit_id'],)).fetchone()
                        selected_round, digest = (proposal['round_id'], proposal['proposal_digest']) if proposal else (None, None)
                    votes = connection.execute('SELECT verdict,response_status FROM validator_votes WHERE audit_id=? AND round_id=? AND proposal_digest=?', (audit['audit_id'], selected_round, digest)).fetchall()
                    tally = {'accept': sum(v['verdict'] == 'valid' and v['response_status'] == 'ok' for v in votes), 'total': len(votes)}
                triple = item.get('triple') or item
                rows.append({**{key: item.get(key) for key in ('candidate_id', 'run_id', 'revision', 'row_version', 'workflow_state', 'human_status', 'import_status')},
                    'triple': {key: triple.get(key) for key in ('head', 'relation', 'relation_id', 'relation_label', 'surface_relation', 'normalized_relation', 'normalization_source', 'tail', 'value')},
                    'latest_decision': {key: decision.get(key) for key in (
                        'final_decision', 'decision', 'workflow_state', 'screening_verdict')} if decision else None,
                    'audit_status': audit['status'] if audit and audit['revision'] == item['revision'] else None,
                    'vote_tally': tally})
        return {'items': rows, 'total': total, 'page': page, 'page_size': page_size}

    def items(
        self, run_id: str, *, status: Optional[str] = None, relation_id: Optional[str] = None,
        page: int = 1, page_size: int = 20, workflow_state: Optional[str] = None,
        decision_filter: Optional[str] = None, candidate_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        page, page_size = max(1, int(page)), min(100, max(1, int(page_size)))
        self.repository.get_run(run_id)
        if candidate_id:
            item = self.repository.get_candidate(candidate_id)
            if item['run_id'] != run_id:
                raise ValidationError('candidate does not belong to the requested run')
            items, total = [item], 1
        else:
            total = self.repository.count_candidates(
                run_id, human_status=status, relation_id=relation_id, workflow_state=workflow_state,
                decision_filter=decision_filter,
            )
            items = self.repository.list_candidates(
                run_id, human_status=status, relation_id=relation_id, workflow_state=workflow_state,
                decision_filter=decision_filter,
                limit=page_size, offset=(page - 1) * page_size,
            )
        summaries = []
        for item in items:
            decision = self.repository.latest_decision(item["candidate_id"])
            try:
                audit = self.repository.get_audit(item["candidate_id"], (decision or {}).get("audit_id"))
                if int(audit["revision"]) != int(item["revision"]):
                    audit = None
            except NotFoundError:
                audit = None
            selected = None
            if audit and decision and decision.get("selected_proposal_digest"):
                selected = next((r for r in audit["rounds"] if r["round_id"] == decision.get("selected_round_id")
                                 and r["proposal_digest"] == decision["selected_proposal_digest"]), None)
            # Unfinished/history remains inspectable, but is not an authoritative decision bundle.
            displayed = selected or ((audit or {}).get("rounds") or [{}])[-1]
            displayed_votes = [v for v in (audit or {}).get("votes", []) if v["round_id"] == displayed.get("round_id")
                               and v.get("proposal_digest") == displayed.get("proposal_digest")]
            from .review_axes import display_axes
            from .revision_loop import history
            with self.repository.connect() as connection:revision_loop=history(connection,item['candidate_id'])
            from .review_observability import outcome
            from .consensus import Committee
            members=displayed.get('committee_members') or []
            thresholds=displayed.get('committee_policy') or {}
            derived_context={**(audit or {}).get('context',{}),'final_gaps':displayed.get('gaps') or {}}
            if audit and members and derived_context.get('resolution_snapshots_enabled'):
                from .resolution_recovery import project_context
                derived_context=project_context(self.repository,audit,Committee([m['id'] for m in members],
                    thresholds.get('required_votes',len(members)),thresholds.get('minimum_distinct_families',len(members)),weighting_policy=thresholds.get('vote_weighting')))
            diagnostic=outcome(displayed,displayed_votes,Committee([m['id'] for m in members],
                thresholds.get('required_votes',len(members)),thresholds.get('minimum_distinct_families',len(members)),weighting_policy=thresholds.get('vote_weighting')),
                audit_status=audit['status'],context=derived_context,decision=decision) if audit and members else None
            from .resolution_state import display_projection
            displayed_axes,pending_actions=display_projection(decision if selected else None,diagnostic,derived_context)
            summaries.append({**public_candidate(item, self.config), "latest_decision": decision,
                              "audit_summary": None if audit is None else {
                                  "audit_id": audit["audit_id"], "status": audit["status"],
                                  'review_completion_status':audit['context'].get('review_completion_status','legacy_unclassified'),
                                  'independent_review_completed':bool(audit['context'].get('independent_review_completed',False)),
                                  'review_tier': audit['context'].get('review_tier'),
                                  'screening_verdict': audit['context'].get('screening_verdict'),
                                  "calibrated_probability": audit["calibrated_probability"],
                                  "calibration_status": audit["calibration_status"],
                                  "rounds": len(audit["rounds"]), "votes": displayed_votes,
                                  "authoritative_selection": selected is not None,
                                  "review_axes": displayed_axes,
                                  "review_outcome": diagnostic,
                                  "pending_actions": pending_actions,
                                  "mapping_preflight": displayed.get('mapping_preflight'),
                                  "field_spec": displayed.get('field_spec'),
                                  "field_standardization": displayed.get('field_standardization'),
                                  "revision_loop": revision_loop,
                                  "scope_policy": displayed.get('review_scope_policy') or (audit['context'].get('admission_policy') or {}).get('scope_policy'),
                                  "failure_handling": failure_display(audit['context']),
                                  "semantic_clarifications": [note for v in displayed_votes if (note:=clarification_pending(v))],
                                  "dispute_report": displayed.get('consensus',{}).get('dispute_report'),
                                  "source_support_consensus": ((decision or {}) if selected else displayed.get("consensus") or {}).get("source_support_consensus", {}),
                                  "admission_consensus": ((decision or {}) if selected else displayed.get("consensus") or {}).get("admission_consensus", {}),
                                  "issue_history": audit["context"].get("issue_history", []), "issue_events": audit["issue_events"],
                                  "revision": audit["revision"], "versions": audit["context"],
                                  "final_round_id": displayed.get("round_id"),
                                  "selected_round_id": displayed.get("round_id"),
                                  "selected_proposal_digest": displayed.get("proposal_digest"),
                                  "selected_evidence_hash": (displayed.get("evidence_bundle") or {}).get("evidence_hash"),
                                  "evidence_bundle": displayed.get("evidence_bundle", {}),
                                  "evidence_view": evidence_view(
                                      displayed.get('evidence_bundle', {}), displayed_votes,
                                      authoritative=selected is not None and (decision or {}).get('source_support_result')=='supported'),
                                  "gaps": displayed.get("gaps", {}),
                                  "ontology_check": displayed.get("ontology_check", {}),
                                  "planner_steps": [{k: v for k, v in step.items() if k != "attempts"}
                                                    for step in audit["planner_steps"]],
                                  "tool_calls": [{k: v for k, v in call.items() if k in {
                                      "tool_call_id", "step_no", "tool", "status", "error", "new_evidence_count",
                                      "scope", "arguments", "validation"}} for call in audit["tool_calls"]],
                                  "configured_strategy": audit["context"].get("configured_strategy", "deterministic"),
                                  "executed_strategy": audit["context"].get("executed_strategy", "historical_unrecorded"),
                                  "stop_reason": audit["context"].get("agent_stop_reason"),
                                  "unresolved_issues": audit["context"].get("unresolved_issues", []),
                                  "agent_budget": audit["context"].get("agent_budget"),
                                  "revision_drafts": audit["context"].get("revision_drafts", []),
                                  'expression_complete':public_candidate(item)['expression_complete'],
                                  'blocking_fields':public_candidate(item)['blocking_fields'],
                                  'raw_source_support_votes':[{k:v.get(k) for k in ('voter_id','model_id','source_support','response_status')} for v in displayed_votes],
                                  'request_failures':[{k:v.get(k) for k in ('voter_id','model_id','error_code','error','outcome_unknown','request_key','attempt_id')} for v in displayed_votes if v.get('response_status')!='ok'],
                                  'request_attempts':request_summaries(self.repository,displayed_votes),
                              }})
        return {"items": summaries, "total": total, "page": page, "page_size": page_size}

    def summary(self, run_id: str) -> Dict[str, Any]:
        self.repository.get_run(run_id)
        with self.repository.connect() as connection:
            workflows = connection.execute("SELECT workflow_state,COUNT(*) AS count FROM candidates WHERE run_id=? GROUP BY workflow_state", (run_id,)).fetchall()
            rows = connection.execute(
                "SELECT human_status, import_status, COUNT(*) AS count FROM candidates WHERE run_id=? GROUP BY human_status, import_status",
                (run_id,),
            ).fetchall()
            routes = connection.execute(
                """SELECT d.final_decision, COUNT(*) AS count FROM decisions d JOIN candidates c
                   ON c.latest_decision_id=d.decision_id WHERE c.run_id=? GROUP BY d.final_decision""",
                (run_id,),
            ).fetchall()
            relations = connection.execute(
                """SELECT COALESCE(json_extract(r.candidate_json, '$.triple.relation_id'),
                          json_extract(r.candidate_json, '$.relation_id'), '(unmapped)') AS relation,
                          COUNT(*) AS count
                   FROM candidates c JOIN candidate_revisions r
                   ON r.candidate_id=c.candidate_id AND r.revision=c.current_revision
                   WHERE c.run_id=? GROUP BY relation ORDER BY count DESC, relation""",
                (run_id,),
            ).fetchall()
            completion_rows=connection.execute("""SELECT COALESCE(json_extract(a.context_json,'$.review_completion_status'),'unclassified') AS completion,COUNT(*) AS count
                FROM candidates c LEFT JOIN decisions d ON d.decision_id=c.latest_decision_id
                LEFT JOIN audit_runs a ON a.audit_id=d.audit_id WHERE c.run_id=? GROUP BY completion""",(run_id,)).fetchall()
        human = Counter()
        imports = Counter()
        for row in rows:
            human[row["human_status"]] += row["count"]
            imports[row["import_status"]] += row["count"]
        return {
            "run_id": run_id,
            "human_status": human,
            "task_scope_policy": self.config.get('scope_policy'),
            "planner_failure_policy": (self.config.get('planner') or {}).get('failure_policy'),
            "import_status": imports,
            "workflow_states": {row["workflow_state"]: row["count"] for row in workflows},
            "routes": {row["final_decision"]: row["count"] for row in routes},
            'review_completion':{row['completion']:row['count'] for row in completion_rows},
            "total": sum(row["count"] for row in rows),
            "pending": human.get("pending", 0), "accepted": human.get("accepted", 0),
            "rejected": human.get("rejected", 0), "deferred": human.get("deferred", 0),
            "filtered": sum(row["count"] for row in rows),
            "groups": [{"relation": row["relation"], "count": row["count"]} for row in relations],
        }

    def evidence_context(self, evidence_id: str, *, before: int = 1, after: int = 1,
                         audit_id: Optional[str] = None, round_id: Optional[int] = None) -> Dict[str, Any]:
        from evidence.verification import verify_evidence_bundle, make_evidence_bundle
        before, after = min(5, max(0, int(before))), min(5, max(0, int(after)))
        with self.repository.connect() as connection:
            rows = connection.execute(
                """SELECT p.proposal_json, a.candidate_id, a.revision FROM proposals p
                   JOIN audit_runs a ON a.audit_id=p.audit_id
                   WHERE (? IS NULL OR a.audit_id=?) AND (? IS NULL OR p.round_id=?)
                   ORDER BY p.created_at DESC, p.round_id DESC""",
                (audit_id, audit_id, round_id, round_id),
            ).fetchall()
        selected = None
        candidate_id = None
        for row in rows:
            proposal = json.loads(row["proposal_json"])
            selected = next((item for item in (proposal.get("evidence_bundle") or {}).get("items", [])
                             if item.get("evidence_id") == evidence_id), None)
            if selected:
                candidate_id = row["candidate_id"]
                revision = row["revision"]
                break
        if selected is None:
            raise NotFoundError(f"evidence not found: {evidence_id}")
        candidate = self.repository.get_revision(candidate_id, revision)
        manifest = self.repository.get_run(candidate["run_id"])
        context = []
        document_path = manifest.get("document_path")
        status = "source_missing"
        if document_path and Path(document_path).exists():
            from document.hierarchy_index import load_document_index
            document = load_document_index(document_path, manifest.get("source_index_hash"),
                                           require_verified=candidate.get("contract_version") == "extraction_candidate_v4")
            verified = verify_evidence_bundle(make_evidence_bundle([selected], []), document, candidate)
            selected = (verified["items"] or verified["rejected_items"])[0]
            status = "exact" if selected["anchor_valid"] else selected["anchor_status"]
            chunk = next((item for item in document.get("chunks", [])
                          if item.get("chunk_id") == selected.get("chunk_id")), None)
            if chunk and selected["anchor_valid"]:
                if document.get("schema_version") == "document_index_v3":
                    from evidence.hierarchical_retriever import context_sentences
                    context = context_sentences(document, selected, before, after)
                    return {"evidence": selected, "context": context, "before": before, "after": after,
                            "status": status, "audit_id": proposal["audit_id"], "round_id": proposal["round_id"]}
                sentences = chunk.get("sentences") or []
                start = selected.get("chunk_start") if selected.get("offset_basis") == "canonical_document" else selected["start"]
                end = selected.get("chunk_end") if selected.get("offset_basis") == "canonical_document" else selected["end"]
                covered = [i for i, s in enumerate(sentences) if s["start"] < end and s["end"] > start]
                context = sentences[max(0, covered[0] - before):covered[-1] + after + 1] if covered else [
                    {"text": selected["quote"], "start": start, "end": end}]
        else:
            selected = {**selected, "anchor_valid": False, "anchor_status": "source_missing"}
        return {"evidence": selected, "context": context, "before": before, "after": after,
                "status": status, "audit_id": proposal["audit_id"], "round_id": proposal["round_id"]}

    def candidate(self, candidate_id: str, revision: Optional[int] = None, *, include_review=False) -> Dict[str, Any]:
        candidate = self.repository.get_candidate(candidate_id) if revision is None else self.repository.get_revision(candidate_id, revision)
        if include_review and revision is None:
            candidate = self.items(candidate['run_id'], candidate_id=candidate_id, page_size=1)['items'][0]
        return {"candidate": public_candidate(candidate, self.config), "latest_decision": self.repository.latest_decision(candidate_id)}

    def audit(self, candidate_id: str, audit_id: Optional[str] = None) -> Dict[str, Any]:
        audit = self.repository.get_audit(candidate_id, audit_id)
        decision = self.repository.latest_decision(candidate_id) or {}
        selected = next((r for r in audit.get('rounds', []) if r.get('proposal_digest') == decision.get('selected_proposal_digest') and r.get('round_id') == decision.get('selected_round_id')), None) if decision.get('audit_id') == audit.get('audit_id') and decision.get('revision') == audit.get('revision') else None
        current = selected or next(iter(reversed(audit.get('rounds', []))), {})
        votes = [v for v in audit.get('votes', []) if v.get('round_id') == current.get('round_id') and v.get('proposal_digest') == current.get('proposal_digest')]
        normalized = []
        for vote in votes:
            reason = vote.get('concise_reason') or vote.get('rationale') or vote.get('explanation') or next((i.get('message') or i.get('note') for i in vote.get('issues', []) if isinstance(i, dict)), '')
            normalized.append({**vote, 'display_name': vote.get('display_name') or vote.get('model_id') or vote.get('voter_id'), 'family': vote.get('family') or vote.get('model_family'), 'verdict': {'valid': 'accept', 'invalid': 'reject', 'uncertain': 'abstain'}.get(vote.get('admission_recommendation') or vote.get('verdict'), vote.get('admission_recommendation') or vote.get('verdict') or 'abstain'), 'summary_reason': re.sub(r'\s+', ' ', str(reason))[:90], 'tokens': vote.get('tokens') if vote.get('tokens') is not None else (vote.get('usage') or {}).get('total_tokens', (vote.get('input_tokens') or 0) + (vote.get('output_tokens') or 0)), 'axes': vote.get('axes') or vote.get('review_axes') or {}})
        from .review_axes import display_axes
        selection = {'audit_id':audit.get('audit_id'),'revision':audit.get('revision'),
            'selected_round_id':current.get('round_id'),'selected_proposal_digest':current.get('proposal_digest'),
            'selected_evidence_hash':(current.get('evidence_bundle') or {}).get('evidence_hash')}
        return {**audit, 'selection':selection, 'committee_votes': normalized, 'escalation_reasons': current.get('escalation_reasons') or decision.get('escalation_reasons') or audit.get('context', {}).get('unresolved_issues') or [], 'axes': display_axes(decision) if selected else current.get('review_axes', {}), 'evidence_bundle': current.get('evidence_bundle', {}), 'authoritative_selection': selected is not None}

    def decide(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        request = {**dict(payload), "reviewer": self.config.get("local_operator", "local_operator")}
        if "labels" not in request and isinstance(request.get("annotation"), dict):
            request["labels"] = request["annotation"]
        candidate = self.repository.get_candidate(str(request.get("candidate_id") or ""))
        if request.get("run_id") and str(request["run_id"]) != candidate["run_id"]:
            raise ValidationError("candidate does not belong to the requested run")
        return self.feedback.submit(request)

    def import_annotation(self, payload):
        from .annotation_store import save_annotation
        candidate=self.repository.get_revision(str(payload.get('candidate_id') or ''),int(payload.get('revision') or 0))
        audit=self.repository.get_audit(candidate['candidate_id'],str(payload.get('audit_id') or ''))
        proposal=next((p for p in audit['rounds'] if p.get('proposal_digest')==payload.get('proposal_digest') and
            p.get('evidence_bundle',{}).get('evidence_hash')==payload.get('evidence_hash')),None)
        if proposal is None: raise ValidationError('annotation requires exact frozen proposal and evidence package')
        try:
            from .admission import load_admission_artifacts
            release,_=load_admission_artifacts(self.repository,candidate)
            adjudication=dict(payload.get('adjudication') or {})
            adjudication['observed_supporting_evidence_ids']=sorted({eid for v in audit['votes']
                if v.get('proposal_digest')==proposal['proposal_digest'] and v.get('response_status')=='ok'
                for eid in v.get('supporting_evidence_ids',[])})
            annotation=save_annotation(self.repository,payload.get('raw_annotation') or {},candidate,proposal,adjudication,release.ontology)
            from .experience import learn_annotation
            try:learning=learn_annotation(self.config,candidate,proposal,annotation)
            except Exception as exc:
                logging.getLogger(__name__).warning('Annotation experience learning failed for candidate %s',
                    candidate['candidate_id'],exc_info=True)
                learning={'status':'experience_write_failed','error':str(exc),'annotation_saved':True}
            if learning['status']!='disabled':
                self.repository.update_audit_context(audit['audit_id'],{'annotation_experience_learning':learning})
            if annotation.get('adjudication_status')=='resolved':
                from .reliability_store import update_from_feedback
                update=update_from_feedback(self.config,self.repository,{
                    'event_id':'ann_'+annotation['annotation_hash'],'candidate_id':candidate['candidate_id'],
                    'revision':candidate['revision'],'audit_id':audit['audit_id'],
                    'label_source':'human_confirmed','labels':annotation['adjudicated_label'],
                },sample_source='structured_annotation',proposal_digest=proposal['proposal_digest'])
                self.repository.update_audit_context(audit['audit_id'],{'annotation_reliability_update':update})
                annotation={**annotation,'reliability_update':update}
            return annotation
        except ValueError as exc: raise ValidationError(str(exc)) from exc

    def paused_audit_models(self):
        from .cli import _configured_validators
        from .request_execution import service_key

        paused = []
        for voter in _configured_validators(self.config):
            record = self.repository.service_pause(service_key(voter))
            if record:
                reason = json.loads(record['reason_json'])
                paused.append((voter, {
                    'model_id': voter['model_id'],
                    'http_status': reason.get('http_status'),
                    'reason_code': reason.get('error_code') or reason.get('reason_code'),
                }))
        return paused

    def check_paused_audit_models(self):
        from .recovery_service import probe_services

        paused = self.paused_audit_models()
        for voter, model in paused:
            try:
                probe_services(self.repository, [voter])
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if status == 402:
                    raise AuditModelsPaused([{**model, 'http_status': 402, 'reason_code': 'INSUFFICIENT_BALANCE'}]) from exc
                raise ServiceUnavailableError(
                    f"审核模型 {model['model_id']} 未通过可用性检查，请检查服务配置后重试。"
                ) from exc
        return {'checked': [model['model_id'] for _, model in paused]}

    def require_audit_models(self):
        models = [model for _, model in self.paused_audit_models()]
        if models:
            raise AuditModelsPaused(models)

    def resume_audit_job(self, job_id):
        job = self.repository.get_job(job_id)
        if job['job_type'] != 'audit' or job['status'] != 'paused':
            raise ConflictError('该审核任务无法继续')
        self.require_audit_models()
        job = self.repository.resume_job(job_id, '用户从工作台继续批量审核')
        if self.job_runner is not None:
            self.job_runner.wake()
        return job

    def create_audit_job(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        run_id = str(payload.get("run_id") or "")
        if not run_id:
            raise ValidationError("run_id is required")
        self.repository.get_run(run_id)
        for candidate_id in payload.get("candidate_ids") or []:
            if self.repository.get_candidate(str(candidate_id))["run_id"] != run_id:
                raise ValidationError("candidate does not belong to the requested run")
        requested_mode = payload.get("mode") or self.config.get("mode", "active")
        payload = {**dict(payload), "mode": requested_mode, "force": bool(payload.get("force", False))}
        payload.pop("resumed_screening_execution_id", None)
        if prior_id := payload.get("resume_after_screening_job_id"):
            prior = self.repository.get_job(str(prior_id))
            prior_args, progress = prior["payload"], prior["progress"]
            paused = progress.get("pause_reason") or {}
            resumed = progress.get("resumed_screening") or {}
            screened = bool(progress.get("screening")) or (
                bool(prior_args.get("resumed_screening_execution_id"))
                and resumed.get("job_id") == prior_args.get("resume_after_screening_job_id")
                and resumed.get("execution_id") == prior_args["resumed_screening_execution_id"])
            selected = set(payload.get("candidate_ids") or ())
            if (prior["job_type"] != "audit" or prior["status"] not in {"paused", "cancelled"}
                    or prior_args.get("run_id") != run_id or prior_args.get("mode") != requested_mode
                    or progress.get("phase") != "candidate_review" or not screened
                    or paused.get("reason_code") != "OPERATOR_MODE_SWITCH_DRAINED"
                    or paused.get("in_flight_audits") != 0 or paused.get("in_flight_requests") != 0
                    or not progress.get("execution_id") or not selected
                    or not selected <= set(prior_args.get("candidate_ids") or ())):
                raise ValidationError("resume requires an explicitly selected subset of a drained, screened audit batch")
            payload["resumed_screening_execution_id"] = progress["execution_id"]
        parallel = payload.get("max_parallel_candidates")
        configured_parallel = int((self.config.get("budget") or {}).get("max_parallel_candidates", 2))
        if parallel is not None and (type(parallel) is not int or not 1 <= parallel <= configured_parallel):
            raise ValidationError(f"max_parallel_candidates must be between 1 and {configured_parallel}")
        if requested_mode == "active":
            status = self.config_status()
            missing = [
                key for key in ("committee_ready", "calibrator_ready", "policy_ready")
                if not status[key]
            ]
            routing = self.config.get('routing') or {}
            if routing.get('auto_routing_enabled') and routing.get('cold_start_fallback_enabled'):
                missing = [key for key in missing if key == 'committee_ready']
            if missing:
                raise ServiceUnavailableError("active review is unavailable: " + ", ".join(missing))
        self.require_audit_models()
        if self.job_runner is None:
            return self.repository.create_job("audit", payload)
        return self.job_runner.submit(dict(payload))

    def create_reaudit_job(
        self, candidate_id: str, payload: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        candidate = self.repository.get_candidate(candidate_id)
        request = {**dict(payload or {}), "run_id": candidate["run_id"],
                   "candidate_ids": [candidate_id], "force": True}
        return self.create_audit_job(request)

    def execute_audit_job(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        if payload.get('_job_type') == 'auto_revise':
            from .auto_revision import execute_auto_revision
            return execute_auto_revision(self,payload)
        if payload.get('review_action'):
            from .review_actions import execute
            return execute(self,payload)
        if payload.get("_job_type") == "ontology_extension":
            from ontology_review.service import OntologyReviewService
            return OntologyReviewService(self).execute(payload)
        from .batch import run_review_batch

        job_id = payload.get("_job_id")
        fence={'owner':payload.get('_job_owner'),'lease_token':payload.get('_job_lease_token')}
        effective_config = {**self.config, "mode": payload.get("mode") or self.config.get("mode", "active")}
        if (parallel := payload.get("max_parallel_candidates")) is not None:
            effective_config['budget'] = {**(self.config.get('budget') or {}), 'max_parallel_candidates': parallel}
        if payload.get("resumed_screening_execution_id"):
            effective_config.update(prefilter={"enabled": False},
                batch_review={"enabled": False},
                _resumed_screening={"job_id": payload["resume_after_screening_job_id"],
                                    "execution_id": payload["resumed_screening_execution_id"]})
            effective_config["budget"] = {**(effective_config.get("budget") or {}),
                "max_validation_rounds": (self.config.get("batch_review") or {}).get("fallback_validation_rounds", 1)}
        if payload.get('auto_recheck'):
            ids = payload.get('candidate_ids') or []
            candidate = self.repository.get_candidate(ids[0]) if len(ids) == 1 else {}
            if not candidate or candidate['revision'] != payload.get('target_revision'):
                return {'status':'superseded','completed':0}
            effective_config['planner'] = {**effective_config.get('planner',{}),'enabled':False,'strategy':'deterministic'}
            effective_config.update(prefilter={'enabled':False},batch_review={'enabled':False})
            if (candidate.get('revision_provenance') or {}).get('source_only'):
                for key in ('ontology_guard', 'ontology_alignment', 'mapping_preflight',
                            'ontology_extension', 'synonym_normalization'):
                    effective_config[key] = {**(effective_config.get(key) or {}), 'enabled': False}

        def publish_progress(progress):
            try:
                self.repository.heartbeat_job(str(job_id), progress, **fence)
            except sqlite3.OperationalError as exc:
                if not sqlite_busy(exc):
                    raise
                logging.getLogger(__name__).warning("Review progress could not acquire the SQLite writer for %s", job_id)

        def cancel_requested():
            with self.repository.connect() as connection:
                row = connection.execute("SELECT cancel_requested FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                return row is None or bool(row[0])

        return run_review_batch(self.repository, str(payload.get("run_id") or ""), effective_config,
            job_id=job_id,job_binding={'job_id':job_id,**fence} if job_id else None,
            candidate_ids=payload.get("candidate_ids"), force=bool(payload.get("force", False)),
            limit=payload.get("limit"), status_file=payload.get("status_file"),
            on_progress=publish_progress if job_id else None,
            should_cancel=cancel_requested if job_id else None)

    def create_planner_client(self):
        return create_planner_client(self.config)

    def job(self, job_id: str) -> Dict[str, Any]:
        from workbench_catalog import elapsed
        job = self.repository.get_job(job_id)
        running = job['status'] in {'queued', 'running'}
        seconds = elapsed(job['created_at'], None if running else job['updated_at'])
        progress = job.get('progress') or {}
        done = progress.get('completed', 0)
        total = progress.get('total') or len(job['payload'].get('candidate_ids') or [])
        preserved = int(job['payload'].get('resumed_completed') or 0)
        policy = self.config.get('consensus') or {}
        run_id = job.get('payload', {}).get('run_id')
        from workbench_catalog import BookCatalog
        counts = BookCatalog(ROOT, ROOT / 'mdfiles', self).review_counts([run_id]) if run_id else {}
        counts.pop('total', None)
        counts = {**dict.fromkeys(('auto_accept', 'auto_revise', 'manual_review', 'rejected'), 0), **counts}
        counts['rejected'] += counts.get('auto_reject', 0) + counts.get('human_reject', 0)
        if job['job_type'] == 'audit' and job['status'] == 'paused':
            job['paused_models'] = [model for _, model in self.paused_audit_models()]
        return {**job, 'running': running, 'run_id': run_id, 'elapsed_sec': seconds,
                'eta_sec': max(0, total - done) * seconds / done if running and done and total else None,
                'progress': {**progress, 'total': total + preserved, 'completed': done + preserved,
                             'resumed_completed': preserved},
                'committee_policy': {k: policy.get(k) for k in ('committee_size', 'required_votes', 'minimum_distinct_families')},
                'counts': counts}

    def audit_jobs_overview(self):
        """Lightweight status for the latest audit of every active or recent run."""
        with self.repository.connect() as connection:
            rows = connection.execute("""
                WITH audit_jobs AS (
                    SELECT job_id, status, updated_at, progress_json,
                           json_extract(payload_json, '$.run_id') AS run_id,
                           json_array_length(payload_json, '$.candidate_ids') AS requested,
                           json_extract(payload_json, '$.resumed_completed') AS preserved
                    FROM jobs WHERE job_type='audit'
                      AND COALESCE(json_extract(payload_json,'$.auto_recheck'),0)=0
                ), ranked AS (
                    SELECT *, row_number() OVER (
                        PARTITION BY run_id
                        ORDER BY (status IN ('running', 'queued')) DESC, updated_at DESC, job_id DESC
                    ) AS position FROM audit_jobs WHERE run_id IS NOT NULL
                )
                SELECT job_id, status, run_id, progress_json, requested, preserved
                FROM ranked WHERE position=1 AND (
                    status IN ('running', 'queued') OR updated_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-1 day')
                )
                ORDER BY (status IN ('running', 'queued')) DESC, updated_at DESC
            """).fetchall()
            active_revisions = {}
            if rows:
                run_ids = tuple(row['run_id'] for row in rows)
                slots = ','.join('?' for _ in run_ids)
                active_revisions = {
                    row['run_id']: {key: row[key] for key in ('pending', 'working', 'rechecking')}
                    for row in connection.execute(f"""
                        SELECT c.run_id,
                            sum(t.status='auto_revision_pending') AS pending,
                            sum(t.status IN ('auto_revision_drafting','auto_revision_approving','auto_revision_ready_to_apply')) AS working,
                            sum(CASE WHEN j.status IN ('queued','running','paused') THEN 1 ELSE 0 END) AS rechecking
                        FROM auto_revision_tasks t JOIN candidates c USING(candidate_id)
                        LEFT JOIN jobs j ON j.job_id=t.recheck_task_id
                        WHERE c.run_id IN ({slots}) GROUP BY c.run_id
                    """, run_ids)
                }
        fields = ('phase', 'scanned', 'selected', 'completed', 'failed', 'interrupted', 'skipped')
        items = []
        for row in rows:
            progress = json.loads(row['progress_json'])
            preserved = row['preserved'] or 0
            items.append({'job_id': row['job_id'], 'run_id': row['run_id'], 'status': row['status'],
                          'auto_revision': active_revisions.get(row['run_id'], {}),
                          'progress': {key: progress[key] for key in fields if key in progress} |
                                      {'total': (progress.get('total') or row['requested'] or 0) + preserved,
                                       'completed': progress.get('completed', 0) + preserved}})
        return {'items': items}

    def active_job(self, run_id=None):
        with self.repository.connect() as connection:
            row = connection.execute("SELECT job_id FROM jobs WHERE job_type='audit' AND (? IS NULL OR json_extract(payload_json,'$.run_id')=?) ORDER BY CASE WHEN status IN ('queued','running','paused') THEN 0 ELSE 1 END, created_at DESC, rowid DESC LIMIT 1", (run_id, run_id)).fetchone()
        return self.job(row['job_id']) if row else {'job': None, 'running': False}

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        return self.repository.request_cancel(job_id)

    def export_run(self, run_id: str, output_dir: Any) -> Dict[str, Any]:
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        all_items = self.repository.list_candidates(run_id, limit=1_000_000)
        groups = {"candidates": [], "accepted": [], "review_queue": [], "rejected": []}
        for item in all_items:
            decision = self.repository.latest_decision(item["candidate_id"])
            record = {**item, "latest_decision": decision}
            groups["candidates"].append(record)
            final = (decision or {}).get("decision")
            if final in {"auto_accept", "human_accept"}:
                groups["accepted"].append(record)
            elif final in {"auto_reject", "human_reject"}:
                groups["rejected"].append(record)
            else:
                groups["review_queue"].append(record)
        paths = {}
        for name, values in groups.items():
            path = output / f"{name}.json"
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(path)
            paths[name] = str(path)
        return {"run_id": run_id, "paths": paths, "counts": {key: len(value) for key, value in groups.items()}}


_default_service: Optional[ReviewService] = None
_default_service_lock = threading.Lock()


def get_default_service() -> ReviewService:
    global _default_service
    if _default_service is not None:
        return _default_service
    with _default_service_lock:
        if _default_service is None:
            _default_service = _create_default_service()
    return _default_service


def _create_default_service():
    config = load_config()
    database_path = Path(config.get("database_path", "runs/v3/review.sqlite3"))
    if not database_path.is_absolute():
        database_path = ROOT / database_path
    repository = ReviewRepository(database_path)
    repository.initialize()
    from .recovery_service import seed_service_pauses
    from .cli import _configured_validators
    seed_service_pauses(repository, _configured_validators(config))
    service = ReviewService(repository, config=config)
    service.job_runner = JobRunner(
        repository, service.execute_audit_job,
        max_workers=int((config.get("budget") or {}).get("max_parallel_candidates", 2)),
        lease_seconds=int((config.get("budget") or {}).get("total_timeout_seconds", 180)) + 30,
        job_types=('audit', 'auto_revise', 'ontology_extension') if (config.get('ontology_extension') or {}).get('enabled')
                  else ('audit', 'auto_revise'),
    )
    if (config.get('ontology_extension') or {}).get('enabled') or (config.get('routing') or {}).get('auto_routing_enabled'):
        service.job_runner.start()
    return service
