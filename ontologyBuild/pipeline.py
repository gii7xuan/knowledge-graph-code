"""Unified ontology extraction pipeline.

This is the default entry point for ontology candidate extraction. It keeps run
artifacts isolated under runs/ontology/<run_id>/ and writes only compatibility
snapshots for existing review pages.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ontologyBuild.base_ontology_audit import audit_ontology
from ontologyBuild.candidate_validator import (
    empty_candidates,
    validate_candidate_batch,
    write_validation_artifacts,
)
from ontologyBuild.config import (
    OntologyPipelineConfig,
    create_llm_client,
    public_config,
)
from ontologyBuild.context_builder import (
    OntologyContextBuilder,
    load_ontology,
)
from ontologyBuild.document_preprocessor import (
    preprocess_markdown,
    write_preprocess_artifacts,
)
from ontologyBuild.ontology_candidate import (
    ChunkExtractionError,
    build_compact_ontology_indexes,
    extract_candidates_from_chunk,
)
from ontologyBuild.ontology_normalizer import normalize_candidate_data
from ontologyBuild.review_module import review_candidates
from llm_runtime import JsonCheckpoint, RequestGate, SplitPool, bounded_results, fingerprint


ROOT = PROJECT_ROOT
RUNS_DIR = ROOT / "runs" / "ontology"
BASE_ONTOLOGY_PATH = ROOT / "ontology" / "ontology.json"
LEGACY_CANDIDATES_PATH = ROOT / "ontologyBuild" / "ontology_candidates.json"
LEGACY_RAW_CANDIDATES_PATH = ROOT / "ontologyBuild" / "ontology_candidates_raw.json"
LEGACY_REVIEW_RESULT_PATH = ROOT / "ontologyBuild" / "ontology_review_result.json"
LEGACY_REVIEW_LOG_PATH = ROOT / "ontologyBuild" / "ontology_review_log.json"
LEGACY_BUILD_MODULES_PATH = ROOT / "ontologyBuild" / "ontology_modules.json"
LEGACY_ONTOLOGY_MODULES_PATH = ROOT / "ontology" / "ontology_modules.json"
LEGACY_TOPIC_MAPPING_PATH = ROOT / "ontology" / "topic_schema_mapping.json"
LEGACY_ONTOLOGY_PREVIEW_PATH = ROOT / "ontologyBuild" / "ontology_preview.json"
CURRENT_POINTER_PATH = RUNS_DIR / "current.json"

RESULT_FIELDS = (
    "candidate_classes",
    "candidate_object_properties",
    "candidate_datatype_properties",
    "candidate_constraints",
    "ontology_mapping",
    "uncertain_candidates",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def write_json(path: str | Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(8):
        try:
            os.replace(tmp_path, path)
            break
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(min(.1 * 2 ** attempt, 1))


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stable_candidate_id(run_id: str, section: str, item: dict[str, Any], index: int) -> str:
    evidence = item.get("evidence") or []
    evidence_text = ""
    if evidence and isinstance(evidence[0], dict):
        evidence_text = f"{evidence[0].get('chunk_id', '')}|{evidence[0].get('text', '')}"
    name = item.get("name") or item.get("property_name") or item.get("text_mention") or ""
    endpoints = f"{item.get('domain_candidate', '')}|{item.get('range_candidate', '')}|{item.get('range_datatype', '')}"
    digest = hashlib.sha1(f"{run_id}\n{section}\n{name}\n{endpoints}\n{evidence_text}\n{index}".encode("utf-8")).hexdigest()[:12]
    return f"{section}_{digest}"


def attach_run_metadata(
    candidates: dict[str, list[dict[str, Any]]],
    *,
    chunks_by_id: dict[str, dict[str, Any]],
    module_index: dict[str, Any],
    run_id: str,
) -> dict[str, list[dict[str, Any]]]:
    for section in RESULT_FIELDS:
        for index, item in enumerate(candidates.get(section, []) or []):
            if not isinstance(item, dict):
                continue
            evidence = item.get("evidence") or []
            chunk_id = evidence[0].get("chunk_id") if evidence and isinstance(evidence[0], dict) else None
            chunk = chunks_by_id.get(chunk_id, {})
            item.setdefault("source_module", module_index.get("chunks", {}).get(chunk_id))
            item.setdefault("source_section_id", chunk.get("section_id"))
            item.setdefault("source_document_id", chunk.get("document_id"))
            item.setdefault("candidate_revision", 1)
            item.setdefault("run_id", run_id)
            item.setdefault("candidate_id", stable_candidate_id(run_id, section, item, index))
    return candidates


def merge_candidate_batches(batches: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    result = empty_candidates()
    for batch in batches:
        for field in RESULT_FIELDS:
            result[field].extend(batch.get(field, []) or [])
    return result


class _MockMessage:
    def __init__(self, content: str):
        self.content = content


class _MockChoice:
    def __init__(self, content: str):
        self.message = _MockMessage(content)


class _MockResponse:
    def __init__(self, content: str):
        self.choices = [_MockChoice(content)]


class MockOntologyClient:
    """Offline client for tests and smoke checks."""

    is_mock_ontology_client = True

    class _Chat:
        class _Completions:
            def create(self, **kwargs):
                prompt = "\n".join(message.get("content", "") for message in kwargs.get("messages", []))
                compact = 'JSON 结构示例：' in prompt
                chunk_id = "mock_chunk"
                marker = "chunk_id:"
                if marker in prompt:
                    chunk_id = prompt.split(marker, 1)[1].splitlines()[0].strip() or chunk_id
                chunk_text = prompt.split("chunk_text:", 1)[-1]
                evidence = chunk_text.strip().splitlines()[0].strip() if chunk_text.strip() else ""
                name = ""
                for pattern in (
                    r"([\u4e00-\u9fa5A-Za-z0-9]{2,24})(?:是指|定义为|称为)",
                    r"(?:称为|叫作|叫做)([\u4e00-\u9fa5A-Za-z0-9]{2,24})",
                ):
                    import re

                    match = re.search(pattern, chunk_text)
                    if match:
                        name = match.group(1).strip()
                        break
                result = {} if compact else empty_candidates()
                evidence = ""
                for line in chunk_text.splitlines():
                    line = line.strip()
                    if name and name in line:
                        evidence = line
                        break
                if name and evidence and compact:
                    result['classes'] = [{'name': name, 'definition': evidence, 'evidence': [evidence]}]
                elif name and evidence:
                    result["candidate_classes"].append(
                        {
                            "name": name,
                            "normalized_name": name,
                            "parent_candidate": None,
                            "definition_candidate": evidence,
                            "status": "new_candidate",
                            "matched_existing_class": None,
                            "evidence": [{"chunk_id": chunk_id, "text": evidence}],
                            "confidence": 0.7,
                            "reason": "mock client 从定义句生成候选。",
                        }
                    )
                return _MockResponse(json.dumps(result, ensure_ascii=False))

        def __init__(self):
            self.completions = self._Completions()

    def __init__(self):
        self.chat = self._Chat()


def create_run_dir(run_id: str) -> Path:
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    (run_dir / "raw_responses").mkdir(parents=True, exist_ok=True)
    return run_dir


def snapshot_inputs(run_dir: Path, markdown_path: Path, ontology_path=None) -> dict[str, Any]:
    ontology_path=Path(ontology_path) if ontology_path is not None else BASE_ONTOLOGY_PATH
    snapshot = {
        "markdown": {
            "path": str(markdown_path),
            "sha256": sha256_file(markdown_path),
        },
        "ontology": {
            "path": str(ontology_path),
            "sha256": sha256_file(ontology_path) if ontology_path.exists() else "",
        },
    }
    if ontology_path.exists():
        shutil.copy2(ontology_path, run_dir / "ontology_snapshot.json")
    return snapshot


def extraction_client(config: OntologyPipelineConfig, llm_client=None):
    if llm_client is not None:
        return llm_client
    if config.extraction_engine == "mock":
        return MockOntologyClient()
    return create_llm_client(config)


def extract_with_llm(
    chunks: list[dict[str, Any]],
    *,
    config: OntologyPipelineConfig,
    client,
    context_builder: OntologyContextBuilder,
    module_index: dict[str, Any],
    run_id: str,
    progress_callback=None,
    verified_successes=None,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], dict[str, Any]]:
    ordered = {}
    retry_count = config.max_retries + 1
    total_chunks = len(chunks)
    gate = RequestGate(config.ontology_max_workers, config.rpm_limit, config.tpm_limit)
    checkpoint = JsonCheckpoint(config.checkpoint_dir or RUNS_DIR / "checkpoints", config.resume_from_checkpoint)
    source_version = sha256_file(SCRIPT_DIR / "ontology_candidate.py")
    full_context = getattr(context_builder, 'full_context', None)
    full_ontology_indexes = build_compact_ontology_indexes(full_context) if full_context is not None else None
    checkpoint_namespace = fingerprint([source_version, full_ontology_indexes])
    started = time.monotonic()
    def extract(chunk):
        reused = (verified_successes or {}).get(chunk['chunk_id'])
        if reused is None:
            context = context_builder.for_chunk(chunk)
            key = fingerprint(["ontology_chunk_v3", checkpoint_namespace, chunk, context, config.model,
                               config.openai_base_url or config.qwen_base_url, config.extraction_engine,
                               config.max_output_tokens, config.stream_responses, config.thinking_mode, config.compact_output, config.adaptive_retry_chunk_size, config.adaptive_retry_chunk_overlap])
        try:
            chunk_result = deepcopy(reused['payload']) if reused is not None else checkpoint.get(key)
            resumed = chunk_result is not None
            if not resumed:
                chunk_result = extract_candidates_from_chunk(
                    chunk, retry_count=retry_count, ontology_context=context, llm_client=client,
                    model=config.model or "mock-model", max_output_tokens=config.max_output_tokens,
                    stream_responses=config.stream_responses and config.extraction_engine != 'mock',
                    thinking_mode=config.thinking_mode,
                    compact_output=config.compact_output,
                    adaptive_retry_chunk_size=config.adaptive_retry_chunk_size,
                    adaptive_retry_chunk_overlap=config.adaptive_retry_chunk_overlap,
                    request_gate=gate, split_pool=split_pool,
                    checkpoint=checkpoint, checkpoint_namespace=checkpoint_namespace,
                    full_ontology_indexes=full_ontology_indexes,
                    fail_fast_model_errors=config.fail_fast_model_errors,
                )
                checkpoint.put(key, chunk_result)
            count = sum(len(chunk_result.get(field, [])) for field in RESULT_FIELDS)
            return chunk_result, {"chunk_id": chunk["chunk_id"], "status": "succeeded_empty" if count == 0 else "succeeded",
                                  "candidate_count": count, "resumed": resumed}
        except ChunkExtractionError as exc:
            return None, {"chunk_id": chunk["chunk_id"], "status": "failed", "error": str(exc), "attempts": exc.attempts}
        except Exception as exc:
            if getattr(exc, "abort_source_dispatch", False):
                raise
            return None, {"chunk_id": chunk["chunk_id"], "status": "failed", "error": str(exc)}
    with SplitPool(config.ontology_max_workers) as split_pool:
        # Materialize proven successes first; keep source ordinals for the final
        # merge so scheduling order never changes the resulting source order.
        work_items = sorted(enumerate(chunks),
            key=lambda item: (item[1]['chunk_id'] not in (verified_successes or {}), item[0]))
        for scheduled_ordinal, result in bounded_results(extract, [item[1] for item in work_items], config.ontology_max_workers):
            ordinal = work_items[scheduled_ordinal][0]
            ordered[ordinal] = result
            state = result[1]
            detail = {"completed_chunks": len(ordered), "total_chunks": total_chunks,
                      "failed_chunks": sum(item[1]["status"] == "failed" for item in ordered.values()),
                      "resumed_chunks": sum(item[1].get("resumed", False) for item in ordered.values()),
                      "elapsed_seconds": time.monotonic()-started}
            fresh_completed = len(ordered) - detail['resumed_chunks']
            detail["estimated_remaining_seconds"] = (
                detail["elapsed_seconds"] / fresh_completed * (total_chunks-len(ordered))
                if fresh_completed else None)
            print(f"[ontology] {len(ordered)}/{total_chunks} chunk={state['chunk_id']} status={state['status']} candidates={state.get('candidate_count', 0)}", flush=True)
            if progress_callback:
                progress_callback(detail)
    batches = [result for _, (result, _) in sorted(ordered.items()) if result is not None]
    chunk_status = [state for _, (_, state) in sorted(ordered.items())]
    stats = {
        "total_chunks": len(chunks),
        "successful_chunks": sum(1 for item in chunk_status if item["status"] in {"succeeded", "succeeded_empty"}),
        "failed_chunks": sum(1 for item in chunk_status if item["status"] == "failed"),
        "legal_empty_chunks": sum(item["status"] == "succeeded_empty" for item in chunk_status),
        "resumed_chunks": sum(item.get("resumed", False) for item in chunk_status),
        "elapsed_seconds": time.monotonic()-started,
        "model_calls": gate.calls,
        "usage_tokens": gate.usage_tokens,
        "checkpoint_dir": str(checkpoint.directory),
    }
    return merge_candidate_batches(batches), chunk_status, stats


def run_status_from_stats(stats: dict[str, int], candidate_count: int) -> str:
    total = stats.get("total_chunks", 0)
    failed = stats.get("failed_chunks", 0)
    success = stats.get("successful_chunks", 0)
    if total == 0:
        return "failed"
    if failed == total:
        return "failed"
    if failed:
        return "partial"
    if success == total and candidate_count == 0:
        return "succeeded_empty"
    return "succeeded"


def build_review_result(candidates: dict[str, Any], *, review_mode: str, reviewer: str, run_id: str,
                        skip_human_ontology_review: bool = False) -> dict[str, Any]:
    flat = []
    type_map = {
        "candidate_classes": "class",
        "candidate_object_properties": "object_property",
        "candidate_datatype_properties": "datatype_property",
        "candidate_constraints": "constraint",
        "ontology_mapping": "mapping",
        "uncertain_candidates": "uncertain",
    }
    for section, candidate_type in type_map.items():
        for item in candidates.get(section, []) or []:
            if isinstance(item, dict):
                copied = dict(item)
                copied.setdefault("candidate_type", candidate_type)
                copied.setdefault("run_id", run_id)
                copied.setdefault("candidate_revision", 1)
                flat.append(copied)
    result = review_candidates(flat, review_mode=review_mode, reviewer=reviewer,
                              skip_human_ontology_review=skip_human_ontology_review)
    result["run_id"] = run_id
    result["generated_at"] = now_iso()
    result["note"] = "已通过只表示候选审核通过，尚未发布到正式 ontology/ontology.json。"
    return result


def write_compatibility_outputs(
    *,
    normalized: dict[str, Any],
    raw_candidates: dict[str, Any],
    review_result: dict[str, Any],
) -> None:
    write_json(LEGACY_RAW_CANDIDATES_PATH, raw_candidates)
    write_json(LEGACY_CANDIDATES_PATH, normalized["candidates"])
    write_json(LEGACY_BUILD_MODULES_PATH, normalized["modules"])
    write_json(LEGACY_ONTOLOGY_MODULES_PATH, normalized["modules"])
    write_json(LEGACY_TOPIC_MAPPING_PATH, normalized["topic_mapping"])
    write_json(LEGACY_ONTOLOGY_PREVIEW_PATH, normalized["ontology_preview"])
    write_json(LEGACY_REVIEW_RESULT_PATH, review_result)
    write_json(LEGACY_REVIEW_LOG_PATH, review_result.get("review_log", []))


def run_ontology_pipeline(
    markdown_path: str | Path,
    config: OntologyPipelineConfig | None = None,
    *,
    llm_client=None,
    progress_callback=None,
    write_compatibility: bool = True,
    base_ontology_path=None,
    llm_ontology_reviewer=None,
    resume_successes_path=None,
    retry_failed_run_path=None,
    book_source: Path | None = None,
) -> dict[str, Any]:
    config = config or OntologyPipelineConfig.from_env()
    config.validate()
    if not config.skip_llm_ontology_review and llm_ontology_reviewer is None:
        raise ValueError('LLM ontology review explicitly enabled but no reviewer configured')
    markdown_path = Path(markdown_path).resolve()
    if not markdown_path.exists() or markdown_path.suffix.lower() not in {".md", ".markdown"}:
        raise ValueError("请选择存在的 Markdown 文档")
    from document.corpus_registry import ensure_model_source
    ensure_model_source(markdown_path, PROJECT_ROOT, book_source=book_source)

    frozen_filter_report = None
    prior = None
    if retry_failed_run_path or resume_successes_path:
        if retry_failed_run_path:
            if resume_successes_path or config.max_chunks is not None:
                raise ValueError('failed-only recovery cannot combine other scope limits or checkpoint receipts')
            previous_dir = Path(retry_failed_run_path).resolve()
        else:
            receipt = json.loads(Path(resume_successes_path).read_text(encoding='utf-8'))
            previous_dir = RUNS_DIR / receipt['previous_run_id']
        prior = json.loads((previous_dir / 'manifest.json').read_text(encoding='utf-8'))
        if prior['input_snapshot']['markdown']['sha256'] != sha256_file(markdown_path):
            raise ValueError('ontology recovery source changed')
        config = replace(config, chunk_size=prior['config']['chunk_size'], chunk_overlap=prior['config']['chunk_overlap'])
        frozen_filter_report = json.loads((previous_dir / 'chunk_filter_report.json').read_text(encoding='utf-8'))

    run_id = f"{now_stamp()}_{hashlib.sha1(str(markdown_path).encode('utf-8')).hexdigest()[:8]}"
    run_dir = create_run_dir(run_id)
    manifest: dict[str, Any] = {
        "run_id": run_id,
        "status": "running",
        "started_at": now_iso(),
        "finished_at": None,
        "markdown_path": str(markdown_path),
        "config": public_config(config),
        "outputs": {},
        "stage_status": {},
        "errors": [],
    }
    write_json(run_dir / "manifest.json", manifest)

    try:
        from ontologyBuild.release_catalog import ReleaseCatalog
        release_root = (Path(config.project_root) / 'runs' / 'ontology_releases') if write_compatibility else run_dir / 'releases'
        catalog_base = ReleaseCatalog(release_root).current()
        expected_base_release_id = catalog_base.manifest['release_id'] if catalog_base else None
        base_path = (Path(base_ontology_path).resolve() if base_ontology_path is not None else
                     catalog_base.snapshot_path if catalog_base else BASE_ONTOLOGY_PATH)
        from ontologyBuild.domain_context import empty_ontology, domain_of
        if not base_path.exists() and config.base_policy=='draft':
            # A cleared installation can generate an initial draft. The empty
            # seed is run-scoped and is never registered as a published ontology.
            base_path=run_dir/'bootstrap_base.json'
            write_json(base_path,empty_ontology(config.domain))
            manifest['base_origin']='empty_run_scoped_bootstrap'
            manifest['published_base_used']=False
        if config.domain and base_path.exists():
            base=json.loads(base_path.read_text(encoding='utf-8'))
            if domain_of(base)!=config.domain:
                if any(base.get(k) for k in ('classes','object_properties','data_properties')):
                    raise ValueError('configured domain differs from the nonempty base ontology; select the correct base explicitly')
                base_path=run_dir/'bootstrap_base.json'
                write_json(base_path,empty_ontology(config.domain))
                manifest['base_origin']='empty_run_scoped_bootstrap';manifest['published_base_used']=False
        manifest["input_snapshot"] = snapshot_inputs(run_dir, markdown_path,base_path)
        audit = audit_ontology(base_path)
        write_json(run_dir / "base_audit.json", audit)
        manifest["stage_status"]["base_audit"] = "passed" if audit["passed"] else "failed"
        if config.base_policy == "strict" and not audit["passed"] and not (config.auto_publish_ontology and config.skip_human_ontology_review):
            raise RuntimeError("基础本体审计未通过；可修复本体后重试，或显式设置 ONTOLOGY_BASE_POLICY=draft 生成候选草案")

        preprocess = preprocess_markdown(
            markdown_path,
            max_chunks=config.max_chunks,
            chunk_size=config.chunk_size,
            chunk_overlap=config.chunk_overlap,
            ontology_name=config.ontology_name,
            module_rules=config.module_rules,
            frozen_filter_report=frozen_filter_report,
        )
        write_preprocess_artifacts(preprocess, run_dir)
        manifest["stage_status"]["document_preprocess"] = "passed"
        chunks = preprocess["included_chunks"]
        if not chunks:
            raise RuntimeError("文档过滤后没有可抽取正文片段")

        extraction_chunks, inherited_rows, inherited_candidates = chunks, [], None
        if retry_failed_run_path:
            previous = prior
            previous_rows = json.loads((previous_dir / 'raw_responses/chunk_status.json').read_text(encoding='utf-8'))
            by_id = {row['chunk_id']: row for row in previous_rows}
            if len(by_id) != len(previous_rows) or set(by_id) != {c['chunk_id'] for c in chunks}:
                raise ValueError('failed-only recovery source scopes differ')
            if any(row['status'] not in {'succeeded', 'succeeded_empty', 'failed'} for row in previous_rows):
                raise ValueError('previous run contains unclassified scopes')
            inherited_rows = [dict(row, resumed=True,
                                   source_run_id=row.get('source_run_id') or previous['run_id'],
                                   reuse_run_id=previous['run_id'],
                                   extraction_model=row.get('extraction_model') or previous['config']['model'])
                              for row in previous_rows if row['status'] in {'succeeded', 'succeeded_empty'}]
            extraction_chunks = [c for c in chunks if by_id[c['chunk_id']]['status'] == 'failed']
            inherited_candidates = json.loads((previous_dir / 'raw_candidates.json').read_text(encoding='utf-8'))
            manifest['failed_only_recovery'] = {'previous_run_id': previous['run_id'],
                'previous_model': previous['config']['model'], 'retry_model': config.model,
                'reused_successful_chunks': len(inherited_rows), 'requested_retry_chunks': len(extraction_chunks),
                'previous_raw_candidates_sha256': sha256_file(previous_dir / 'raw_candidates.json'),
                'previous_chunk_status_sha256': sha256_file(previous_dir / 'raw_responses/chunk_status.json')}
            write_json(run_dir / 'reused_chunk_status.json', inherited_rows)
            write_json(run_dir / 'retry_chunk_ids.json', [c['chunk_id'] for c in extraction_chunks])

        ontology = load_ontology(base_path)
        verified_successes = {}
        if resume_successes_path:
            if (receipt['source_snapshot'] != prior['input_snapshot']
                    or receipt['source_snapshot']['markdown']['sha256'] != sha256_file(markdown_path)
                    or receipt['source_snapshot']['ontology']['sha256'] != sha256_file(base_path)
                    or receipt['previous_model'] != config.model):
                raise ValueError('successful checkpoint source/ontology/model binding mismatch')
            for field in ('chunk_size', 'chunk_overlap', 'context_max_chars', 'domain', 'module_rules'):
                if prior['config'].get(field) != public_config(config).get(field):
                    raise ValueError('successful checkpoint context configuration changed: ' + field)
            included_ids = {chunk['chunk_id'] for chunk in chunks}
            for identity, record in receipt['chunks'].items():
                original = json.loads(Path(record['checkpoint_file']).read_text(encoding='utf-8'))
                if (identity not in included_ids or original['payload'] != record['payload']
                        or original['payload_hash'] != fingerprint(record['payload'])
                        or record['payload_hash'] != original['payload_hash']):
                    raise ValueError('successful checkpoint receipt does not match its immutable payload')
                verified_successes[identity] = record
            manifest['checkpoint_reuse'] = {'previous_run_id': receipt['previous_run_id'],
                'verified_chunks': len(verified_successes), 'receipt': str(Path(resume_successes_path).resolve()),
                'old_model_outputs_preserved': True}
        context_builder = OntologyContextBuilder(
            ontology,
            ontology_path=base_path,
            max_chars=config.context_max_chars,
            document_id=preprocess["document_id"],
        )
        context_summary = context_builder.summary()
        write_json(run_dir / "context_summary.json", context_summary)
        manifest["context_summary"] = context_summary
        manifest["stage_status"]["context_build"] = "passed"

        client = extraction_client(config, llm_client=llm_client)
        last_manifest_write = [0.0]
        def extraction_progress(detail):
            if retry_failed_run_path:
                detail = {**detail, 'retry_completed_chunks': detail['completed_chunks'],
                    'retry_total_chunks': len(extraction_chunks),
                    'completed_chunks': len(inherited_rows) + detail['completed_chunks'],
                    'total_chunks': len(chunks),
                    'resumed_chunks': len(inherited_rows) + detail.get('resumed_chunks', 0)}
            manifest["progress"] = detail
            now = time.monotonic()
            done = detail.get("completed_chunks", 0)
            total = detail.get("total_chunks", 0)
            if done == 0 or (total and done >= total) or now - last_manifest_write[0] >= 2.0:
                write_json(run_dir / "manifest.json", manifest)
                last_manifest_write[0] = now
            if progress_callback:
                progress_callback(manifest)
        extraction_progress({'completed_chunks': 0, 'total_chunks': len(extraction_chunks),
            'failed_chunks': 0, 'resumed_chunks': 0, 'elapsed_seconds': 0.0, 'model_calls': 0})
        raw_candidates, chunk_status, extraction_stats = extract_with_llm(
            extraction_chunks,
            config=config,
            client=client,
            context_builder=context_builder,
            module_index=preprocess["module_index"],
            run_id=run_id,
            progress_callback=extraction_progress,
            verified_successes=verified_successes,
        )
        if retry_failed_run_path:
            write_json(run_dir / 'retry_raw_candidates.json', raw_candidates)
            write_json(run_dir / 'retry_chunk_status.json', chunk_status)
            raw_candidates = merge_candidate_batches([inherited_candidates, raw_candidates])
            all_rows = {row['chunk_id']: row for row in [*inherited_rows, *chunk_status]}
            chunk_status = [all_rows[c['chunk_id']] for c in chunks]
            extraction_stats.update(total_chunks=len(chunks),
                successful_chunks=sum(r['status'] in {'succeeded', 'succeeded_empty'} for r in chunk_status),
                failed_chunks=sum(r['status'] == 'failed' for r in chunk_status),
                legal_empty_chunks=sum(r['status'] == 'succeeded_empty' for r in chunk_status),
                resumed_chunks=len(inherited_rows) + extraction_stats['resumed_chunks'],
                retry_scope_count=len(extraction_chunks))
        candidate_count = sum(len(raw_candidates.get(field, [])) for field in RESULT_FIELDS)
        extraction_status = run_status_from_stats(extraction_stats, candidate_count)
        write_json(run_dir / "raw_candidates.json", raw_candidates)
        write_json(run_dir / "raw_responses" / "chunk_status.json", chunk_status)
        manifest["stage_status"]["candidate_extraction"] = extraction_status
        manifest["extraction_stats"] = extraction_stats
        if extraction_status == "failed":
            raise RuntimeError("所有文档片段抽取失败，已保留失败清单")

        validation = validate_candidate_batch(raw_candidates, chunks, ontology_path=base_path)
        write_validation_artifacts(validation, run_dir)
        manifest["stage_status"]["candidate_validation"] = "passed" if validation["passed"] else "partial"

        validated_candidates = validation.get("validated_candidates", empty_candidates())
        validated_candidates = attach_run_metadata(
            validated_candidates,
            chunks_by_id={chunk["chunk_id"]: chunk for chunk in chunks},
            module_index=preprocess["module_index"],
            run_id=run_id,
        )
        write_json(run_dir / "validated_candidates.json", validated_candidates)

        normalized = normalize_candidate_data(
            ontology,
            validated_candidates,
            preprocess["module_index"],
            corpus_role=config.corpus_role,
            allow_new_concepts=config.auto_accept_new,
        )
        write_json(run_dir / "normalized_candidates.json", normalized["candidates"])
        write_json(run_dir / "ontology_modules.json", normalized["modules"])
        write_json(run_dir / "topic_schema_mapping.json", normalized["topic_mapping"])
        write_json(run_dir / "ontology_preview.json", normalized["ontology_preview"])
        manifest["stage_status"]["normalization"] = "passed"

        if not config.skip_llm_ontology_review:
            # This optional hook is explicit; the normal build never dispatches
            # an extra semantic-review model request.
            reviewed = llm_ontology_reviewer(deepcopy(normalized['candidates']), chunks=chunks)
            if not isinstance(reviewed, dict) or set(reviewed) != set(normalized['candidates']):
                raise ValueError('configured LLM reviewer returned an invalid candidate batch')
            normalized['candidates'] = reviewed
        manifest['stage_status']['llm_ontology_review'] = 'skipped' if config.skip_llm_ontology_review else 'completed'
        review_result = build_review_result(
            normalized["candidates"],
            review_mode='auto' if config.skip_human_ontology_review else config.review_mode,
            reviewer="system",
            run_id=run_id,
            skip_human_ontology_review=config.skip_human_ontology_review,
        )
        write_json(run_dir / "review_result.json", review_result)
        (run_dir / "review_log.jsonl").write_text(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in review_result.get("review_log", [])),
            encoding="utf-8",
        )
        manifest["stage_status"]["review_queue"] = "passed"

        if config.auto_publish_ontology:
            if not config.skip_human_ontology_review and review_result.get('pending_review_candidates'):
                manifest['stage_status']['auto_publish'] = 'awaiting_human_review'
            else:
                from ontologyBuild.ontology_normalizer import export_formal_schema
                from ontologyBuild.auto_publish import auto_lint_and_enrich_ontology
                from ontologyBuild.release_service import publish_and_activate_release
                publication_candidates = normalized['candidates']
                if not config.skip_human_ontology_review:
                    accepted = {item['candidate_id'] for item in review_result.get('accepted_candidates', [])}
                    publication_candidates = {section: [item for item in items if item.get('candidate_id') in accepted]
                                              for section, items in publication_candidates.items()}
                manifest['stage_status']['auto_publish'] = 'linting'
                formal_schema, lint_report = auto_lint_and_enrich_ontology(export_formal_schema(
                    ontology, publication_candidates, source_chunks=chunks, allow_new_concepts=config.auto_accept_new,
                    pruning_options=config.pruning_options()))
                lint_report['run_id'] = run_id
                lint_report['upstream_validation_summary'] = validation.get('quality_report', {})
                formal_path = Path(config.project_root) / 'ontology' / 'ontology.json' if write_compatibility else run_dir / 'ontology.json'
                if config.corpus_role in {'validation', 'test'}:
                    # These explicitly held-out inputs may publish only within
                    # this run, never into the installation's training ontology.
                    release_root, formal_path = run_dir / 'releases', run_dir / 'ontology.json'
                    expected_base_release_id = None
                write_json(run_dir / 'auto_publish_report.json', lint_report)
                write_json(run_dir / 'formal_schema.json', formal_schema)
                manifest['stage_status']['auto_publish'] = 'publishing'
                release = publish_and_activate_release(formal_schema, release_root, formal_path=formal_path,
                    report=lint_report, expected_base_release_id=expected_base_release_id)
                manifest.update(release.binding(), auto_publish_summary={'repair_count': lint_report['repair_count'],
                    'quality_metrics': lint_report['quality_metrics'], 'warnings': lint_report['warnings'],
                    'candidate_export_stats': lint_report['candidate_export_stats'],
                    'report_path': str(release.path / 'auto_publish_report.json'), 'formal_path': str(formal_path),
                    'message': '已自动体检并发布'})
                review_result.update(release.binding(), auto_publish_summary=manifest['auto_publish_summary'],
                    human_review_required=False, publication_status='published', note='已自动体检并发布，可直接用于三元组抽取与审核。')
                if config.skip_human_ontology_review:
                    # Publication is controlled by lint, rather than the legacy
                    # confidence-based manual queue. Keep excluded inputs visible.
                    published_ids = {row['candidate_id'] for row in formal_schema.get('normalization', {}).get('exported_candidates', [])}
                    all_items = [item for field in ('accepted_candidates', 'pending_review_candidates', 'rejected_candidates', 'deferred_candidates')
                                 for item in review_result.get(field, [])]
                    review_result['accepted_candidates'] = [dict(item, final_decision='accepted', decision_source='system:auto_lint')
                                                            for item in all_items if item.get('candidate_id') in published_ids]
                    review_result['rejected_candidates'] = [dict(item, final_decision='rejected', decision_source='system:auto_lint')
                                                            for item in all_items if item.get('candidate_id') not in published_ids]
                    review_result['pending_review_candidates'] = []
                    review_result['deferred_candidates'] = []
                    from ontologyBuild.review_module import summarize_review_result, create_review_log
                    review_result['prepublication_review_log'] = review_result.get('review_log', [])
                    review_result['review_log'] = [create_review_log(item, ['确定性体检自动发布结果'], 'system:auto_lint')
                        for item in review_result['accepted_candidates'] + review_result['rejected_candidates']]
                    review_result['summary'] = summarize_review_result(review_result)
                write_json(run_dir / 'review_result.json', review_result)
                (run_dir / 'review_log.jsonl').write_text('\n'.join(json.dumps(item, ensure_ascii=False)
                    for item in review_result.get('review_log', [])), encoding='utf-8')
                manifest['stage_status']['auto_publish'] = 'published'
        else:
            manifest['stage_status']['auto_publish'] = 'disabled'

        if write_compatibility:
            write_compatibility_outputs(
                normalized=normalized,
                raw_candidates=raw_candidates,
                review_result=review_result,
            )

        manifest["status"] = extraction_status
        manifest["finished_at"] = now_iso()
        manifest["outputs"] = {
            "run_dir": str(run_dir),
            "raw_candidates": str(run_dir / "raw_candidates.json"),
            "validated_candidates": str(run_dir / "validated_candidates.json"),
            "review_result": str(run_dir / "review_result.json"),
        }
        if write_compatibility:
            manifest["outputs"]["legacy_candidates"] = str(LEGACY_CANDIDATES_PATH)
            manifest["outputs"]["legacy_review_result"] = str(LEGACY_REVIEW_RESULT_PATH)
        manifest["candidate_counts"] = normalized["candidate_counts"]
        write_json(run_dir / "manifest.json", manifest)
        write_json(CURRENT_POINTER_PATH, {"run_id": run_id, "run_dir": str(run_dir), "manifest": str(run_dir / "manifest.json")})
        if progress_callback:
            progress_callback(manifest)
        return manifest
    except Exception as exc:
        if hasattr(exc, 'report'):
            write_json(run_dir / 'auto_publish_report.json', exc.report)
            manifest['stage_status']['auto_publish'] = 'lint_failed'
        elif manifest['stage_status'].get('auto_publish') == 'linting':
            manifest['stage_status']['auto_publish'] = 'lint_failed'
            write_json(run_dir / 'auto_publish_report.json', {'passed': False, 'run_id': run_id,
                'validation': {'valid': False, 'errors': [{'code': 'LINT_OR_EXPORT_FAILED', 'detail': str(exc)}]}})
        elif manifest['stage_status'].get('auto_publish') == 'publishing':
            manifest['stage_status']['auto_publish'] = 'publish_failed'
        manifest["status"] = "failed"
        manifest["finished_at"] = now_iso()
        manifest["errors"].append({"message": str(exc), "type": type(exc).__name__})
        write_json(run_dir / "manifest.json", manifest)
        if progress_callback:
            progress_callback(manifest)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="运行本体候选抽取流水线")
    parser.add_argument("--input", default=os.environ.get("ONTOLOGY_MARKDOWN_FILE", ""), help="Markdown 文档路径")
    parser.add_argument("--mock", action="store_true", help="使用离线 mock client，不调用真实模型")
    parser.add_argument("--max-chunks", type=int, default=None, help="限制抽取片段数")
    parser.add_argument("--base-policy", choices=["strict", "draft"], default=None)
    parser.add_argument("--write-current", action="store_true", help="同时更新当前工作台兼容 JSON")
    parser.add_argument('--auto-publish-ontology', action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument('--skip-human-ontology-review', action=argparse.BooleanOptionalAction, default=None)
    args = parser.parse_args()
    if not args.input:
        raise SystemExit("请通过 --input 或 ONTOLOGY_MARKDOWN_FILE 指定 Markdown 文档")
    overrides: dict[str, Any] = {}
    for name in ('auto_publish_ontology', 'skip_human_ontology_review'):
        if getattr(args, name) is not None:
            overrides[name] = getattr(args, name)
    if args.mock:
        overrides["extraction_engine"] = "mock"
        overrides["model"] = "mock-model"
    if args.max_chunks is not None:
        overrides["max_chunks"] = args.max_chunks
    if args.base_policy:
        overrides["base_policy"] = args.base_policy
    config = OntologyPipelineConfig.from_env(**overrides)
    manifest = run_ontology_pipeline(args.input, config, write_compatibility=args.write_current)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
