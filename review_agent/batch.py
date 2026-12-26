"""Bounded, killable candidate processes shared by CLI and HTTP review jobs."""

from __future__ import annotations

import json
import logging
import multiprocessing
import sqlite3
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from multiprocessing.connection import wait
from pathlib import Path
from threading import Event
from uuid import uuid4

from .contracts import EVIDENCE_BUNDLE_VERSION, sha256_json
from .execution import AuditPaused
from .repository import ConflictError, ReviewRepository, sqlite_busy
from .model_settings import validator_settings, configured_planner, create_planner_client
from .response_contract import PROMPT_VERSION, CONTRACT_VERSION, PROMPT_HASH, RESPONSE_SCHEMA
from .progress import write_status_snapshot


def configured_members(config):
    members = []
    for slot in config.get("validators") or []:
        values = validator_settings(slot)
        if all(values[key] for key in ("model", "family", "api_key", "base_url")):
            members.append({"id": slot["id"], "model_id": values["model"], "model_family": values["family"], "model_identity": values["model_identity"]})
    return members


def versions_for(config):
    from .memory_scope import resolve_scope,scope_hash
    from .vote_weighting import policy_from_config
    versions = {"mode":config.get('mode','active'),"prompt_version": PROMPT_VERSION, "response_contract_version": CONTRACT_VERSION,
            "prompt_hash": PROMPT_HASH,
            "response_contract_hash": sha256_json(RESPONSE_SCHEMA),
            "committee_policy_hash": sha256_json(policy_from_config(config)),
            "evidence_bundle_version": EVIDENCE_BUNDLE_VERSION,
            "committee_version": (config.get("consensus") or {}).get("version", "committee_v1")}
    if 'auto_routing_enabled' in (config.get('routing') or {}):
        from .tiered_routing import VERSION
        versions['routing_version']=VERSION
        if (config.get('routing') or {}).get('direct_apply_auto_revision'):
            versions['auto_revision_application_policy_version']='direct_auto_recheck_v1'
    versions['memory_policy_hash']=sha256_json({'scope_hash':scope_hash(resolve_scope(config)),
        'max_positive_cases':(config.get('memory') or {}).get('max_positive_cases',3),
        'max_negative_cases':(config.get('memory') or {}).get('max_negative_cases',3),
        **({'annotation_experience':(config.get('memory') or {})['experience']} if (config.get('memory') or {}).get('experience',{}).get('enabled') else {})})
    planner = config.get("planner") or {}
    if planner.get('durable_requests'):
        versions['planner_request_contract_version']=planner.get('delivery_version') or 'planner_action_v1'
    if (config.get('agent_resolution') or {}).get('enabled'):
        from .planner_contracts import argument_schemas
        versions.update(agent_resolution_policy_hash=sha256_json(config['agent_resolution']),
            review_closure_version='corpus_review_closure_v1',
            experiment_profile_hash=sha256_json(config.get('experiment_profile')),
            resolution_tool_contract_hash=sha256_json(argument_schemas(True,True)))
    if planner.get('failure_policy'):
        if planner['failure_policy']!='bounded_minimum_v1':raise ValueError('unsupported planner failure policy')
        versions['planner_failure_policy_hash']=sha256_json({'version':'bounded_minimum_v1','format_retry_limit':1,'minimum_steps_limit':4})
    if planner.get("enabled") and planner.get("strategy") == "llm_react":
        from .planner_contracts import PLANNER_CONTRACT_VERSION, PLANNER_PROMPT_VERSION, AGENT_STRATEGY_VERSION, PLANNER_PROMPT_HASH, argument_schemas
        settings = configured_planner(config)
        versions.update(planner_contract_version=PLANNER_CONTRACT_VERSION, planner_prompt_version=PLANNER_PROMPT_VERSION,
            planner_contract_hash=sha256_json(argument_schemas()),
            planner_prompt_hash=PLANNER_PROMPT_HASH,
            planner_strategy_version=AGENT_STRATEGY_VERSION, planner_model_id=settings["model"],
            planner_model_family=settings["family"], configured_strategy="llm_react")
        if config.get('validator_contract_version')=='validator_response_v8' and (config.get('dispute_review') or {}).get('enabled'):
            versions.update(planner_contract_version='planner_action_v5_disputes',planner_contract_hash=sha256_json(argument_schemas(True)))
    from .validator_contracts import versions_for as validator_versions
    if config.get('validator_contract_version')in {'validator_response_v5','validator_response_v5_1','validator_response_v5_2','validator_response_v6','validator_response_v6_1','validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'}:
        from .scope_policy import DEFAULT_POLICY,validate_policy
        versions['scope_policy_hash']=sha256_json(validate_policy(config.get('scope_policy') or DEFAULT_POLICY))
    return {**versions,**validator_versions(config)}


def _execute_candidate_payload(payload, cache=None):
    """Execute one candidate audit, reusing cached document/ontology/calibrator when available."""
    cache = cache if cache is not None else {}
    db_path = payload["database"]
    repos = cache.setdefault("repos", {})
    repository = repos.get(db_path)
    if repository is None:
        repository = ReviewRepository(db_path)
        repos[db_path] = repository
    repository.job_lease_binding = payload.get('job_binding')
    repository.request_pool_endpoint = payload.get('request_pool_endpoint')
    try:
        from .run_control import drain_before_new_candidate
        paused = drain_before_new_candidate(repository, payload)
        if paused is not None:
            return paused
        from confidence.calibrator import TripleCalibrator, load_calibrator
        from confidence.risk_policy import RiskPolicy, load_policy
        from document.hierarchy_index import load_document_index
        from .cli import _configured_validators
        from .ontology_guard import OntologyGuard, load_snapshot
        from .orchestrator import ReviewOrchestrator

        config = payload["config"]
        run_key = (db_path, payload["run_id"])
        manifests = cache.setdefault("manifests", {})
        manifest = manifests.get(run_key)
        if manifest is None:
            manifest = repository.get_run(payload["run_id"])
            manifests[run_key] = manifest

        doc_key = (manifest["document_path"], manifest.get("source_index_hash"),
                   manifest.get("candidate_contract_version") == "extraction_candidate_v4")
        documents = cache.setdefault("documents", {})
        document = documents.get(doc_key)
        if document is None:
            document = load_document_index(manifest["document_path"], manifest.get("source_index_hash"),
                                           require_verified=manifest.get("candidate_contract_version") == "extraction_candidate_v4")
            documents[doc_key] = document

        candidate = repository.get_revision(payload["candidate_id"], payload["revision"])
        guard = None
        if (config.get("ontology_guard") or {}).get("enabled", True):
            onto_path = candidate.get("ontology_path") or manifest["ontology_path"]
            onto_ver = candidate.get("ontology_version") or manifest.get("ontology_hash")
            onto_key = (onto_path, onto_ver)
            snapshots = cache.setdefault("ontology_snapshots", {})
            snapshot = snapshots.get(onto_key)
            if snapshot is None:
                snapshot = load_snapshot(onto_path, onto_ver)
                snapshots[onto_key] = snapshot
            guard = OntologyGuard(snapshot)

        calibration = config.get("calibration") or {}
        root = Path(__file__).resolve().parents[1]

        def resolved(value):
            if not value:
                return None
            path = Path(value)
            return str(path if path.is_absolute() else root / path)

        model, policy = resolved(calibration.get("model_path")), resolved(calibration.get("policy_path"))
        calibrators = cache.setdefault("calibrators", {})
        if model not in calibrators:
            calibrators[model] = load_calibrator(model) if model else TripleCalibrator()
        policies = cache.setdefault("policies", {})
        if policy not in policies:
            policies[policy] = load_policy(policy) if policy else RiskPolicy()

        def should_stop():
            job_id = payload.get("job_id")
            return bool(job_id and repository.get_job(job_id).get("cancel_requested"))

        orchestrator = ReviewOrchestrator(repository, guard, _configured_validators(config),
            calibrator=calibrators[model],
            risk_policy=policies[policy], config=config,
            planner_client=create_planner_client(config), should_cancel=should_stop)
        result = orchestrator.audit_candidate(payload["candidate_id"], payload["revision"], document,
            context={"audit_id": payload["audit_id"], "memory_snapshot_id": payload["memory_snapshot_id"],
                     "execution_id": payload["execution_id"], "execution_version": "bounded_batch_v1",
                     "request_cache_namespace": payload.get("request_cache_namespace", "default"),
                     "job_id": payload.get("job_id"),
                     **({"batch_screening": payload["batch_screening"]} if payload.get("batch_screening") else {}),
                     **({"inline_revision_owner": payload["inline_revision_owner"]} if payload.get("inline_revision_owner") else {}),
                     **({'experiment_id': payload['experiment_id']} if payload.get('experiment_id') else {}),
                     "execution_deadline_epoch": payload["deadline_epoch"]})
        status = repository.get_audit(payload["candidate_id"], payload["audit_id"])["status"]
        return {"status": "completed" if status == "completed" else status, "result": result}
    except AuditPaused as exc:
        return {"status": "paused", "reason_code": "INSUFFICIENT_BALANCE", "vote": exc.vote}
    except Exception as exc:
        repository.finish_incomplete_audit(payload["audit_id"], "failed", {"error": str(exc)})
        return {"status": "failed", "error": str(exc)}


def _candidate_worker(sender, payload):
    """Everything able to block is owned by this disposable process."""
    try:
        sender.send(_execute_candidate_payload(payload))
    finally:
        sender.close()


def _persistent_candidate_worker(task_receiver, result_sender):
    """Warm, killable candidate worker that caches document/ontology/calibrator across tasks."""
    cache = {}
    try:
        while True:
            try:
                payload = task_receiver.recv()
            except (EOFError, OSError):
                break
            if payload is None:
                break
            outcome = _execute_candidate_payload(payload, cache=cache)
            try:
                result_sender.send(outcome)
            except (BrokenPipeError, OSError):
                break
    finally:
        for pipe in (task_receiver, result_sender):
            try:
                pipe.close()
            except OSError:
                pass


def _stop_process(process):
    # A successful result may still own blocked request threads. Reap them too.
    process.join(timeout=.05)
    if process.is_alive():
        process.terminate()
        process.join(timeout=1)
    if process.is_alive():
        process.kill()
        process.join(timeout=1)
    if process.is_alive():
        raise RuntimeError("candidate process could not be terminated")
    process.close()


def run_review_batch(repository, run_id, config, *, candidate_ids=None, force=False,
                     limit=None, status_file=None, on_progress=None, should_cancel=None,
                     _worker_target=None, job_id=None, job_binding=None):
    """Resume healthy completed revisions, bound concurrency, pause globally on 402."""
    manifest = repository.get_run(run_id)
    from .cli import _configured_validators
    from .recovery_service import seed_service_pauses
    from .request_execution import service_key
    configured=_configured_validators(config)
    from .reliability_store import freeze_batch_reliability
    config=freeze_batch_reliability(repository,config,configured)
    from .batch_review import WAITING, policy_hash as screening_hash, run_screening, settings as screening_settings
    guard_enabled = (config.get("ontology_guard") or {}).get("enabled", True)

    def waits_for_ontology(candidate):
        return candidate.get("workflow_state") in WAITING and (
            guard_enabled or bool(candidate.get("pending_extension_id")))

    screening = (screening_settings(config) if _worker_target is None
                 and (candidate_ids is None or len(candidate_ids) > 1) else None)
    if screening and screening["batch"].get("enabled"):
        config["budget"] = {**(config.get("budget") or {}),
                            "max_validation_rounds": (config.get("batch_review") or {}).get("fallback_validation_rounds", 1)}
    screening_policy_hash = screening_hash(screening, config, configured) if screening else None
    seed_service_pauses(repository,configured)
    paused=[v['model_id'] for v in configured if repository.service_pause(service_key(v))]
    if paused:
        return {'status':'paused','paused':True,'reason_code':'SERVICE_AVAILABILITY_CHECK_REQUIRED',
                'paused_models':paused,'no_work_started':True,'previous_progress_preserved':True}
    members = configured_members(config)
    if _worker_target is None and not members:
        raise ValueError("no configured review models")
    candidates = ([repository.get_candidate(cid) for cid in dict.fromkeys(candidate_ids)] if candidate_ids
                  else repository.list_candidates(run_id, human_status="pending", limit=1_000_000))
    if any(c["run_id"] != run_id for c in candidates):
        raise ValueError("candidate does not belong to the audit run")
    versions = versions_for(config)
    routing = config.get("routing") or {}
    inline_round_limit = int(routing.get("max_auto_revisions", 1)) if (
        config.get("mode", "active") == "active"
        and routing.get("auto_routing_enabled") and routing.get("auto_revise_enabled")
    ) else 0

    def config_for(candidate):
        if candidate.get("_inline_auto_recheck") or (
                inline_round_limit > 0 and candidate.get("revision_source") == "auto_revise"):
            from .auto_revision import recheck_config
            return recheck_config(config, candidate)
        return config

    pending, skipped, upgrade_deferred = [], 0, []
    started_at = time.time()

    def preparing(scanned, status="preparing"):
        return {"status": status, "phase": "preparing", "total": len(candidates),
                "scanned": scanned, "selected": len(pending), "skipped": skipped,
                "completed": 0, "failed": 0, "active": [], "started_at_epoch": started_at}

    if on_progress:
        on_progress(preparing(0))
    last_report = time.monotonic()
    with repository.connect() as connection:
        existing_drafts = (repository.inline_revision_baselines(connection, job_id)
                           if job_id and inline_round_limit > 0 else set())
        for index, candidate in enumerate(candidates):
            if index % 32 == 0 and should_cancel and should_cancel():
                return {**preparing(index, "cancelled"), "cancelled": True}
            if on_progress and time.monotonic() - last_report >= 1:
                on_progress(preparing(index))
                last_report = time.monotonic()
            if candidate.get("human_status") == "confirmed" or waits_for_ontology(candidate):
                skipped += 1
                continue
            candidate_id, revision = candidate["candidate_id"], candidate["revision"]
            if (candidate_id, revision, candidate["row_version"]) in existing_drafts:
                skipped += 1
                continue
            candidate_config = config_for(candidate)
            if screening and candidate_config is config and (not force or job_id) and repository.has_batch_screening(connection,
                    candidate_id, revision, screening_policy_hash, config.get("mode", "active"), job_id=job_id if force else None):
                skipped += 1
                continue
            if not force:
                candidate_versions = versions if candidate_config is config else versions_for(candidate_config)
                if repository.has_healthy_audit(candidate_id, revision, candidate_versions, members, connection=connection):
                    skipped += 1
                    continue
                audit_id, context, has_rounds = repository.batch_audit_state(connection, candidate_id, revision)
                old_version = context.get("response_contract_version")
                reason = None
                if old_version and old_version != versions["response_contract_version"]:
                    reason = "frozen_contract_recovery_or_reviewed_revision_required"
                elif has_rounds and not context.get("independent_review_completed"):
                    reason = "recover_original_failed_or_unknown_slots"
                if reason:
                    skipped += 1
                    upgrade_deferred.append({"candidate_id": candidate_id, "audit_id": audit_id,
                        "reason": reason, "preserved_contract": old_version})
                    continue
            pending.append(candidate)
    if limit is not None:
        if int(limit) < 1:
            raise ValueError("limit must be positive")
        pending = pending[:int(limit)]
    budget = config.get("budget") or {}
    timeout = float(budget.get("total_timeout_seconds", 180))
    parallel = int(budget.get("max_parallel_candidates", 2))
    if timeout <= 0 or parallel < 1:
        raise ValueError("candidate deadline and parallelism must be positive")
    from .memory import ReviewMemory
    memory = ReviewMemory(repository).current_version()
    execution_id = "batch_" + uuid4().hex
    inline_owner = execution_id if inline_round_limit > 0 else None
    state = {"execution_id": execution_id, "run_id": run_id, "status": "running", "phase": "candidate_review",
             "started_at_epoch": started_at, "total": len(candidates), "selected": len(pending),
             "skipped": skipped, "completed": 0, "failed": 0, "interrupted": 0,
             'revised':0,
             "independent_review_completed":0,"review_incomplete":0,
             "paused": False, "cancelled": False, "results": [], "review_versions": versions,
             "auto_revision_round": 0, "auto_revised_total": 0, "auto_revised_requeued": 0,
             "auto_revision_failed": 0,
             "progress_write_failures": 0, "progress_file_stale": False}
    state['contract_upgrade_deferred']=upgrade_deferred
    state["dedup_reused"] = 0
    resumed_screening = config.get("_resumed_screening")
    if resumed_screening:
        state.update(phase="candidate_review", resumed_screening=resumed_screening)
    ctx = multiprocessing.get_context("spawn")
    use_persistent_pool = _worker_target is None
    idle_slots = []
    active, index = {}, 0
    last_progress, last_published = None, 0.0
    last_write_warning = None
    last_inline_renewal = 0.0
    applied_jobs = []

    def _start_persistent_slot():
        task_rx, task_tx = ctx.Pipe(duplex=False)
        result_rx, result_tx = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_persistent_candidate_worker, args=(task_rx, result_tx),
                           name="review-candidate")
        try:
            proc.start()
        except BaseException:
            for p in (task_rx, task_tx, result_rx, result_tx):
                p.close()
            raise
        task_rx.close()
        result_tx.close()
        return {"process": proc, "task_tx": task_tx, "result_rx": result_rx}

    def _close_slot(slot, *, force_kill=False):
        if not force_kill and slot["process"].is_alive():
            try:
                slot["task_tx"].send(None)
            except (BrokenPipeError, OSError):
                pass
        for p in (slot["task_tx"], slot["result_rx"]):
            try:
                p.close()
            except OSError:
                pass
        _stop_process(slot["process"])

    def publish():
        nonlocal last_progress, last_published, last_write_warning, last_inline_renewal
        if inline_owner and time.monotonic() - last_inline_renewal >= 15:
            try:
                repository.renew_inline_revision_jobs(inline_owner)
                last_inline_renewal = time.monotonic()
            except sqlite3.OperationalError as exc:
                if not sqlite_busy(exc):
                    raise
        progress = {k: v for k, v in state.items() if k != "results"}
        progress.update(active=[{"pid": w["process"].pid,
            "audit_id": w["payload"]["audit_id"], "candidate_id": w["payload"]["candidate_id"]} for w in active.values()],
            remaining=max(0, state["selected"] - state["completed"] - state["failed"]
                          - state["interrupted"] - state["revised"]))
        if progress == last_progress and time.monotonic() - last_published < 5:
            return
        progress["updated_at_epoch"] = time.time()
        if status_file:
            progress["progress_file_stale"] = False
            try:
                write_status_snapshot(status_file, progress)
                state["progress_file_stale"] = False
            except OSError as exc:
                state["progress_write_failures"] += 1
                state["progress_file_stale"] = True
                state["last_progress_write_error"] = str(exc)
                progress.update({k: state[k] for k in (
                    "progress_write_failures", "progress_file_stale", "last_progress_write_error")})
                if last_write_warning is None or time.monotonic() - last_write_warning >= 60:
                    logging.getLogger(__name__).warning(
                        "Progress file unavailable; review continues and results remain in SQLite: %s", exc)
                    last_write_warning = time.monotonic()
        last_progress = {k: v for k, v in progress.items() if k != "updated_at_epoch"}
        last_published = time.monotonic()
        if on_progress:
            on_progress(progress)

    def reap(connection, outcome, *, kill_slot=False):
        worker = active.pop(connection)
        payload = worker["payload"]
        status = outcome.get("status", "failed")
        slot = worker.get("slot")
        if slot is not None:
            reusable = (
                not kill_slot
                and status in {"completed", "superseded", "failed"}
                and slot["process"].is_alive()
                and not state.get("paused")
                and not state.get("cancelled")
            )
            if reusable:
                idle_slots.append(slot)
            else:
                _close_slot(slot, force_kill=True)
        else:
            _stop_process(worker["process"])
            connection.close()
        if status not in {"completed",'superseded'}:
            repository.finish_incomplete_audit(payload["audit_id"],
                status if status in {"timeout", "paused", "interrupted"} else "failed", outcome)
            if status in {'timeout','failed'}:
                from .auto_revision import escalate_recheck_failure
                escalate_recheck_failure(repository,payload['candidate_id'],payload['audit_id'],dispatch=payload)
        state["results"].append({"audit_id": payload["audit_id"], "candidate_id": payload["candidate_id"],
                                 "revision": payload["revision"], **outcome})
        if status == "completed":
            state["completed"] += 1
            if (outcome.get('result') or {}).get('independent_review_completed'):
                state['independent_review_completed']+=1
            else:
                state['review_incomplete']+=1
        elif status=='superseded':
            state['revised']+=1
        elif status == "interrupted":
            state["interrupted"] += 1
        elif status != "paused":
            state["failed"] += 1
        children = worker.get("dedup_children") or []
        if children and status != "paused" and not (should_cancel and should_cancel()):
            parent = None
            if status == "completed" and (outcome.get("result") or {}).get("committed") and config.get("mode", "shadow") == "active":
                latest = repository.latest_decision(payload["candidate_id"])
                if (latest and latest.get("audit_id") == payload["audit_id"]
                        and latest.get("decision") in {"auto_accept", "auto_reject"}):
                    parent = latest
            from .duplicate_review import reuse_single_review
            parent_candidate = (repository.get_revision(payload["candidate_id"], payload["revision"]) if parent else None)
            for child in children:
                audit_id = reuse_single_review(repository, child, parent_candidate, parent, job_binding=job_binding,
                                               execution_id=execution_id) if parent else None
                if not audit_id:
                    pending.append(child)
                    continue
                state["dedup_reused"] += 1
                state["completed"] += 1
                state["results"].append({"audit_id": audit_id, "candidate_id": child["candidate_id"],
                    "revision": child["revision"], "status": "dedup_reused", "dedup_parent_audit_id": payload["audit_id"]})

    def finish_revision_job(item, outcome):
        try:
            repository.complete_job(item["job_id"], outcome, owner=inline_owner, lease_token=item["lease_token"])
        except ConflictError:
            if not (should_cancel and should_cancel()):
                raise

    def run_inline_revisions():
        from .auto_revision import execute_auto_revision
        from .service import ReviewService

        tasks = repository.inline_revision_jobs(inline_owner, job_id)
        if not tasks:
            return []
        state["auto_revision_round"] += 1
        state["phase"] = "auto_revision"
        publish()

        revision_repository = ReviewRepository(repository.database_path, busy_timeout_ms=repository.busy_timeout_ms)
        if request_pool is not None:
            revision_repository.request_pool_endpoint = request_pool.endpoint
        service = ReviewService(revision_repository, config=config)
        stop = Event()
        requeued = []

        def revise(item):
            if stop.is_set() or (should_cancel and should_cancel()):
                return None
            outcome = execute_auto_revision(service, {
                "task_id": item["task_id"], "parent_audit_id": item["parent_audit_id"], "mode": "active",
                "_job_id": item["job_id"], "_job_owner": inline_owner, "_job_lease_token": item["lease_token"],
            }, inline_recheck_job_id=job_id or item["job_id"], inline_batch_binding=job_binding)
            if outcome.get("paused"):
                stop.set()
            return outcome

        with ThreadPoolExecutor(max_workers=min(parallel, len(tasks)), thread_name_prefix="inline-revision") as pool:
            futures = {pool.submit(revise, item): item for item in tasks}
            while futures:
                if not state["cancelled"] and should_cancel and should_cancel():
                    state.update(status="cancelled", cancelled=True)
                    stop.set()
                    repository.release_inline_revision_jobs(inline_owner)
                ready, _ = wait_futures(futures, timeout=.25, return_when=FIRST_COMPLETED)
                for future in ready:
                    item = futures.pop(future)
                    try:
                        outcome = future.result()
                    except ConflictError:
                        if not state["cancelled"]:
                            raise
                        continue
                    if not outcome:
                        continue
                    state["auto_revised_total"] += 1
                    if outcome.get("paused"):
                        if not state["cancelled"]:
                            reason = outcome.get("pause_reason")
                            state.update(status="paused", paused=True, pause_reason={
                                "reason_code": "AUTO_REVISION_SERVICE_PAUSED",
                                **(reason if isinstance(reason, dict) else {"error": reason}),
                            })
                        continue
                    if outcome.get("status") == "revision_applied" and outcome.get("inline_requeued"):
                        applied_jobs.append((item, outcome))
                        updated = repository.get_candidate(item["candidate_id"])
                        if (updated["revision"] == outcome["new_revision"]
                                and updated["row_version"] == outcome["recheck_baseline_row_version"]
                                and updated["human_status"] == "pending"):
                            requeued.append({**updated, "_inline_auto_recheck": True})
                    else:
                        finish_revision_job(item, outcome)
                        if outcome.get("status") == "failed_escalated":
                            state["auto_revision_failed"] += 1
                publish()
        return requeued

    request_pool = None
    publish()
    try:
        pool_config=config.get('request_pool') or {}
        if pending and _worker_target is None and (pool_config.get('enabled',False)
                or (screening and screening["batch"].get("enabled"))):
            from .request_pool import RequestPool
            request_pool=RequestPool(
                max_workers=int(pool_config.get('max_workers',parallel*max(1,len(members)))),
                max_requests_per_worker=int(pool_config.get('max_requests_per_worker',128)),
                max_in_flight_per_host=pool_config.get('max_in_flight_per_host'),
                max_in_flight_per_slot=pool_config.get('max_in_flight_per_slot'))
        screening_candidates = [candidate for candidate in pending if config_for(candidate) is config] if screening else []
        if screening_candidates:
            existing_rechecks = [candidate for candidate in pending if config_for(candidate) is not config]
            state["phase"] = "batch_screening"
            publish()
            request_repository = ReviewRepository(repository.database_path, busy_timeout_ms=repository.busy_timeout_ms)
            if request_pool is not None:
                request_repository.request_pool_endpoint = request_pool.endpoint

            def screened(outcome, totals):
                if outcome:
                    state["results"].append(outcome)
                    key = "completed" if outcome["status"] == "screened" else "interrupted"
                    state[key] += 1
                state["screening"] = dict(totals)
                if time.monotonic() - last_published >= 1:
                    publish()

            pending, totals = run_screening(repository, request_repository, manifest, config, screening,
                configured, screening_candidates, execution_id=execution_id, job_binding=job_binding, force=force,
                cancelled=should_cancel or (lambda: False), on_result=screened)
            pending.extend(existing_rechecks)
            state["screening"] = totals
            if totals["paused"]:
                state.update(status="paused", paused=True, pause_reason={"reason_code": "BATCH_REVIEW_SERVICE_PAUSED"})
            state["phase"] = "candidate_review"
            publish()
        while not state["paused"]:
            if should_cancel and should_cancel():
                state.update(status="cancelled", cancelled=True)
                break
            if index == len(pending) and not active:
                if state["auto_revision_round"] >= inline_round_limit:
                    break
                requeued = run_inline_revisions()
                if not requeued or state["paused"] or state["cancelled"]:
                    break
                pending.extend(requeued)
                state.update(phase="candidate_review")
                for key in ("selected", "total", "auto_revised_requeued"):
                    state[key] += len(requeued)
                publish()
            # Do not pre-submit the whole book: at most parallel candidates own sockets.
            while index < len(pending) and len(active) < parallel:
                candidate = pending[index]
                index += 1
                children = candidate.get("_dedup_children") or []
                current = repository.get_candidate(candidate["candidate_id"])
                candidate_config = config_for(candidate)
                inline_recheck = candidate.get("_inline_auto_recheck")
                stale_recheck = candidate_config is not config and (
                    current["revision"] != candidate["revision"] or current["row_version"] != candidate["row_version"]
                    or current["human_status"] != "pending")
                if stale_recheck or current.get("human_status") == "confirmed" or waits_for_ontology(current):
                    state["skipped"] += 1
                    state["selected"] -= 1
                    pending.extend(children)
                    continue
                # Another job may have finished this candidate since queue selection.
                candidate_versions = versions if candidate_config is config else versions_for(candidate_config)
                if (inline_recheck or not force) and repository.has_healthy_audit(
                        candidate["candidate_id"], candidate["revision"], candidate_versions, members):
                    state["skipped"] += 1
                    state["selected"] -= 1
                    pending.extend(children)
                    continue
                payload = {"database": str(repository.database_path.resolve()), "run_id": run_id,
                    "candidate_id": candidate["candidate_id"], "revision": candidate["revision"],
                    "audit_id": "audit_" + uuid4().hex, "config": dict(candidate_config),
                    "execution_id": execution_id, "memory_snapshot_id": memory,
                    "deadline_epoch": time.time() + timeout,'job_binding':job_binding}
                payload["job_id"] = job_id
                payload["inline_revision_owner"] = inline_owner
                if config.get('experiment_id'):
                    payload['experiment_id']=config['experiment_id']
                if request_pool is not None:
                    payload['request_pool_endpoint']=request_pool.endpoint
                if (candidate.get('revision_source')=='auto_revise' and config.get('mode')=='active'
                        and 'auto_routing_enabled' in (config.get('routing') or {})):
                    from .repository import utc_now
                    payload['recheck_baseline_row_version']=candidate['row_version']
                    payload['recheck_dispatched_at']=utc_now()
                payload["request_cache_namespace"] = execution_id if force else "default"
                if candidate.get("_batch_screening"):
                    payload["batch_screening"] = candidate["_batch_screening"]
                elif resumed_screening:
                    payload["batch_screening"] = {"resumed_from": resumed_screening}
                if not force and (candidate_config.get("planner") or {}).get("strategy") == "llm_react":
                    resume = repository.resumable_agent_audit(candidate["candidate_id"], candidate["revision"], versions, members)
                    if resume:
                        payload["audit_id"] = resume["audit_id"]
                        payload["deadline_epoch"] = min(payload["deadline_epoch"],
                            resume["context"].get("execution_deadline_epoch", payload["deadline_epoch"]))
                began = time.monotonic()
                if use_persistent_pool:
                    slot = None
                    while idle_slots:
                        candidate_slot = idle_slots.pop()
                        if candidate_slot["process"].is_alive():
                            slot = candidate_slot
                            break
                        _close_slot(candidate_slot, force_kill=True)
                    if slot is None:
                        slot = _start_persistent_slot()
                    try:
                        slot["task_tx"].send(payload)
                    except (BrokenPipeError, OSError):
                        _close_slot(slot, force_kill=True)
                        slot = _start_persistent_slot()
                        slot["task_tx"].send(payload)
                    active[slot["result_rx"]] = {"process": slot["process"], "payload": payload,
                                                 "started": began, "slot": slot, "dedup_children": children}
                else:
                    receiver, sender = ctx.Pipe(duplex=False)
                    process = ctx.Process(target=_worker_target or _candidate_worker, args=(sender, payload),
                                          name="review-candidate")
                    try:
                        process.start()
                    except BaseException:
                        receiver.close()
                        sender.close()
                        raise
                    sender.close()
                    active[receiver] = {"process": process, "payload": payload, "started": began}
                    active[receiver]["dedup_children"] = children
            ready = wait(list(active), timeout=.1) if active else []
            outcomes = []
            for connection in ready:
                try:
                    outcome = connection.recv()
                except (EOFError, OSError):
                    outcome = {"status": "failed", "error": "candidate process exited without a result"}
                outcomes.append((connection, outcome))
            # Observe all available results, especially billing errors, before dispatch.
            for connection, outcome in outcomes:
                if outcome.get("status") == "paused":
                    state.update(status="paused", paused=True, pause_reason=outcome)
                reap(connection, outcome)
            if state["paused"]:
                break
            for connection, worker in list(active.items()):
                if time.monotonic() - worker["started"] >= timeout or time.time() >= worker["payload"]["deadline_epoch"]:
                    reap(connection, {"status": "timeout", "reason_code": "HARD_CANDIDATE_TIMEOUT",
                                      "error": "candidate exceeded its total hard deadline"}, kill_slot=True)
                elif not worker["process"].is_alive():
                    # On Windows the process handle can become signalled a few milliseconds
                    # before the pipe's feeder thread makes the final result observable.  Give
                    # that already-finished worker one bounded chance to flush its result rather
                    # than turning a successful candidate into a spurious failure.
                    if connection.poll(.1):
                        try:
                            outcome = connection.recv()
                        except (EOFError, OSError):
                            outcome = {"status": "failed", "error": "candidate process exited without a result"}
                    else:
                        outcome = {"status": "failed", "error": "candidate process exited unexpectedly"}
                    reap(connection, outcome)
            publish()
        if state["status"] == "running":
            state["status"] = "failed" if state["failed"] else "completed"
    except BaseException:
        state["status"] = "interrupted"
        raise
    finally:
        try:
            for connection in list(active):
                reap(connection, {"status": "interrupted", "reason_code": "BATCH_" + state["status"].upper()}, kill_slot=True)
            while idle_slots:
                _close_slot(idle_slots.pop())
            state["finished_at_epoch"] = time.time()
            try:
                for item, outcome in applied_jobs:
                    finish_revision_job(item, outcome)
            finally:
                if inline_owner:
                    repository.release_inline_revision_jobs(inline_owner, paused=bool(job_binding and state["paused"]))
                publish()
        finally:
            if request_pool is not None:request_pool.close()
    if state['status'] == 'completed':
        from .ontology_alignment import dispatch_alignment
        state['ontology_alignment_tasks'] = dispatch_alignment(repository, run_id, config)
        publish()
    return state
