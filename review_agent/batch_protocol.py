"""Wire format and item-level recovery for grouped validator requests."""
from collections import Counter
import json
from pathlib import Path
import re

from .contracts import sha256_json
from .llm_clients import response_metadata
from .schema_validation import schema_errors

VERSION = "validator_batch_v2"
TASK_TYPE = "candidate_batch_review_v2"
PROMPT = (Path(__file__).resolve().parents[1] / "prompts/triple_validator_batch_v1.txt").read_text(encoding="utf-8").strip()
PROMPT_HASH = sha256_json(PROMPT)
AXES = {
    "source_status": ("supported", "contradicted", "insufficient"),
    "expression_status": ("standard", "revise", "unclear"),
    "scope_status": ("include", "exclude", "unclear"),
}
FIELDS = {
    "candidate_id": {"type": "string", "minLength": 1},
    **{key: {"enum": list(values)} for key, values in AXES.items()},
    "verdict": {"enum": ["valid", "invalid", "uncertain"]},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    "reason_codes": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 80}},
    "evidence_quote": {"type": ["string", "null"], "maxLength": 400},
    "suggested_fix": {"type": ["string", "null"], "maxLength": 240},
}
ITEM_SCHEMA = {"type": "object", "required": list(FIELDS), "properties": FIELDS, "additionalProperties": False}
RESPONSE_SCHEMA = {"type": "object", "required": ["results"], "additionalProperties": False,
                   "properties": {"results": {"type": "array", "items": ITEM_SCHEMA}}}


def _response_rows(content, truncated):
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            if not truncated:
                return []
            match = re.match(r'^\s*\{\s*"results"\s*:\s*\[', content)
            if not match:
                return []
            decoder, position, rows = json.JSONDecoder(), match.end(), []
            while position < len(content):
                position += len(content[position:]) - len(content[position:].lstrip())
                try:
                    row, end = decoder.raw_decode(content, position)
                except ValueError:
                    break
                rest = content[end:].lstrip()
                if rest and rest[0] not in ",]":
                    break
                rows.append(row)
                if not rest or rest[0] == "]":
                    break
                position = len(content) - len(rest) + 1
            return rows
    return content["results"] if isinstance(content, dict) and content.keys() == {"results"} and isinstance(content["results"], list) else []


def _unique_start(text, quote):
    start = text.find(quote)
    return start if start >= 0 and text.find(quote, start + 1) < 0 else None


def _fold_source(text):
    parts, spans = [], []
    for match in re.finditer(r"\s+|\S", text):
        part = match.group()
        parts.append(" " if part.isspace() else part)
        spans.append(match.span())
    return "".join(parts), spans


def accepted_rows(rows, payload):
    candidates = {item["candidate_id"]: item for item in payload["candidates"]}
    source = {item["source_id"]: item["text"] for item in payload["sources"]}
    ids = Counter(item["candidate_id"] for item in rows
                  if isinstance(item, dict) and isinstance(item.get("candidate_id"), str))
    accepted, folded_sources = {}, {}
    for row in rows:
        if schema_errors(row, ITEM_SCHEMA):
            continue
        cid = row["candidate_id"]
        if cid not in candidates or ids[cid] != 1 or not 0 <= row["confidence"] <= 1:
            continue
        quote = row["evidence_quote"]
        if quote is not None:
            if not quote.strip():
                continue
            source_id = candidates[cid]["source_id"]
            text = source[source_id]
            if _unique_start(text, quote) is None:
                if source_id not in folded_sources:
                    folded_sources[source_id] = _fold_source(text)
                folded, spans = folded_sources[source_id]
                simplified = " ".join(quote.split())
                start = _unique_start(folded, simplified)
                if start is None:
                    continue
                exact = text[spans[start][0]:spans[start + len(simplified) - 1][1]]
                if len(exact) > FIELDS["evidence_quote"]["maxLength"]:
                    continue
                row = {**row, "evidence_quote": exact}
        accepted[cid] = row
    return accepted


def judge_once(voter, proposal, feedback=None):
    from .output_structure import response_format

    binding = {"batch_id": proposal["batch_id"], "voter_id": voter["id"],
               "model_id": voter["model_id"], "model_family": voter["model_family"],
               "model_identity": voter["model_identity"]}
    response = voter["client"].complete_json(proposal["input"], system_prompt=PROMPT, compact_json=True,
        max_tokens=voter["max_output_tokens"], timeout_seconds=voter.get("http_timeout_seconds"),
        response_format=response_format(proposal["output_transport"], RESPONSE_SCHEMA, name=VERSION))
    if response.finish_reason not in {None, "stop", "length", "max_tokens"}:
        return {**binding, **response_metadata(response), "task_type": TASK_TYPE,
                "response_status": "invalid_contract", "usable_results": {}, "retryable": False, "split_allowed": False}
    rows = accepted_rows(_response_rows(response.content, response.finish_reason in {"length", "max_tokens"}),
                         proposal["input"])
    return {**binding, **response_metadata(response), "task_type": TASK_TYPE,
            "response_status": "ok" if rows else "invalid_contract", "usable_results": rows,
            "retryable": False, "split_allowed": True}
