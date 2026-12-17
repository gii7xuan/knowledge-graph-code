"""Source-level candidate v4, preserving incomplete and unmapped semantics."""

from copy import deepcopy
from functools import partial
from document.snapshot import json_hash
from ontologyBuild.ontology_adapter import class_reference_index, iter_classes
from schema.candidate_metadata import bind_metadata, class_name_index
from schema.entity_registry import local_entity_id
from schema.fact_identity import relation_semantic_hash
from schema.relation_registry import RelationRegistry
from review_agent.contracts import candidate_id_for

CONTRACT_VERSION = "extraction_candidate_v4"
SPARSE_QUALIFIER_WIRE = "sparse_qualifiers_v1"
QUALIFIER_FIELDS = ("polarity", "condition", "time_scope", "applicability", "modality", "quantifier")
STATUS_VALUES = {"extracted", "not_stated", "unknown"}
MODALITIES = {"asserted", "assumed", "can", "may", "must", "usually", "possible", "necessary", "unknown"}
ABSENCE_PLACEHOLDERS = {'', 'unspecified', 'none', 'null', '无', '未提及'}

ITEM_PROPERTIES = {
    "head": {"type": "string", "minLength": 1}, "surface_relation": {"type": "string", "minLength": 1},
    "tail": {"type": "string", "minLength": 1},
    **{key: {"type": ["string", "null"], "minLength": 1} for key in ("head_type_candidate", "tail_type_candidate", "relation_id_candidate")},
    "schema_hint": {"type": "string", "enum": ["matched_local_schema", "needs_full_schema_lookup", "unknown"]},
    "tail_kind": {"enum": ["entity", "literal", "event", "proposition"]}, "value": {"type": ["string", "number", "boolean", "null"]},
    **{key: {"type": ["string", "null"]} for key in ("datatype", "unit", "language")},
    "qualifiers": {"type": "object", "additionalProperties": False,
                   "properties": {key: {"type": ["string", "null"]} for key in QUALIFIER_FIELDS}},
    "qualifier_status": {"type": "object", "additionalProperties": False,
                         "properties": {key: {"enum": sorted(STATUS_VALUES)} for key in QUALIFIER_FIELDS}},
    "evidence_quotes": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1},
}
from .semantic_context import SCHEMA as SEMANTIC_SCHEMA
ITEM_PROPERTIES['semantic_context'] = deepcopy(SEMANTIC_SCHEMA)
RESPONSE_SCHEMA = {"type": "object", "additionalProperties": False,
                   "properties": {"triplets": {"type": "array", "items": {"type": "object", "properties": ITEM_PROPERTIES,
                       "required": ["head", "surface_relation", "tail", "head_type_candidate", "tail_type_candidate",
                                    "relation_id_candidate", "tail_kind", "evidence_quotes"],
                       "additionalProperties": False}},
                       "coverage_status": {"enum": ["complete_for_supplied_scope", "partial", "truncated", "unknown"]}},
                   "required": ["triplets", "coverage_status"]}

LEGACY_RESPONSE_SCHEMA = deepcopy(RESPONSE_SCHEMA)
_legacy_item = LEGACY_RESPONSE_SCHEMA["properties"]["triplets"]["items"]
_legacy_item["required"][-1:-1] = ["qualifiers", "qualifier_status"]
for _key in ("qualifiers", "qualifier_status"):
    _legacy_item["properties"][_key]["required"] = list(QUALIFIER_FIELDS)


def normalize_qualifiers(raw, *, sparse=False):
    supplied, status = raw.get("qualifiers"), raw.get("qualifier_status")
    supplied = {} if supplied is None else supplied
    status = {} if status is None else status
    if not isinstance(supplied, dict) or not isinstance(status, dict):
        raise ValueError("qualifiers and qualifier_status must be objects")
    values, states, issues = {}, {}, []
    for field in QUALIFIER_FIELDS:
        value = supplied.get(field)
        state = status.get(field, "unknown")
        if value is not None and not isinstance(value, str):
            issues.append("INVALID_QUALIFIER_" + field.upper())
            value, state = None, "unknown"
        elif sparse:
            if isinstance(value, str):
                value = value.strip()
                if value.casefold() in ABSENCE_PLACEHOLDERS:
                    value = None
            if value == "unknown":
                value, state = ("unknown" if field == "polarity" else None), "unknown"
            elif field not in status:
                if value is None:
                    value, state = ("positive", "extracted") if field == "polarity" else (None, "not_stated")
                else:
                    state = "extracted"
        if state not in STATUS_VALUES:
            state = "unknown"
        if state == 'not_stated' and (value is None or isinstance(value, str) and value.strip().casefold() in ABSENCE_PLACEHOLDERS):
            value = None
        if (state == "extracted" and not value) or (state == "not_stated" and value not in (None, "", "unspecified")):
            issues.append("INCONSISTENT_QUALIFIER_" + field.upper())
            state = "unknown"
        if field == "polarity" and value not in {"positive", "negative"}:
            if sparse and value not in (None, "unknown"):
                issues.append("INVALID_QUALIFIER_POLARITY")
            value, state = "unknown", "unknown"
        elif field == "modality" and value and value not in MODALITIES:
            issues.append("INVALID_MODALITY")
            state = "unknown"
        values[field], states[field] = value, state
    return values, states, issues


def quote_anchors(quotes, scope, index):
    text = index["source_snapshot"]["canonical_text"]
    anchors, issues = [], []
    for quote in quotes:
        if not isinstance(quote, str) or not quote:
            issues.append("EMPTY_EXTRACTION_QUOTE")
            continue
        occurrences, position = [], scope["context_start"]
        while position < scope["context_end"]:
            found = text.find(quote, position, scope["context_end"])
            if found < 0: break
            occurrences.append(found)
            position = found + 1
        if len(occurrences) != 1:
            issues.append("QUOTE_AMBIGUOUS" if occurrences else "QUOTE_UNLOCATED")
            continue
        start, end = occurrences[0], occurrences[0] + len(quote)
        chunks = [chunk for chunk in index["chunks"] if chunk["section_id"] == scope["section_id"]
                  and chunk["document_start"] < end and chunk["document_end"] > start]
        if not chunks:
            issues.append("QUOTE_OUTSIDE_SOURCE_SECTION")
            continue
        owner = next((c for c in chunks if c["document_start"] <= start < c["document_end"]), chunks[0])
        identity = [index["document_id"], index["document_version"], "canonical_document", None, start, end]
        import hashlib, json
        anchors.append({"evidence_id": "ev_" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()[:20],
                        "document_id": index["document_id"], "document_version": index["document_version"],
                        "chunk_id": owner["chunk_id"], "section_id": scope["section_id"],
                        "quote": quote, "text": quote, "start": start, "end": end,
                        "chunk_start": start-owner["document_start"], "chunk_end": end-owner["document_start"],
                        "offset_basis": "canonical_document", "source_anchor_kind": "document_span",
                        "span_chunk_ids": [c["chunk_id"] for c in chunks],
                        "anchor_valid": True, "semantic_status": "unknown"})
    return anchors, issues


class CandidateNormalizationContext:
    """Reusable lookups for the extraction run's frozen ontology."""

    def __init__(self, ontology):
        registry = RelationRegistry(ontology)
        items = list(iter_classes(ontology))
        classes = {item['id']: item for item in items}
        class_ids = {str(item['id']): item for item in items}
        self.bind_metadata = partial(bind_metadata, ontology=ontology, registry=registry,
                                     classes=class_ids, name_index=class_name_index(class_ids))
        self.relation_semantic_hash = partial(relation_semantic_hash, ontology, registry=registry,
                                             classes=classes, references=class_reference_index(ontology))


def normalize_candidate(raw, *, index, scope, ontology, release_binding, run_id, ordinal, prompt_hash,
                        require_semantic_context=False, qualifier_wire_policy=None, normalization_context=None,
                        sparse_qualifiers=False):
    if not isinstance(raw,dict): raise ValueError('candidate must be an object')
    raw=deepcopy(raw)
    wire_trace=None
    if qualifier_wire_policy is not None:
        from .qualifier_wire import project
        raw,wire_trace=project(raw,qualifier_wire_policy)
    if require_semantic_context and raw.get('semantic_context') is None:
        raw['semantic_context']={'entity_mentions':{side:{'entity_surface':raw.get(side),'canonical_entity':raw.get(side),
            'referent_scope':None} for side in ('head','tail')},'relation_meaning':{'semantic_equivalence':'unresolved','note':'not supplied'},
            'qualifier_attachments':[],'knowledge_scope':'unresolved'}
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) and raw[k].strip()
                                           for k in ("head", "surface_relation", "tail")):
        raise ValueError("candidate requires nonempty head, surface_relation and tail")
    qualifiers, states, issues = normalize_qualifiers(raw, sparse=sparse_qualifiers)
    if raw.get("tail_kind", "entity") not in {"entity", "literal", "event", "proposition"}:
        issues.append("INVALID_TAIL_KIND")
    if raw.get("tail_kind") == "literal" and (not raw.get("datatype") or raw.get("value") is None):
        issues.append("INCOMPLETE_TYPED_LITERAL")
    if isinstance(raw.get("value"), (dict, list)):
        issues.append("INVALID_LITERAL_VALUE")
    quotes = raw.get("evidence_quotes") or ([raw["evidence_quote"]] if raw.get("evidence_quote") else [])
    if not isinstance(quotes, list):
        raise ValueError("evidence_quotes must be an array")
    anchors, quote_issues = quote_anchors(quotes, scope, index)
    issues.extend(quote_issues)
    identity = candidate_id_for(run_id, index["document_id"], scope["source_chunk_id"], ordinal)
    triple = {"head": raw["head"], "surface_relation": raw["surface_relation"], "tail": raw["tail"],
              "head_entity_id": local_entity_id(index["document_id"], index["document_version"], raw["head"]),
              "tail_entity_id": local_entity_id(index["document_id"], index["document_version"], raw["tail"]) if raw.get("tail_kind", "entity") == "entity" else None,
              "relation_id": None, "relation_label": None,
              "mapping_status": 'unassigned', "head_type": None, "tail_type": None,
              **{key: raw.get(key) for key in ("value", "datatype", "unit", "language")},
              "tail_kind": raw.get("tail_kind", "entity"), "qualifiers": qualifiers, "qualifier_status": states}
    if raw.get('semantic_context') is not None:
        from .semantic_context import attach_context
        triple['semantic_context'] = attach_context(raw['semantic_context'],anchors,scope)
    bind = normalization_context.bind_metadata if normalization_context else partial(bind_metadata, ontology=ontology)
    triple = bind({'triple': triple}, extraction_hints=raw)['triple']
    candidate = {"schema_version": CONTRACT_VERSION, "contract_version": CONTRACT_VERSION,
                 "candidate_id": identity, "revision": 1, "run_id": run_id, "source_ordinal": ordinal,
                 "document_id": index["document_id"], "document_version": index["document_version"],
                 "domain": ontology.get("domain") or "default", "fact_namespace": ontology.get("domain") or "default",
                 "source_snapshot_id": index["source_snapshot"]["snapshot_id"], "source_index_hash": index["index_content_hash"],
                 "source_chunk_id": scope["source_chunk_id"], "section_id": scope["section_id"],
                 "source_scope": deepcopy(scope), "triple": triple, "evidence_items": anchors,
                 "extraction_quote": quotes[0] if quotes else None, "evidence_quotes": quotes,
                 "extraction_hints": {key: raw.get(key) for key in ("relation_id_candidate", "head_type_candidate", "tail_type_candidate", "schema_hint")},
                 "contract_issues": issues, "extraction_prompt_version": "extraction_v5_semantic_scope_v2",
                 "extraction_contract_hash": json_hash(RESPONSE_SCHEMA if sparse_qualifiers else LEGACY_RESPONSE_SCHEMA),
                 "extraction_prompt_hash": prompt_hash, "fact_identity_version": "source_local_fact_v1",
                 "fact_key_state": "provisional", **release_binding}
    if not anchors:
        candidate["contract_issues"].append("NO_VERIFIED_SOURCE_ANCHOR")
    if (triple.get('relation_id') and anchors and not issues and all(state != "unknown" for state in states.values())
            and qualifiers["polarity"] in {"positive", "negative"}):
        candidate["fact_key_state"] = "canonical"
    from review_agent.contracts import fact_key_for
    candidate["fact_identity_version"] = "fact_identity_v3" if triple.get('semantic_context') else "fact_identity_v2"
    semantic_hash = normalization_context.relation_semantic_hash if normalization_context else partial(relation_semantic_hash, ontology)
    candidate["triple"]["relation_semantic_hash"] = semantic_hash(triple.get('relation_id'))
    candidate["fact_key"] = fact_key_for(candidate)
    if wire_trace is not None:candidate['extraction_format_normalization']=wire_trace
    if sparse_qualifiers:
        candidate['extraction_qualifier_wire_version'] = SPARSE_QUALIFIER_WIRE
    return candidate


def refresh_revision(candidate):
    """A changed expression cannot inherit canonical identity or trusted mapping."""
    if candidate.get("contract_version") != CONTRACT_VERSION:
        return
    candidate["fact_key_state"] = "provisional"
    triple = candidate["triple"]
    for endpoint in ("head", "tail"):
        triple[endpoint + "_entity_id"] = (local_entity_id(candidate["document_id"], candidate["document_version"], triple[endpoint])
                                            if endpoint == "head" or triple.get("tail_kind", "entity") == "entity" else None)
    triple["mapping_status"] = "revision_requires_revalidation"
