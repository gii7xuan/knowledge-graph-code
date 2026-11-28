"""Bounded, audited, ontology-guided extraction that retains source candidates."""

from __future__ import annotations

import hashlib
import json
import time
import threading
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from uuid import uuid4

from document.snapshot import read_snapshot, json_hash
from document.hierarchy_index import split_markdown_text, build_document_index
from document.index_integrity import validate_document_index
from schema.subontology_retriever import SubOntologyRetriever
from .candidate_contract import RESPONSE_SCHEMA, normalize_candidate
from llm_runtime import (CallBudget, JsonCheckpoint, RequestGate, fingerprint,
                         performance_options, retryable_error, retry_delay)

PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "extraction_v5.txt"


def prompt_template():
    text = PROMPT_PATH.read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def source_scope(index, chunk, start=None, end=None, neighbors=2):
    start = chunk["core_start"] if start is None else start
    end = chunk["core_end"] if end is None else end
    sentences = [s for s in index["sentences"] if s["section_id"] == chunk["section_id"]]
    covered = [n for n, s in enumerate(sentences) if s["document_start"] < end and s["document_end"] > start]
    nearby = sentences[max(0, covered[0]-neighbors):covered[-1]+neighbors+1] if covered else []
    return {"source_chunk_id": chunk["chunk_id"], "section_id": chunk["section_id"],
            "core_start": start, "core_end": end,
            "context_start": min([start, *[s["document_start"] for s in nearby]]),
            "context_end": max([end, *[s["document_end"] for s in nearby]])}


def extract_source_scope(scope, *, index, ontology, llm_client, model, settings=None):
    settings = settings or {}
    template, prompt_hash = settings.get("_prompt") or prompt_template()
    text = index["source_snapshot"]["canonical_text"]
    chunk = index["by_chunk_id"][scope["source_chunk_id"]]
    sub_schema = settings.get("sub_schema")
    if sub_schema is None:
        retriever = settings.get("_retriever") or SubOntologyRetriever(ontology)
        sub_schema = retriever.retrieve(chunk["breadcrumb_path"], text[scope["context_start"]:scope["context_end"]])
    source = {"document_id": index["document_id"], "document_version": index["document_version"],
              "section": chunk["breadcrumb_path"], "scope": scope,
              "core_text": text[scope["core_start"]:scope["core_end"]],
              "context_text": text[scope["context_start"]:scope["context_end"]],
              "domain": settings.get("domain") or ontology.get("domain") or "default",
              "ontology_release": {key: (settings.get("release_binding") or {}).get(key)
                                   for key in ("ontology_release_id", "ontology_version", "profile_hash")}, "subontology": sub_schema,
              "filter_policy": settings.get("filter_policy") or {}, "output_schema": RESPONSE_SCHEMA}
    user_prompt = json.dumps(source, ensure_ascii=False)
    checkpoint = settings.get("_checkpoint")
    generation = {"temperature": 0.0, "max_tokens": int(settings.get("max_tokens", 4096))}
    cache_key = fingerprint(["source_scope_v2", template, source, generation, model,
                             str(getattr(llm_client, "base_url", "")), index["index_content_hash"],
                             settings.get("checkpoint_namespace", "")])
    cached = checkpoint.get(cache_key) if checkpoint else None
    if cached is not None:
        return {**cached, "cached": True, "attempts": [
            {**record, "reused_from_checkpoint": True} for record in cached["attempts"]]}
    attempts = []
    outcome = None
    can_split = True
    for attempt in range(max(1, int(settings.get("request_attempts", 2)))):
        budget = settings.get("_call_budget")
        if budget is not None and not budget.reserve():
            break
        started = time.monotonic()
        record = {"scope": scope, "attempt": attempt+1, "model_requested": model,
                  "prompt_hash": prompt_hash, "request_hash": json_hash([template, source]),
                  "request_payload": source, "generation_settings": generation}
        record["status"] = "started"
        observer = settings.get("on_attempt")
        sent = False
        def dispatch(**kwargs):
            nonlocal sent
            sent = True
            return llm_client.chat.completions.create(**kwargs)
        try:
            if observer: observer("started", record)
            gate = settings.get("_request_gate")
            response = (gate.call if gate else lambda function, **kwargs: function(**kwargs))(dispatch,
                model=model, messages=[{"role": "system", "content": template}, {"role": "user", "content": user_prompt}],
                response_format={"type": "json_object"}, temperature=0.0, max_tokens=int(settings.get("max_tokens", 4096)))
            choice = response.choices[0]
            content = choice.message.content
            record.update(raw_response=content, model_returned=getattr(response, "model", None),
                          response_id=getattr(response, "id", None), finish_reason=getattr(choice, "finish_reason", None))
            usage = getattr(response, "usage", None)
            record["usage"] = {name: getattr(usage, name, None) for name in ("prompt_tokens", "completion_tokens", "total_tokens")}
            try:
                payload = json.loads(content)
            except (ValueError, TypeError):
                if record["finish_reason"] == "length":
                    record["status"] = "truncated"
                    outcome = {"triplets": [], "coverage_status": "truncated", "attempts": [*attempts, record], "prompt_hash": prompt_hash}
                    break
                raise
            if not isinstance(payload, dict) or not isinstance(payload.get("triplets"), list):
                raise ValueError("invalid extraction response contract")
            if record['finish_reason'] != 'length':
                from review_agent.schema_validation import schema_errors
                errors = schema_errors(payload, RESPONSE_SCHEMA)
                if errors:
                    raise ValueError('invalid extraction response contract: ' + '; '.join(map(str, errors[:6])))
            coverage = payload.get("coverage_status", "unknown")
            if coverage not in {"complete_for_supplied_scope", "partial", "truncated", "unknown"}:
                coverage = "unknown"
            if record["finish_reason"] == "length": coverage = "truncated"
            record.update(status="completed" if coverage == "complete_for_supplied_scope" else "partial", coverage_status=coverage)
            outcome = {"triplets": payload["triplets"], "coverage_status": coverage,
                       "attempts": [*attempts, record], "prompt_hash": prompt_hash}
        except Exception as exc:
            if getattr(exc, 'abort_source_dispatch', False):
                raise
            record.update(status="failed", error_type=type(exc).__name__, error=str(exc))
            attempts.append(record)
            # Contract failures get immediate repair; permanent HTTP errors stop.
            if not isinstance(exc, (ValueError, TypeError)) and not retryable_error(exc):
                can_split = False
                break
            if not isinstance(exc, (ValueError, TypeError)) and retryable_error(exc) and attempt + 1 < int(settings.get("request_attempts", 2)):
                time.sleep(retry_delay(attempt + 1))
        finally:
            if not sent and budget is not None:
                budget.refund()
                record["not_sent"] = True
            record["latency_ms"] = int((time.monotonic()-started)*1000)
            if record["status"] == "started": record["status"] = "interrupted"
            if observer: observer("finished", record)
        if outcome is not None:
            break
    if outcome is not None:
        if checkpoint and outcome["coverage_status"] == "complete_for_supplied_scope":
            checkpoint.put(cache_key, outcome)
        return outcome
    return {"triplets": [], "coverage_status": "failed" if attempts else "not_requested_budget",
            "attempts": attempts, "prompt_hash": prompt_hash, "can_split": can_split}


def extract_candidates(index, ontology, release_binding, *, llm_client, model, run_id, settings=None):
    validate_document_index(index)
    settings = {**(settings or {}), "release_binding": release_binding}
    options = performance_options(settings)
    budget = CallBudget(settings.get("max_model_calls", 64))
    settings.update(_call_budget=budget, _prompt=prompt_template(), _retriever=SubOntologyRetriever(ontology))
    settings.setdefault("_request_gate", RequestGate(options["max_workers"], options["rpm_limit"], options["tpm_limit"]))
    if settings.get("checkpoint_dir"):
        settings["_checkpoint"] = JsonCheckpoint(settings["checkpoint_dir"], options["resume_from_checkpoint"])
    candidates, ledger, rejected_outputs, seen = [], [], [], set()
    text = index["source_snapshot"]["canonical_text"]
    ready, nodes = deque(), {}
    started = time.monotonic()
    for ordinal, chunk in enumerate(index["chunks"]):
        scope = source_scope(index, chunk)
        title = chunk["breadcrumb_path"].split(" > ")[-1].strip()
        policy = settings.get("filter_policy") or {}
        reason = None
        if title in {"目录", "目 录"}: reason = "table_of_contents"
        elif title in {"习题", "练习题", "思考题"} and policy.get("exercise_sections", "defer") != "include": reason = "exercise_policy_deferred"
        elif not text[scope["core_start"]:scope["core_end"]].strip(): reason = "empty_scope"
        if settings.get("max_chunks") is not None and ordinal >= int(settings["max_chunks"]): reason = "not_requested_chunk_limit"
        if reason:
            nodes[(ordinal,)] = {"scope": scope, "entry": {"scope": scope, "status": reason},
                                 "complete": reason in {"empty_scope", "table_of_contents", "exercise_policy_deferred"}}
            continue
        ready.append(((ordinal,), scope))

    def request(scope):
        return extract_source_scope(scope, index=index, ontology=ontology, llm_client=llm_client, model=model, settings=settings)

    # Only the coordinator schedules children or mutates aggregate results.
    with ThreadPoolExecutor(max_workers=options["max_workers"], thread_name_prefix="kg-source") as pool:
        pending = {}
        while ready or pending:
            while ready and len(pending) < options["max_workers"]:
                path, scope = ready.popleft()
                pending[pool.submit(request, scope)] = (path, scope)
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                path, scope = pending.pop(future)
                response = future.result()
                malformed = False
                for raw in response["triplets"]:
                    try:
                        normalize_candidate(raw, index=index, scope=scope, ontology=ontology, release_binding=release_binding,
                                            run_id=run_id, ordinal=0, prompt_hash=response["prompt_hash"], require_semantic_context=True)
                    except (ValueError, TypeError, KeyError):
                        malformed = True
                entry = {"scope": scope, "depth": len(path)-1, "status": "malformed_candidates" if malformed else response["coverage_status"],
                         "attempts": response["attempts"], "cached": response.get("cached", False)}
                node = nodes[path] = {"scope": scope, "response": response, "entry": entry,
                                     "complete": response["coverage_status"] == "complete_for_supplied_scope" and not malformed}
                if (not node["complete"] and response.get("can_split", True) and response["coverage_status"] != "not_requested_budget"
                        and len(path)-1 < int(settings.get("max_split_depth", 3))
                        and scope["core_end"]-scope["core_start"] > int(settings.get("min_scope_chars", 80))):
                    midpoint = (scope["core_start"]+scope["core_end"])//2
                    boundaries = [s["document_end"] for s in index["sentences"] if scope["core_start"] < s["document_end"] < scope["core_end"]]
                    if boundaries:
                        midpoint = min(boundaries, key=lambda value: abs(value-midpoint))
                    chunk = index["by_chunk_id"][scope["source_chunk_id"]]
                    node["children"] = (path+(0,), path+(1,))
                    ready.appendleft((path+(1,), source_scope(index, chunk, midpoint, scope["core_end"])))
                    ready.appendleft((path+(0,), source_scope(index, chunk, scope["core_start"], midpoint)))
                callback = settings.get("on_progress")
                if callback:
                    active_chunks = {p[0] for p, _ in ready} | {p[0] for p, _ in pending.values()}
                    callback({"processed_scopes": len(nodes), "queued_scopes": len(ready)+len(pending),
                              "completed_chunks": len(index["chunks"])-len(active_chunks),
                              "total_chunks": len(index["chunks"]),
                              "failed_scopes": sum(n["entry"]["status"] in {"failed", "malformed_candidates", "not_requested_budget"} for n in nodes.values()),
                              "model_calls": budget.used, "elapsed_seconds": time.monotonic()-started})

    # Deterministic depth-first merge keeps candidate identities independent of completion order.
    for path in sorted(nodes, reverse=True):
        node = nodes[path]
        if "children" in node:
            node["complete"] = all(nodes[child]["complete"] for child in node["children"])
            node["entry"]["recovered_by_subscopes"] = node["complete"]
    for path in sorted(nodes):
        node = nodes[path]
        scope, entry = node["scope"], node["entry"]
        ledger.append(entry)
        response = node.get("response")
        for raw in response["triplets"] if response else []:
            try:
                candidate = normalize_candidate(raw, index=index, scope=scope, ontology=ontology, release_binding=release_binding,
                    run_id=run_id, ordinal=len(candidates), prompt_hash=response["prompt_hash"], require_semantic_context=True)
            except (ValueError, TypeError, KeyError) as exc:
                rejected_outputs.append({"scope": scope, "raw": raw, "error": str(exc)})
                continue
            anchors = candidate["evidence_items"]
            if anchors and not scope["core_start"] <= anchors[0]["start"] < scope["core_end"]:
                rejected_outputs.append({"scope": scope, "raw": raw, "reason": "context_only_not_source_owned"})
                continue
            identity = json_hash([candidate["document_version"], candidate["triple"],
                                 [(a["start"], a["end"]) for a in anchors], None if anchors else scope])
            if identity in seen:
                entry["duplicate_source_outputs"] = entry.get("duplicate_source_outputs", 0)+1
                continue
            seen.add(identity)
            last_attempt = response["attempts"][-1]
            candidate.update(extraction_model=model, extraction_model_returned=last_attempt.get("model_returned"),
                             extraction_response_id=last_attempt.get("response_id"))
            candidates.append(candidate)
    outcomes = [node["complete"] for path, node in nodes.items() if len(path) == 1]
    result = {"candidates": candidates, "requests": ledger, "malformed_or_context_outputs": rejected_outputs,
            "status": "completed_for_selected_policy" if all(outcomes) else "incomplete",
            "source_scope_count": len(index["chunks"]), "model_calls": budget.used,
            "resumed_scopes": sum(entry.get("cached", False) for entry in ledger),
            "elapsed_seconds": time.monotonic()-started, "performance": options,
            "usage_tokens": settings["_request_gate"].usage_tokens,
            "checkpoint_dir": str(settings["_checkpoint"].directory) if settings.get("_checkpoint") else None,
            "model_coverage_is_not_proof": True}
    from evaluation.candidate_intake import intake_summary
    result["intake_metrics"] = intake_summary(candidates, result)
    return result


def run_v4_extraction(args, bridge):
    if bridge.ONTOLOGY_RELEASE is None:
        raise ValueError("candidate v4 requires a published ontology release")
    snapshot = read_snapshot(bridge.MARKDOWN_FILE_PATH)
    extraction_config = dict(bridge.REVIEW_CONFIG.get("extraction") or {})
    chunks = split_markdown_text(snapshot["canonical_text"], document_id=snapshot["document_id"],
                                chunk_size=int(extraction_config.get("chunk_size", 600)),
                                chunk_overlap=int(extraction_config.get("chunk_overlap", 80)), snapshot=snapshot)
    index = build_document_index(chunks)
    release = bridge.ONTOLOGY_RELEASE
    run_id = "run_" + uuid4().hex
    import os
    run_id = os.environ.get("KG_RUN_ID") or run_id
    settings = {**extraction_config, "max_chunks": args.max_chunks}
    options = performance_options(settings)
    settings.update(options)
    settings.setdefault("checkpoint_dir", str(Path(bridge.project_root) / "runs" / "checkpoints" / "source_extraction"))
    pending = Path(bridge.project_root) / "runs" / "v3" / (run_id + ".pending")
    if (pending.parent / run_id).exists():
        raise FileExistsError("immutable extraction run already exists")
    if pending.exists():
        previous = json.loads((pending / "status.json").read_text(encoding="utf-8"))
        if not options["resume_from_checkpoint"] or any(previous.get(key) != value for key, value in
                {"source_index_hash": index["index_content_hash"], **release.binding()}.items()):
            raise ValueError("pending extraction inputs differ or resume is disabled")
    pending.mkdir(parents=True, exist_ok=True)
    from document.hierarchy_index import persist_document_index
    persist_document_index(index, pending / "source_index.json")
    (pending / "scope_manifest.json").write_text(json.dumps([source_scope(index, chunk) for chunk in chunks], ensure_ascii=False, indent=2), encoding="utf-8")
    state = {"run_id": run_id, "status": "running", "source_index_hash": index["index_content_hash"],
             "performance": options, **release.binding()}
    def save_state():
        temporary = pending / "status.json.tmp"
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(pending / "status.json")
    save_state()
    audit_lock = threading.Lock()
    def observe(event, record):
        with audit_lock:
            with (pending / "requests.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"event": event, **record}, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
    settings["on_attempt"] = observe
    def progress(detail):
        state["progress"] = detail
        save_state()
    settings["on_progress"] = progress
    try:
        result = extract_candidates(index, release.ontology, release.binding(), llm_client=bridge.client,
                                    model=bridge.MODEL, run_id=run_id, settings=settings)
    except BaseException as exc:
        state.update(status="interrupted_or_failed", error_type=type(exc).__name__, error=str(exc))
        save_state()
        raise
    result["checkpoint_path"] = str(pending)
    try:
        manifest = bridge.write_v3_run(result["candidates"], index, release.ontology, run_id=run_id, extraction_report=result)
    except BaseException as exc:
        state.update(status="persistence_failed", error_type=type(exc).__name__, error=str(exc))
        save_state()
        raise
    state.update(status=result["status"], final_run_path=str(pending.parent / run_id))
    save_state()
    for target, payload in ((bridge.OUTPUT_JSON_PATH, []), (bridge.DISCARDED_TRIPLETS_PATH, [])):
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    bridge.write_v2_outputs(result["candidates"], [], result["candidates"], [])
    evidence_path = Path(bridge.EVIDENCE_MD_PATH)
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text("# 来源候选引文（定位不代表语义通过）\n\n" + "\n\n".join(
        f"## {c['candidate_id']}\n" + "\n".join(c["evidence_quotes"]) for c in result["candidates"]), encoding="utf-8")
    print(json.dumps({"run_id": manifest["run_id"], "candidate_count": len(result["candidates"]),
                      "extraction_status": result["status"], "model_calls": result["model_calls"]}, ensure_ascii=False))
    return 0 if result["status"] == "completed_for_selected_policy" else 2
