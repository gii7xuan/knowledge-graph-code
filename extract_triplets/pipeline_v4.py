"""Bounded, audited, ontology-guided extraction that retains source candidates."""

from __future__ import annotations

import hashlib
import json
import time
import threading
import os
import re
from copy import deepcopy
from types import SimpleNamespace
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from uuid import uuid4

from document.snapshot import read_snapshot, json_hash
from document.hierarchy_index import split_markdown_text, build_document_index
from document.index_integrity import validate_document_index
from ontologyBuild.document_preprocessor import EXERCISE_TITLE, normalize_heading_number
from schema.subontology_retriever import SubOntologyRetriever
from .candidate_contract import (LEGACY_RESPONSE_SCHEMA, RESPONSE_SCHEMA, SPARSE_QUALIFIER_WIRE,
                                 CandidateNormalizationContext, normalize_candidate)
from llm_runtime import (CallBudget, JsonCheckpoint, RequestGate, fingerprint,
                         performance_options, retryable_error, retry_delay, atomic_write_json, boolean,
                         error_chain, ModelServiceError as ExtractionModelError, model_service_error)

PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "extraction_v5.txt"
DEFAULT_CHUNK_SIZE = 1600
DEFAULT_CHUNK_OVERLAP = 150
DEFAULT_MAX_TOKENS = 8192
DEFAULT_SPLIT_DEPTH = 1


def prompt_template():
    text = PROMPT_PATH.read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def compact_contract():
    """A wire example, rather than a full repeated JSON Schema."""
    item = {'head': '主体原文', 'surface_relation': '谓词原文', 'tail': '客体原文',
        'head_type_candidate': None, 'tail_type_candidate': None, 'relation_id_candidate': None,
        'schema_hint': 'needs_full_schema_lookup', 'tail_kind': 'entity',
        'qualifiers': {},
        'semantic_context': {'entity_mentions': {side: {'entity_surface': None,
            'canonical_entity': None, 'referent_scope': None} for side in ('head', 'tail')},
            'relation_meaning': {'semantic_equivalence': 'unresolved', 'note': '核心语义差异'},
            'qualifier_attachments': [], 'knowledge_scope': 'unresolved'},
        'evidence_quotes': ['逐字原文引文']}
    return '\n输出结构示例（填入实际事实，不要照抄占位值；tail 始终是字符串）：\n' + json.dumps(
        {'triplets': [item], 'coverage_status': 'complete_for_supplied_scope'}, ensure_ascii=False,
        separators=(',', ':')) + (
        '\n只输出原文明确出现的限定词；无额外限定的正向陈述可省略 qualifiers。'
        '原文明示否定时填写 polarity="negative"，极性无法确认时填写 polarity="unknown"；通常省略 qualifier_status。'
        '\nqualifier_attachments 每项字段为 qualifier_kind、attachment、value、scope_id。'
        'qualifier_kind 只能取 polarity、condition、time、applicability、modality、quantity、'
        'approximation、degree、discourse、unresolved。时间用time，数量/量词用quantity；'
        '不得使用time_scope或quantifier作为qualifier_kind。'
        '\n紧凑输出：relation_meaning.note不超过20字；无指代歧义时referent_scope填null，'
        '必要的局部指代说明不超过15字；qualifier_attachments通常为[]，仅归属歧义或并列分支需要时填写。'
        '\n存在有证据的事实时应提取；类或关系ID不确定时填null，不能仅因缺映射返回空数组。')


def completion_response(client, *, stream_responses=True, **request):
    """Hold the request slot until an SSE response and its usage have finished."""
    factory = vars(client).get('_extraction_client_factory')
    if factory is not None:
        fresh = factory()
        try:
            return completion_response(fresh, stream_responses=stream_responses, **request)
        finally:
            fresh.close()
    from openai import OpenAI
    stream = stream_responses and (isinstance(client, OpenAI)
        or getattr(client, 'supports_streaming', False) is True)
    if not stream:
        return client.chat.completions.create(**request)
    response = client.chat.completions.create(**request, stream=True, stream_options={'include_usage': True})
    parts, finish, usage, model, identity, reasoning_chars = [], None, None, None, None, 0
    try:
        for piece in response:
            usage = getattr(piece, 'usage', None) or usage
            model = getattr(piece, 'model', None) or model
            identity = getattr(piece, 'id', None) or identity
            for choice in getattr(piece, 'choices', []) or []:
                delta = getattr(choice, 'delta', None)
                content = getattr(delta, 'content', None)
                if content:
                    parts.append(content)
                for rfield in ('reasoning_content', 'reasoning', 'analysis'):
                    rc = getattr(delta, rfield, None)
                    if isinstance(rc, str):
                        reasoning_chars += len(rc)
                finish = getattr(choice, 'finish_reason', None) or finish
        if finish is None:
            raise ConnectionError('extraction stream ended without a terminal completion')
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
            message=SimpleNamespace(content=''.join(parts)))], usage=usage, model=model, id=identity,
            reasoning_chars=reasoning_chars)
    finally:
        response.close()


def audit_record(event, record, *, full_payload=False):
    if full_payload:
        return {'event': event, **record}
    fields = {'scope', 'attempt', 'model_requested', 'model_returned', 'prompt_hash', 'request_hash',
        'status', 'coverage_status', 'finish_reason', 'usage', 'latency_ms', 'error_type', 'error',
        'response_id', 'reused_from_checkpoint', 'not_sent', 'generation_settings', 'thinking_mode', 'failure_phase',
        'http_status', 'reason_code'}
    fields.update({'triplet_count', 'reasoning_chars'})
    result = {'event': event, **{k: v for k, v in record.items() if k in fields}}
    if record.get('raw_response') is not None:
        result['raw_response_hash'] = json_hash(record['raw_response'])
        result['raw_response_chars'] = len(record['raw_response'])
    return result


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


def connection_failure(error):
    """Smaller text cannot repair a TCP/TLS/pool/protocol connection failure."""
    return any(type(cause).__name__ in {'APIConnectionError', 'ConnectTimeout', 'ConnectError',
        'PoolTimeout', 'RemoteProtocolError', 'ReadError', 'WriteError'} for cause in error_chain(error))


def compact_subontology_for_prompt(sub_schema):
    """Strip full-ontology bloat (application_profile, unfiltered synonyms, evidence) before sending to LLM."""
    if not isinstance(sub_schema, dict):
        return sub_schema
    class_ids = set()
    classes = []
    for item in sub_schema.get("class_list") or []:
        if not isinstance(item, dict):
            classes.append(item)
            continue
        cid = item.get("id")
        if cid:
            class_ids.add(cid)
        entry = {"id": cid, "label": item.get("label") or cid}
        desc = str(item.get("description") or item.get("definition") or "").strip()
        if desc:
            entry["description"] = desc[:120]
        if item.get("parent"):
            entry["parent"] = item["parent"]
        classes.append(entry)

    relations = []
    rel_ids = set()
    for item in sub_schema.get("object_property_list") or []:
        if not isinstance(item, dict):
            relations.append(item)
            continue
        rid = item.get("id")
        if rid:
            rel_ids.add(rid)
        entry = {"id": rid, "label": item.get("label") or rid}
        desc = str(item.get("description") or item.get("definition") or "").strip()
        if desc:
            entry["description"] = desc[:120]
        if item.get("domain"):
            entry["domain"] = item["domain"]
        if item.get("range"):
            entry["range"] = item["range"]
        relations.append(entry)

    datatypes = []
    for item in (sub_schema.get("datatype_property_list") or [])[:12]:
        if not isinstance(item, dict):
            datatypes.append(item)
            continue
        entry = {
            "id": item.get("id") or item.get("name") or item.get("label"),
            "label": item.get("label") or item.get("name") or item.get("id"),
        }
        if item.get("domain"):
            entry["domain"] = item["domain"]
        if item.get("datatype"):
            entry["datatype"] = item["datatype"]
        desc = str(item.get("description") or item.get("definition") or "").strip()
        if desc:
            entry["description"] = desc[:100]
        datatypes.append(entry)

    allowed = class_ids | rel_ids
    raw_synonyms = sub_schema.get("synonym_mapping") or {}
    synonyms = {}
    if isinstance(raw_synonyms, dict) and allowed:
        for k, v in raw_synonyms.items():
            if len(synonyms) >= 40:
                break
            if k in allowed or (isinstance(v, str) and v in allowed) or (isinstance(v, list) and any(x in allowed for x in v)):
                synonyms[k] = v

    compact = {
        "class_list": classes,
        "object_property_list": relations,
    }
    if datatypes:
        compact["datatype_property_list"] = datatypes
    if sub_schema.get("class_hierarchy"):
        compact["class_hierarchy"] = sub_schema["class_hierarchy"][:32]
    if synonyms:
        compact["synonym_mapping"] = synonyms
    return compact


def extract_source_scope(scope, *, index, ontology, llm_client, model, settings=None):
    settings = settings or {}
    template, prompt_hash = settings.get("_prompt") or prompt_template()
    full_schema = boolean(settings.get('include_output_schema_in_prompt', False))
    if not full_schema:
        template += compact_contract()
        prompt_hash = hashlib.sha256(template.encode('utf-8')).hexdigest()
    text = index["source_snapshot"]["canonical_text"]
    chunk = index["by_chunk_id"][scope["source_chunk_id"]]
    sub_schema = settings.get("sub_schema")
    if sub_schema is None:
        retriever = settings.get("_retriever") or SubOntologyRetriever(ontology)
        sub_schema = retriever.retrieve(chunk["breadcrumb_path"], text[scope["context_start"]:scope["context_end"]])
    core_text = text[scope["core_start"]:scope["core_end"]]
    pad = int(settings.get("max_context_pad_chars", 300))
    ctx_start = max(scope["context_start"], scope["core_start"] - pad)
    ctx_end = min(scope["context_end"], scope["core_end"] + pad)
    context_text = text[ctx_start:ctx_end]
    prompt_subontology = compact_subontology_for_prompt(sub_schema)
    source = {"document_id": index["document_id"], "document_version": index["document_version"],
              "section": chunk["breadcrumb_path"], "scope": scope,
              "core_text": core_text,
              **({"context_text": context_text} if context_text != core_text else {}),
              "domain": settings.get("domain") or ontology.get("domain") or "default",
              "ontology_release": {key: (settings.get("release_binding") or {}).get(key)
                                   for key in ("ontology_release_id", "ontology_version", "profile_hash")},
              "subontology": prompt_subontology,
              "filter_policy": settings.get("filter_policy") or {}}
    if full_schema:
        source['output_schema'] = RESPONSE_SCHEMA
    user_prompt = json.dumps(source, ensure_ascii=False, separators=(",", ":"))
    checkpoint = settings.get("_checkpoint")
    generation = {"temperature": 0.0, "max_tokens": int(settings.get("max_tokens", DEFAULT_MAX_TOKENS))}
    extra_body = settings.get('request_extra_body') or {}
    if extra_body:
        generation['extra_body'] = extra_body
    cache_key = fingerprint(["source_scope_v2", template, source, generation, model,
                             str(getattr(llm_client, "base_url", "")), index["index_content_hash"],
                             settings.get("checkpoint_namespace", "")])
    cached = checkpoint.get(cache_key) if checkpoint else None
    if cached is None and checkpoint and boolean(settings.get('reuse_legacy_successes', False)):
        # Explicit continuation consent: keep prior complete responses under their original hashes.
        old_template, _ = settings.get('_prompt') or prompt_template()
        for schema in (RESPONSE_SCHEMA, LEGACY_RESPONSE_SCHEMA):
            legacy_key = fingerprint(['source_scope_v2', old_template, {**source, 'output_schema': schema},
                {k: generation[k] for k in ('temperature', 'max_tokens')}, model,
                str(getattr(llm_client, 'base_url', '')), index['index_content_hash'],
                settings.get('legacy_checkpoint_namespace', settings.get('checkpoint_namespace', ''))])
            cached = checkpoint.get(legacy_key)
            if cached is not None:
                cached = {**cached, 'checkpoint_reuse_source': legacy_key, 'legacy_generation_reused': True}
                break
    if cached is not None:
        if cached.get('coverage_status') != 'complete_for_supplied_scope':
            cached = None
        elif cached.get('triplets'):
            # A prior complete envelope with entirely malformed items is not a success to replay.
            usable = False
            for raw in cached['triplets']:
                try:
                    from review_agent.schema_validation import schema_errors
                    if schema_errors(raw, RESPONSE_SCHEMA['properties']['triplets']['items']):
                        continue
                    normalize_candidate(raw, index=index, scope=scope, ontology=ontology,
                        release_binding=settings.get('release_binding') or {}, run_id='checkpoint_validation',
                        ordinal=0, prompt_hash=cached['prompt_hash'], require_semantic_context=True,
                        normalization_context=settings.get('_normalization_context'),
                        sparse_qualifiers=cached.get('qualifier_wire_version') == SPARSE_QUALIFIER_WIRE)
                    usable = True
                    break
                except (ValueError, TypeError, KeyError):
                    continue
            if not usable:
                cached = None
    if cached is not None:
        return {**cached, "cached": True, "attempts": [
            {**record, "reused_from_checkpoint": True} for record in cached["attempts"]]}
    attempts = []
    outcome = None
    can_split = True
    max_attempts = max(1, int(settings.get("request_attempts", 2)))
    for attempt in range(max_attempts):
        budget = settings.get("_call_budget")
        if budget is not None and not budget.reserve():
            break
        started = time.monotonic()
        record = {"scope": scope, "attempt": attempt+1, "model_requested": model,
                  "prompt_hash": prompt_hash, "request_hash": json_hash([template, source]),
                  "request_payload": source, "generation_settings": generation,
                  'thinking_mode': settings.get('thinking_mode', 'provider_default')}
        record["status"] = "started"
        observer = settings.get("on_attempt")
        sent = False
        def dispatch(**kwargs):
            nonlocal sent
            sent = True
            return completion_response(llm_client, stream_responses=boolean(settings.get('stream_responses',
                os.environ.get('EXTRACTION_STREAM_RESPONSES', 'true'))), **kwargs)
        try:
            if observer: observer("started", record)
            gate = settings.get("_request_gate")
            response = (gate.call if gate else lambda function, **kwargs: function(**kwargs))(dispatch,
                model=model, messages=[{"role": "system", "content": template}, {"role": "user", "content": user_prompt}],
                response_format={"type": "json_object"}, **generation)
            choice = response.choices[0]
            content = choice.message.content
            record.update(raw_response=content, model_returned=getattr(response, "model", None),
                          response_id=getattr(response, "id", None), finish_reason=getattr(choice, "finish_reason", None))
            # Some compatible Qwen servers put a closed reasoning prefix in content.
            if isinstance(content, str) and '</think>' in content and not content.lstrip().startswith(('{', '[')):
                content = content.split('</think>', 1)[1].strip()
                record['reasoning_prefix_removed'] = True
            usage = getattr(response, "usage", None)
            reasoning_tokens = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
            record["usage"] = {
                **{name: getattr(usage, name, None) for name in ("prompt_tokens", "completion_tokens", "total_tokens")},
                **({"reasoning_tokens": reasoning_tokens} if reasoning_tokens is not None else {}),
            }
            if getattr(response, "reasoning_chars", 0):
                record["reasoning_chars"] = response.reasoning_chars
            try:
                payload = json.loads(content)
            except (ValueError, TypeError):
                if record["finish_reason"] == "length":
                    record["status"] = "truncated"
                    empty_visible = not (isinstance(content, str) and content.strip())
                    outcome = {
                        "triplets": [],
                        "coverage_status": "truncated",
                        "attempts": [*attempts, record],
                        "prompt_hash": prompt_hash,
                        "can_split": not empty_visible,
                    }
                    break
                raise
            if not isinstance(payload, dict) or not isinstance(payload.get("triplets"), list):
                raise ValueError("invalid extraction response contract")
            record['triplet_count'] = len(payload['triplets'])
            if record['finish_reason'] != 'length':
                from review_agent.schema_validation import schema_errors
                envelope = deepcopy(RESPONSE_SCHEMA)
                envelope['properties']['triplets'].pop('items', None)
                errors = schema_errors(payload, envelope)
                if errors:
                    raise ValueError('invalid extraction response contract: ' + '; '.join(map(str, errors[:6])))
            coverage = payload.get("coverage_status", "unknown")
            if coverage not in {"complete_for_supplied_scope", "partial", "truncated", "unknown"}:
                coverage = "unknown"
            if record["finish_reason"] == "length": coverage = "truncated"
            record.update(status="completed" if coverage == "complete_for_supplied_scope" else "partial", coverage_status=coverage)
            outcome = {"triplets": payload["triplets"] if coverage != 'truncated' or boolean(settings.get('partial_keep', True)) else [], "coverage_status": coverage,
                       "attempts": [*attempts, record], "prompt_hash": prompt_hash}
        except Exception as exc:
            if getattr(exc, 'abort_source_dispatch', False):
                raise
            record.update(status="failed", error_type=type(exc).__name__, error=str(exc))
            if connection_failure(exc):
                can_split = False
                record['failure_phase'] = 'transport_connection'
            failure = model_service_error(exc)
            if failure:
                record.update(reason_code=failure.failure['reason_code'], http_status=failure.failure['http_status'])
                if settings.get('fail_fast_model_errors'):
                    raise failure from None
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
        outcome['qualifier_wire_version'] = SPARSE_QUALIFIER_WIRE
        from review_agent.schema_validation import schema_errors
        cacheable_items = (not outcome['triplets'] or any(not schema_errors(raw,
            RESPONSE_SCHEMA['properties']['triplets']['items']) for raw in outcome['triplets']))
        if checkpoint and outcome["coverage_status"] == "complete_for_supplied_scope" and cacheable_items:
            checkpoint.put(cache_key, outcome)
        return outcome
    return {"triplets": [], "coverage_status": "failed" if attempts else "not_requested_budget",
            "attempts": attempts, "prompt_hash": prompt_hash, "can_split": can_split}


def bisect_source_scope(index, scope):
    midpoint = (scope['core_start'] + scope['core_end']) // 2
    boundaries = [s['document_end'] for s in index['sentences']
                  if scope['core_start'] < s['document_end'] < scope['core_end']]
    if boundaries:
        midpoint = min(boundaries, key=lambda value: abs(value-midpoint))
    chunk = index['by_chunk_id'][scope['source_chunk_id']]
    return (source_scope(index, chunk, scope['core_start'], midpoint),
            source_scope(index, chunk, midpoint, scope['core_end']))


def extract_candidates(index, ontology, release_binding, *, llm_client, model, run_id, settings=None):
    validate_document_index(index)
    settings = {**(settings or {}), "release_binding": release_binding}
    normalization_context = CandidateNormalizationContext(ontology)
    split_depth = int(settings.get('max_split_depth', DEFAULT_SPLIT_DEPTH))
    settings['_normalization_context'] = normalization_context
    options = performance_options(settings)
    budget = CallBudget(settings.get("max_model_calls", 64))
    settings.update(_call_budget=budget, _prompt=settings.get('_prompt') or prompt_template(), _retriever=SubOntologyRetriever(ontology))
    settings.setdefault("_request_gate", RequestGate(options["max_workers"], options["rpm_limit"], options["tpm_limit"]))
    if settings.get("checkpoint_dir"):
        settings["_checkpoint"] = JsonCheckpoint(settings["checkpoint_dir"], options["resume_from_checkpoint"])
    candidates, ledger, rejected_outputs, seen = [], [], [], set()
    text = index["source_snapshot"]["canonical_text"]
    ready, nodes = deque(), {}
    started = time.monotonic()
    retry_scopes = settings.get('retry_scopes')
    if retry_scopes is None:
        work = [(chunk, source_scope(index, chunk)) for chunk in index['chunks']]
    else:
        work, intervals = [], {}
        for supplied in retry_scopes:
            chunk = index['by_chunk_id'].get(supplied.get('source_chunk_id'))
            if chunk is None:
                raise ValueError('retry scope references an unknown source chunk')
            start, end = supplied.get('core_start'), supplied.get('core_end')
            if (type(start) is not int or type(end) is not int
                    or not chunk['core_start'] <= start < end <= chunk['core_end']):
                raise ValueError('retry scope exceeds its original source ownership')
            expected = source_scope(index, chunk, start, end)
            if supplied != expected:
                raise ValueError('retry scope context differs from the frozen source index')
            prior = intervals.setdefault(chunk['chunk_id'], [])
            if any(start < b and a < end for a, b in prior):
                raise ValueError('retry scopes overlap')
            prior.append((start, end))
            work.append((chunk, expected))
    total_work = len(work)
    retained = {}
    retained_overlap_nodes = []
    if settings.get('retained_successes_path'):
        receipt = json.loads(Path(settings['retained_successes_path']).read_text(encoding='utf-8'))
        if (receipt['source_index_hash'] != index['index_content_hash'] or
                any(receipt[key] != release_binding[key] for key in ('ontology_release_id', 'ontology_version', 'profile_hash'))):
            raise ValueError('retained extraction results have a different source or ontology binding')
        work_keys = {json_hash(scope) for _, scope in work}
        extra_entries = receipt.get('overlapping_entries') or []
        covering_scopes = [item['scope'] for item in receipt['entries']]
        for position, item in enumerate([*receipt['entries'], *extra_entries]):
            scope = item['scope']
            overlap_only = position >= len(covering_scopes)
            key = json_hash(scope)
            allowed = key in work_keys and key not in retained
            if overlap_only:
                chunk = index['by_chunk_id'].get(scope['source_chunk_id'])
                start, end = scope['core_start'], scope['core_end']
                allowed = chunk is not None and start < end and any(
                    parent['source_chunk_id'] == scope['source_chunk_id']
                    and parent['core_start'] <= start < end <= parent['core_end']
                    for parent in covering_scopes) and source_scope(index, chunk, start, end) == scope
            path = Path(item['checkpoint_file'])
            stored = json.loads(path.read_text(encoding='utf-8'))
            payload = stored['payload']
            if (not allowed or stored['key'] != path.stem
                    or stored['payload_hash'] != fingerprint(payload)
                    or stored['payload_hash'] != item['payload_hash']
                    or payload.get('coverage_status') != 'complete_for_supplied_scope'
                    or not payload.get('attempts')
                    or payload['attempts'][-1].get('scope') != item['scope']
                    or payload['attempts'][-1].get('finish_reason') != 'stop'):
                raise ValueError('retained extraction checkpoint failed integrity checks')
            response = {**payload, 'cached': True, 'retained_from_run_id': item.get('source_run_id') or receipt['source_run_id'],
                'attempts': [{**a, 'reused_from_checkpoint': True} for a in payload['attempts']]}
            if overlap_only:
                # Preserve its candidates without counting the same source text twice.
                retained_overlap_nodes.append({'scope': scope, 'response': response, 'entry': {
                    'scope': scope, 'status': 'retained_overlap', 'cached': True,
                    'attempts': response['attempts'], 'retained_from_run_id': response['retained_from_run_id'],
                }})
            else:
                retained[key] = response
    pre_split = {json_hash(scope) for scope in settings.get('pre_split_scopes', [])}
    if pre_split and (retry_scopes is None or not pre_split <= {json_hash(s) for _, s in work}):
        raise ValueError('pre-split scopes must be explicitly requested recovery scopes')
    raw_chunk_count = len(index['chunks'])
    effective_roots = {}
    effective_chars = 0
    filtered_chunks = {}
    policy = settings.get("filter_policy") or {}
    for ordinal, (chunk, scope) in enumerate(work):
        headings = [normalize_heading_number(part) for part in chunk["breadcrumb_path"].split(" > ")]
        chunk_id = chunk['chunk_id']
        reason = None
        if settings.get("max_chunks") is not None and ordinal >= int(settings["max_chunks"]):
            reason = "not_requested_chunk_limit"
        elif any(re.fullmatch(r"目\s*录", title) for title in headings):
            reason = "table_of_contents"
        elif policy.get("exercise_sections", "defer") != "include" and any(EXERCISE_TITLE.fullmatch(title) for title in headings):
            reason = "exercise_policy_deferred"
        elif not text[scope["core_start"]:scope["core_end"]].strip():
            reason = "empty_scope"
        if reason:
            if reason != 'not_requested_chunk_limit':
                filtered_chunks.setdefault(chunk_id, reason)
            nodes[(ordinal,)] = {"scope": scope, "entry": {"scope": scope, "status": reason},
                                 "complete": reason in {"empty_scope", "table_of_contents", "exercise_policy_deferred"}}
            continue
        effective_roots[ordinal] = chunk_id
        effective_chars += scope['core_end'] - scope['core_start']
        if json_hash(scope) in retained:
            response = retained[json_hash(scope)]
            nodes[(ordinal,)] = {'scope': scope, 'response': response, 'complete': True,
                'entry': {'scope': scope, 'depth': 0, 'status': 'complete_for_supplied_scope',
                    'attempts': response['attempts'], 'cached': True,
                    'retained_from_run_id': response['retained_from_run_id']}}
            continue
        if json_hash(scope) in pre_split and split_depth > 0:
            children = ((ordinal, 0), (ordinal, 1))
            nodes[(ordinal,)] = {'scope': scope, 'complete': False, 'children': children,
                'entry': {'scope': scope, 'depth': 0, 'status': 'truncated', 'attempts': [],
                          'reused_prior_truncation': True, 'source_run_id': settings.get('recovery_of_run_id')}}
            ready.extend(zip(children, bisect_source_scope(index, scope)))
        else:
            ready.append(((ordinal,), scope))

    effective_ids = set(effective_roots.values())
    filtered_by_reason = Counter(reason for key, reason in filtered_chunks.items() if key not in effective_ids)
    filtered_chunk_count = sum(filtered_by_reason.values())
    effective_chunk_count = len(effective_ids)
    # A resume or recovery run may use a previously frozen splitter configuration.
    splitter = re.search(r'_chunk(\d+)_overlap(\d+)$', index['splitter_version'])
    accounting = {
        'chunk_size': int(splitter[1]) if splitter else settings.get('chunk_size'),
        'chunk_overlap': int(splitter[2]) if splitter else settings.get('chunk_overlap'),
        'max_split_depth': split_depth,
        'max_output_tokens': int(settings.get('max_tokens', DEFAULT_MAX_TOKENS)),
        'raw_chunk_count': raw_chunk_count,
        'filtered_chunk_count': filtered_chunk_count,
        'filtered_by_reason': dict(filtered_by_reason),
        'effective_chunk_count': effective_chunk_count,
        'unselected_chunk_count': raw_chunk_count - filtered_chunk_count - effective_chunk_count,
        'accounting_scope': ('retry_scopes' if retry_scopes is not None else
                             'chunk_limit' if settings.get('max_chunks') is not None else 'full_document'),
    }
    pending = {}
    callback = settings.get('on_progress')

    def update_accounting():
        active_roots = {p[0] for p, _ in ready} | {p[0] for p, _ in pending.values()}
        active_effective = {effective_roots[root] for root in active_roots if root in effective_roots}
        entries = [node['entry'] for node in nodes.values()]
        executed = [entry for entry in entries if entry.get('attempts') or entry.get('cached')]
        accounting.update(
            completed_effective_chunks=effective_chunk_count - len(active_effective),
            split_subscope_count=sum(len(path) > 1 for path in nodes),
            executed_scope_count=len(executed) + len(retained_overlap_nodes),
            model_calls=budget.used,
        )
        return active_roots, entries

    def report_progress():
        active_roots, entries = update_accounting()
        failures = sum(entry['status'] in {'failed', 'malformed_candidates', 'not_requested_budget'} for entry in entries)
        callback({
            **accounting,
            'processed_scopes': len(nodes), 'queued_scopes': len(ready) + len(pending),
            'completed_chunks': total_work - len(active_roots), 'total_chunks': total_work,
            'truncated_count': sum(entry['status'] == 'truncated' or any(
                attempt.get('finish_reason') == 'length' for attempt in entry.get('attempts', [])) for entry in entries),
            'failed_count': failures, 'failed_scopes': failures,
            'retried_count': sum(max(0, len(entry.get('attempts', [])) - 1)
                                 for entry in entries if not entry.get('cached')),
            'candidate_count': sum(entry.get('valid_candidate_count', 0) for entry in entries),
            'malformed_count': sum(entry.get('malformed_candidate_count', 0) for entry in entries),
            'resumed_scopes': sum(entry.get('cached', False) for entry in entries),
            'elapsed_seconds': time.monotonic() - started,
        })

    def request(scope):
        return extract_source_scope(scope, index=index, ontology=ontology, llm_client=llm_client, model=model, settings=settings)

    if callback:
        report_progress()

    # Only the coordinator schedules children or mutates aggregate results.
    with ThreadPoolExecutor(max_workers=options["max_workers"], thread_name_prefix="kg-source") as pool:
        while ready or pending:
            while ready and len(pending) < options["max_workers"]:
                path, scope = ready.popleft()
                pending[pool.submit(request, scope)] = (path, scope)
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                path, scope = pending.pop(future)
                response = future.result()
                valid_count, malformed_count = 0, 0
                for raw in response["triplets"]:
                    try:
                        from review_agent.schema_validation import schema_errors
                        errors = schema_errors(raw, RESPONSE_SCHEMA['properties']['triplets']['items'])
                        if errors:
                            raise ValueError('; '.join(map(str, errors[:6])))
                        normalize_candidate(raw, index=index, scope=scope, ontology=ontology, release_binding=release_binding,
                                            run_id=run_id, ordinal=0, prompt_hash=response["prompt_hash"], require_semantic_context=True,
                                            normalization_context=normalization_context,
                                            sparse_qualifiers=response.get('qualifier_wire_version') == SPARSE_QUALIFIER_WIRE)
                        valid_count += 1
                    except (ValueError, TypeError, KeyError):
                        malformed_count += 1
                malformed = valid_count == 0 and malformed_count > 0
                entry = {"scope": scope, "depth": len(path)-1, "status": "malformed_candidates" if malformed else response["coverage_status"],
                         "attempts": response["attempts"], "cached": response.get("cached", False),
                         'valid_candidate_count': valid_count, 'malformed_candidate_count': malformed_count}
                if response.get('legacy_generation_reused'):
                    entry.update(legacy_generation_reused=True, checkpoint_reuse_source=response['checkpoint_reuse_source'])
                node = nodes[path] = {"scope": scope, "response": response, "entry": entry,
                                     "complete": response["coverage_status"] == "complete_for_supplied_scope" and not malformed}
                if ((response['coverage_status'] in {'truncated', 'failed'} or malformed)
                        and response.get("can_split", True)
                        and len(path)-1 < split_depth
                        and scope["core_end"]-scope["core_start"] > int(settings.get("min_scope_chars", 80))):
                    node["children"] = (path+(0,), path+(1,))
                    left, right = bisect_source_scope(index, scope)
                    ready.appendleft((path+(1,), right))
                    ready.appendleft((path+(0,), left))
                if callback:
                    report_progress()

    # Deterministic depth-first merge keeps candidate identities independent of completion order.
    for path in sorted(nodes, reverse=True):
        node = nodes[path]
        if "children" in node:
            node["complete"] = all(nodes[child]["complete"] for child in node["children"])
            node["entry"]["recovered_by_subscopes"] = node["complete"]
    for node in [*(nodes[path] for path in sorted(nodes)), *retained_overlap_nodes]:
        scope, entry = node["scope"], node["entry"]
        if entry['status'] != 'retained_overlap':
            ledger.append(entry)
        response = node.get("response")
        for raw in response["triplets"] if response else []:
            try:
                from review_agent.schema_validation import schema_errors
                errors = schema_errors(raw, RESPONSE_SCHEMA['properties']['triplets']['items'])
                if errors:
                    raise ValueError('; '.join(map(str, errors[:6])))
                candidate = normalize_candidate(raw, index=index, scope=scope, ontology=ontology, release_binding=release_binding,
                    run_id=run_id, ordinal=len(candidates), prompt_hash=response["prompt_hash"], require_semantic_context=True,
                    normalization_context=normalization_context,
                    sparse_qualifiers=response.get('qualifier_wire_version') == SPARSE_QUALIFIER_WIRE)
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
    update_accounting()
    density_audit = {
        'document_char_count': len(text), 'effective_char_count': effective_chars,
        'filtered_ratio': round(filtered_chunk_count / raw_chunk_count, 4) if raw_chunk_count else 0.0,
        'candidate_count': len(candidates),
        'triplets_per_effective_chunk': round(len(candidates) / effective_chunk_count, 2) if effective_chunk_count else 0.0,
        'triplets_per_10k_effective_chars': round(len(candidates) * 10000 / effective_chars, 2) if effective_chars else 0.0,
    }
    result = {"candidates": candidates, "requests": ledger, "malformed_or_context_outputs": rejected_outputs,
            "status": "completed_for_selected_policy" if all(outcomes) else "incomplete",
            "source_scope_count": total_work, "model_calls": budget.used,
            "chunk_accounting": accounting, "density_audit": density_audit,
            "resumed_scopes": sum(entry.get("cached", False) for entry in ledger),
            "elapsed_seconds": time.monotonic()-started, "performance": options,
            "usage_tokens": settings["_request_gate"].usage_tokens,
            "checkpoint_dir": str(settings["_checkpoint"].directory) if settings.get("_checkpoint") else None,
            "model_coverage_is_not_proof": True}
    if retry_scopes is not None:
        result.update(recovery_of_run_id=settings.get('recovery_of_run_id'),
                      requested_retry_scope_count=total_work,
                      original_document_chunk_count=len(index['chunks']))
    if retained_overlap_nodes:
        result['retained_overlaps'] = [node['entry'] for node in retained_overlap_nodes]
    from evaluation.candidate_intake import intake_summary
    result["intake_metrics"] = intake_summary(candidates, result)
    return result


def run_v4_extraction(args, bridge):
    if bridge.ONTOLOGY_RELEASE is None:
        raise ValueError("candidate v4 requires a published ontology release")
    snapshot = read_snapshot(bridge.MARKDOWN_FILE_PATH)
    extraction_config = dict(bridge.REVIEW_CONFIG.get("extraction") or {})
    for variable, key in (('TRIPLET_CHUNK_SIZE', 'chunk_size'), ('EXTRACTION_MAX_OUTPUT_TOKENS', 'max_tokens'), ('EXTRACTION_SPLIT_DEPTH', 'max_split_depth')):
        if variable in os.environ:
            extraction_config[key] = int(os.environ[variable])
    for variable, key in (('EXTRACTION_STREAM', 'stream_responses'), ('EXTRACTION_PARTIAL_KEEP', 'partial_keep')):
        if variable in os.environ:
            extraction_config[key] = boolean(os.environ[variable])
    enable_thinking = boolean(os.environ['KG_ENABLE_THINKING']) if 'KG_ENABLE_THINKING' in os.environ else False
    extra_body = dict(extraction_config.get('request_extra_body') or {})
    if 'KG_ENABLE_THINKING' in os.environ or 'chat_template_kwargs' not in extra_body:
        ctk = dict(extra_body.get('chat_template_kwargs') or {})
        ctk['enable_thinking'] = enable_thinking
        extra_body['chat_template_kwargs'] = ctk
    if 'KG_ENABLE_THINKING' in os.environ or 'enable_thinking' not in extra_body:
        extra_body['enable_thinking'] = enable_thinking
    extraction_config['request_extra_body'] = extra_body
    extraction_config.setdefault('thinking_mode', 'enabled' if enable_thinking else 'disabled')
    if 'KG_EXTRACTION_FAIL_FAST_MODEL_ERRORS' in os.environ:
        extraction_config['fail_fast_model_errors'] = boolean(os.environ['KG_EXTRACTION_FAIL_FAST_MODEL_ERRORS'])
    resume_id = os.environ.get('KG_EXTRACTION_RESUME_RUN_ID')
    if resume_id:
        if not resume_id.startswith('run_') or not resume_id.replace('_', '').isalnum() or args.max_chunks is not None:
            raise ValueError('invalid workbench extraction continuation')
        prior = Path(bridge.project_root) / 'runs' / 'v3' / f'{resume_id}.pending'
        receipt_path = prior / 'resume_plan.json'
        receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
        previous = json.loads((prior / 'status.json').read_text(encoding='utf-8-sig'))
        keys = ('source_index_hash', 'ontology_release_id', 'ontology_version', 'profile_hash', 'book_id')
        if (previous.get('status') not in {'stopped', 'incomplete'} or receipt['source_run_id'] != resume_id
                or receipt['book_id'] != os.environ.get('KG_BOOK_ID') or receipt['model'] != bridge.MODEL
                or any(receipt[key] != previous.get(key) for key in keys)):
            raise ValueError('workbench continuation does not match the stopped or incomplete run')
        extraction_config.update(source_index_path=str(prior / 'source_index.json'),
            source_index_hash=receipt['source_index_hash'], retry_scopes=receipt['retry_scopes'],
            retained_successes_path=str(receipt_path), recovery_of_run_id=resume_id)
    if extraction_config.get('source_index_path'):
        from document.hierarchy_index import load_document_index
        index = load_document_index(extraction_config['source_index_path'],
            extraction_config.get('source_index_hash'), require_verified=True)
        if (index['document_version'] != snapshot['document_version'] or
                index['source_snapshot']['canonical_text'] != snapshot['canonical_text']):
            raise ValueError('frozen extraction index does not match the current input document')
        chunks = index['chunks']
    else:
        chunks = split_markdown_text(snapshot["canonical_text"], document_id=snapshot["document_id"],
                                    chunk_size=int(extraction_config.get("chunk_size", DEFAULT_CHUNK_SIZE)),
                                    chunk_overlap=int(extraction_config.get("chunk_overlap", DEFAULT_CHUNK_OVERLAP)), snapshot=snapshot)
        index = build_document_index(chunks)
    release = bridge.ONTOLOGY_RELEASE
    run_id = "run_" + uuid4().hex
    run_id = os.environ.get("KG_RUN_ID") or run_id
    settings = {**extraction_config, "max_chunks": args.max_chunks}
    if boolean(os.environ.get('KG_WORKBENCH_FULL_BOOK_EXTRACTION', 'false')):
        attempts = max(1, int(settings.get('request_attempts', 2)))
        split_depth = int(settings.get('max_split_depth', DEFAULT_SPLIT_DEPTH))
        # Allow each root and its possible retry subscopes to run. Explicit
        # budgets used by other extraction modes still take precedence.
        settings.setdefault('max_model_calls', len(settings.get('retry_scopes') or chunks)
                            * attempts * (2 ** (split_depth + 1) - 1))
    options = performance_options(settings)
    settings.update(options)
    if settings.get('prompt_path'):
        prompt_text = Path(settings['prompt_path']).read_text(encoding='utf-8')
        settings['_prompt'] = (prompt_text, hashlib.sha256(prompt_text.encode('utf-8')).hexdigest())
    else:
        settings['_prompt'] = prompt_template()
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
             'book_id': os.environ.get('KG_BOOK_ID') or None, 'markdown_path': str(bridge.MARKDOWN_FILE_PATH),
             "performance": options, **release.binding()}
    if resume_id:
        state['recovery_of_run_id'] = resume_id
        state['retained_checkpoint_count'] = len(receipt['entries']) + len(receipt.get('overlapping_entries') or [])
    def save_state():
        atomic_write_json(pending / "status.json", state)
    save_state()
    (pending / 'frozen_extraction_prompt.txt').write_text(settings['_prompt'][0], encoding='utf-8')
    audit_lock = threading.Lock()
    full_audit = boolean(settings.get('log_full_payload', os.environ.get('EXTRACTION_LOG_FULL_PAYLOAD', 'false')))
    def observe(event, record):
        item = audit_record(event, record, full_payload=full_audit)
        if boolean(settings.get('log_raw_responses', False)) and record.get('raw_response') is not None:
            item['raw_response'] = record['raw_response']
        line = json.dumps(item, ensure_ascii=False) + '\n'
        with audit_lock:
            with (pending / "requests.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(line)
                stream.flush()
        if (boolean(settings.get('stop_on_access_error', False)) and event == 'finished'
                and record.get('error_type') in {'AuthenticationError', 'PermissionDeniedError'}):
            error = RuntimeError('model service rejected authentication or access; stopped further source dispatch')
            error.abort_source_dispatch = True
            raise error
    settings["on_attempt"] = observe
    last_status_save = [0.0]
    def progress(detail):
        state["progress"] = detail
        now = time.monotonic()
        done = detail.get("completed_chunks", 0)
        total = detail.get("total_chunks", 0)
        if done == 0 or (total and done >= total) or now - last_status_save[0] >= 2.0:
            save_state()
            last_status_save[0] = now
    settings["on_progress"] = progress
    try:
        result = extract_candidates(index, release.ontology, release.binding(), llm_client=bridge.client,
                                    model=bridge.MODEL, run_id=run_id, settings=settings)
    except BaseException as exc:
        state.update(status="interrupted_or_failed", error_type=type(exc).__name__, error=str(exc))
        if isinstance(exc, ExtractionModelError):
            state['failure'] = exc.failure
        save_state()
        raise
    result["checkpoint_path"] = str(pending)
    result['frozen_prompt_text'], result['frozen_prompt_hash'] = settings['_prompt']
    try:
        manifest = bridge.write_v3_run(result["candidates"], index, release.ontology, run_id=run_id, extraction_report=result)
    except BaseException as exc:
        state.update(status="persistence_failed", error_type=type(exc).__name__, error=str(exc))
        save_state()
        raise
    state.update(status=result["status"], final_run_path=str(pending.parent / run_id), counts={'accepted': len(result['candidates']), 'rejected': len(result.get('malformed_or_context_outputs', []))})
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
