"""One fail-closed admission contract for automatic, human and import paths."""
from dataclasses import dataclass, field
from copy import deepcopy
from pathlib import Path
from typing import Any
import math

from document.hierarchy_index import load_document_index
from document.index_integrity import validate_document_index
from document.snapshot import validate_snapshot
from evidence.verification import make_evidence_bundle, verify_evidence_bundle
from ontologyBuild.release_service import load_release
from schema.relation_registry import RelationRegistry
from schema.entity_registry import local_entity_id
from .contracts import canonical_json, sha256_json, fact_key_for
from .ontology_guard import OntologyGuard, load_snapshot

QUALIFIERS = ("polarity", "condition", "time_scope", "applicability", "modality", "quantifier")
SEMANTIC_TAIL_KINDS = {"event", "proposition"}
NODE_TAIL_KINDS = {"entity"} | SEMANTIC_TAIL_KINDS
SUPPORTED_TAIL_KINDS = NODE_TAIL_KINDS | {"literal"}
UNKNOWN_PLACEHOLDERS = {"", "unknown", "unspecified", "none", "null", "n/a", "无"}
BATCH_PROJECTION_NORMALIZATION = "open_schema_batch_v1"
ROOT = Path(__file__).resolve().parents[1]
VERSION = "admission_v1"


@dataclass
class AdmissionResult:
    allowed: bool
    reason_codes: list = field(default_factory=list)
    evidence_bundle: dict = field(default_factory=dict)
    assessments: list = field(default_factory=list)
    guard: dict = field(default_factory=dict)
    canonical_fact_key: str | None = None

    def to_dict(self):
        return {"version": VERSION, "allowed": self.allowed, "reason_codes": self.reason_codes,
                "evidence_hash": self.evidence_bundle.get("evidence_hash"), "canonical_fact_key": self.canonical_fact_key,
                "guard": self.guard}


def relation_review_policy(config):
    return {"ontology_guard_enabled": (config.get("ontology_guard") or {}).get("enabled", True),
            "synonym_normalization": deepcopy(config.get("synonym_normalization") or {}),
            **({"scope_policy": deepcopy(config["scope_policy"])} if config.get("scope_policy") else {})}


def allows_open_relations(policy):
    policy = policy or {}
    return (policy.get("ontology_guard_enabled") is False
            and (policy.get("synonym_normalization") or {}).get("allow_open_relations", True))


def relation_fields(candidate, policy, *, ontology_path=None):
    from .synonym_normalizer import normalizer_for, normalize_entity, surface_relation
    config = (policy or {}).get("synonym_normalization") or {}
    if config.get("enabled"):
        return normalizer_for(config, candidate.get("ontology_path") or ontology_path).fields(candidate.get("triple") or {})
    if allows_open_relations(policy):
        surface = surface_relation(candidate.get("triple") or {})
        return {"surface_relation": surface, "normalized_relation": normalize_entity(surface),
                "normalization_source": "open_surface"}
    return {}


def _normalize_open_schema_triple(candidate, triple):
    from extract_triplets.candidate_contract import MODALITIES

    qualifiers = dict(triple.get("qualifiers") or {})
    statuses = dict(triple.get("qualifier_status") or {})
    for key in QUALIFIERS:
        value = qualifiers.get(key)
        text = value.strip() if isinstance(value, str) else value
        placeholder = text is None or isinstance(text, str) and text.casefold() in UNKNOWN_PLACEHOLDERS
        if key == "polarity" and placeholder:
            qualifiers[key], statuses[key] = "positive", "extracted"
        elif placeholder:
            qualifiers[key], statuses[key] = None, "not_stated"
        elif key == "polarity" and text in ("positive", "negative"):
            qualifiers[key], statuses[key] = text, "extracted"
        elif key == "modality" and isinstance(text, str) and text in MODALITIES:
            qualifiers[key], statuses[key] = text, "extracted"
        elif (key not in {"polarity", "modality"} and isinstance(text, str)
              and statuses.get(key) in (None, "unknown", "extracted")):
            qualifiers[key], statuses[key] = text, "extracted"

    normalized = {**triple, "qualifiers": qualifiers, "qualifier_status": statuses}
    kind = normalized.get("tail_kind")
    if kind is None or isinstance(kind, str) and kind.strip().casefold() in UNKNOWN_PLACEHOLDERS:
        normalized["tail_kind"] = "entity"
    _fill_missing_endpoint_ids(candidate, normalized)

    if normalized["tail_kind"] == "literal":
        datatype = normalized.get("datatype")
        if datatype is None or isinstance(datatype, str) and datatype.strip().casefold() in UNKNOWN_PLACEHOLDERS:
            normalized["datatype"] = "string"
        if normalized.get("value") is None or isinstance(normalized["value"], (dict, list)):
            tail = normalized.get("tail")
            if isinstance(tail, str) and tail.strip():
                # The literal canonicalizer accepts any non-true token as false.
                # Only explicit Boolean lexemes can fill a missing Boolean value.
                if normalized["datatype"] in {"boolean", "http://www.w3.org/2001/XMLSchema#boolean"}:
                    tail = {"true": "true", "false": "false", "1": "true", "0": "false"}.get(tail.strip())
                normalized["value"] = tail
    return normalized


def _fill_missing_endpoint_ids(candidate, triple):
    kind = triple.get("tail_kind")
    endpoints = ("head", "tail") if isinstance(kind, str) and kind in NODE_TAIL_KINDS else ("head",)
    for endpoint in endpoints:
        name, id_key = triple.get(endpoint), f"{endpoint}_entity_id"
        if isinstance(name, str) and name.strip() and not triple.get(id_key):
            triple[id_key] = local_entity_id(candidate.get("document_id"), candidate.get("document_version"), name)


def admitted_candidate(candidate, policy, fields, *, admission_basis=None):
    """Project the reviewed relation without replacing the immutable source revision."""
    from .synonym_normalizer import open_relation_hash
    triple = {**candidate["triple"], **fields}
    open_schema = allows_open_relations(policy)
    normalize_batch = (open_schema and admission_basis == "batch_screening_v2"
                       and policy.get("batch_projection_normalization") == BATCH_PROJECTION_NORMALIZATION)
    if normalize_batch:
        triple = _normalize_open_schema_triple(candidate, triple)
    kind = triple.get("tail_kind")
    semantic_tail = isinstance(kind, str) and kind in SEMANTIC_TAIL_KINDS
    if open_schema and semantic_tail and not normalize_batch:
        _fill_missing_endpoint_ids(candidate, triple)
    projected = {**candidate, "triple": triple}
    if open_schema:
        if (normalize_batch or semantic_tail) and projected.get("fact_identity_version") not in {"fact_identity_v2", "fact_identity_v3"}:
            projected["fact_identity_version"] = "fact_identity_v3" if triple.get("semantic_context") else "fact_identity_v2"
        relation = triple.get("relation_id") or triple.get("normalized_relation")
        if relation:
            identity_triple = {**triple, "relation_id": relation, "relation_semantic_hash": (
                triple.get("relation_semantic_hash") or open_relation_hash(triple.get("normalized_relation") or relation))}
            projected.update(fact_key_state="canonical", fact_key=fact_key_for(
                {**projected, "triple": identity_triple, "fact_key_state": "canonical"}))
    return projected


def validate_admission(candidate, decision, ontology_release, source_snapshot, evidence_bundle, assessments, mode, *, fields=None):
    """Only source/semantic facts enter this result; flags and cached booleans do not."""
    reasons = []
    policy = decision.get("admission_policy") or {}
    open_schema = allows_open_relations(policy)
    if fields is None:
        fields = relation_fields(candidate, policy)
    if fields or open_schema:
        try:
            candidate = admitted_candidate(candidate, policy, fields, admission_basis=decision.get("admission_basis"))
        except (KeyError, ValueError, TypeError, ArithmeticError):
            return AdmissionResult(False, ["CANONICAL_FACT_KEY_MISMATCH"])
    if candidate.get("contract_version") != "extraction_candidate_v4": reasons.append("LEGACY_CANDIDATE_REQUIRES_VERIFIED_V4_REVISION")
    if candidate.get("fact_key_state") != "canonical": reasons.append("CANDIDATE_IDENTITY_PROVISIONAL")
    if decision.get("revision") != candidate.get("revision"): reasons.append("DECISION_REVISION_MISMATCH")
    if decision.get("candidate_id") != candidate.get("candidate_id"): reasons.append("DECISION_CANDIDATE_MISMATCH")
    if decision.get("active") is False: reasons.append("DECISION_NOT_CURRENT")
    if not open_schema:
        for key, release_key in (("ontology_release_id", "release_id"), ("ontology_version", "ontology_version"), ("profile_hash", "profile_hash")):
            if not candidate.get(key) or candidate.get(key) != ontology_release.manifest.get(release_key): reasons.append("ONTOLOGY_RELEASE_BINDING_MISMATCH")
    blocked_states={"pending_ontology_alignment", "awaiting_ontology_review", "awaiting_ontology_release", "schema_unresolved", "revision_required",'excluded_by_scope','mapping_review','scope_review','superseded_by_split',
                    'semantic_revision_required','normalization_required','evidence_insufficient','expression_review','review_incomplete','source_review'}
    if (decision.get('scope_policy_decision') or {}).get('excluded_from_main_graph'):
        reasons.append('EXCLUDED_BY_SCOPE')
    if not (mode=='human' and decision.get('decision')=='human_accept'): blocked_states.add('reaudit_required')
    if open_schema:
        blocked_states -= {"pending_ontology_alignment", "awaiting_ontology_review", "awaiting_ontology_release",
                           "schema_unresolved", "mapping_review"}
        if decision.get("admission_basis") == "batch_screening_v2":
            blocked_states.discard("reaudit_required")
    if candidate.get("workflow_state") in blocked_states:
        reasons.append("CANDIDATE_WORKFLOW_NOT_ADMITTED")
    triple = candidate.get("triple") or {}
    qualifiers, statuses = triple.get("qualifiers") or {}, triple.get("qualifier_status") or {}
    if (not isinstance(qualifiers, dict) or not isinstance(statuses, dict)
            or any(not isinstance(triple.get(k), str) for k in ("head", "tail", "tail_kind"))
            or any(triple.get(k) is not None and not isinstance(triple[k], str) for k in ("head_type", "tail_type", "datatype", "unit", "language", "relation_id"))
            or any(v is not None and not isinstance(v, str) for v in qualifiers.values())
            or any(not isinstance(v, str) for v in statuses.values())
            or not isinstance(assessments, list) or any(not isinstance(a, dict) for a in assessments)):
        return AdmissionResult(False, sorted(set(reasons + ["CANDIDATE_OR_ASSESSMENT_FIELDS_INVALID"])))
    if set(qualifiers) != set(QUALIFIERS) or set(statuses) != set(QUALIFIERS): reasons.append("COMPLETE_QUALIFIERS_REQUIRED")
    if qualifiers.get("polarity") not in {"positive", "negative"}: reasons.append("POLARITY_UNKNOWN")
    for key in QUALIFIERS:
        if statuses.get(key) not in {"extracted", "not_stated"}: reasons.append("QUALIFIER_STATUS_UNKNOWN")
        if qualifiers.get(key) is not None and not isinstance(qualifiers[key], str): reasons.append("QUALIFIER_VALUE_TYPE_INVALID")
        if statuses.get(key) == "extracted" and (not isinstance(qualifiers.get(key), str) or not qualifiers[key].strip()): reasons.append("EXTRACTED_QUALIFIER_VALUE_MISSING")
        if statuses.get(key) == "not_stated" and qualifiers.get(key) is not None: reasons.append("QUALIFIER_VALUE_STATUS_CONFLICT")
    from extract_triplets.candidate_contract import MODALITIES
    if qualifiers.get("modality") is not None and qualifiers["modality"] not in MODALITIES - {"unknown"}: reasons.append("MODALITY_UNKNOWN_OR_UNSUPPORTED")
    for endpoint in ("head", "tail"):
        if endpoint == "tail" and triple.get("tail_kind") == "literal": continue
        # Present implementation uses conservative document-local identity. It must
        # never silently turn equal display names into cross-document entities.
        expected = local_entity_id(candidate.get("document_id"), candidate.get("document_version"), triple.get(endpoint))
        if not triple.get(endpoint) or triple.get(endpoint + "_entity_id") != expected: reasons.append("ENTITY_IDENTITY_UNVERIFIED")
    if candidate.get("fact_identity_version") not in {"fact_identity_v2", "fact_identity_v3"}:
        reasons.append("RELATION_SEMANTIC_IDENTITY_UNVERIFIED")
    if triple.get("tail_kind") not in SUPPORTED_TAIL_KINDS:
        reasons.append("TAIL_KIND_UNSUPPORTED")
    if open_schema:
        if not str(triple.get("normalized_relation") or "").strip():
            reasons.append("RELATION_EXPRESSION_MISSING")
    else:
        relation = RelationRegistry(ontology_release.ontology).resolve(triple.get("relation_id") or "")
        if not relation["relation_id"] or relation["relation_id"] != triple.get("relation_id"): reasons.append("STANDARD_RELATION_ID_REQUIRED")
        from schema.fact_identity import relation_semantic_hash
        if triple.get("relation_semantic_hash") != relation_semantic_hash(ontology_release.ontology, triple.get("relation_id")):
            reasons.append("RELATION_SEMANTIC_IDENTITY_UNVERIFIED")
        from ontologyBuild.ontology_adapter import iter_classes
        formal_classes = {c["id"] for c in iter_classes(ontology_release.ontology)}
        if triple.get("head_type") not in formal_classes or (triple.get("tail_kind") == "entity" and triple.get("tail_type") not in formal_classes):
            reasons.append("STANDARD_ENDPOINT_TYPE_REQUIRED")
    if triple.get("tail_kind") == "literal":
        if not triple.get("datatype") or triple.get("value") is None or isinstance(triple.get("value"), (dict, list)):
            reasons.append("TYPED_LITERAL_INCOMPLETE")
    from .ontology_guard import disabled_check
    guard = disabled_check() if open_schema else OntologyGuard(load_snapshot(ontology_release.ontology)).check(candidate)
    if guard["status"] != "pass": reasons.append("ONTOLOGY_GUARD_NOT_PASS")
    try:
        validate_snapshot(source_snapshot["source_snapshot"])
        validate_document_index(source_snapshot, candidate.get("source_index_hash"))
        if (candidate.get("document_id") != source_snapshot["document_id"] or candidate.get("document_version") != source_snapshot["document_version"]
                or candidate.get("source_snapshot_id") != source_snapshot["source_snapshot"]["snapshot_id"]):
            reasons.append("SOURCE_SNAPSHOT_BINDING_MISMATCH")
        if sha256_json({k: v for k, v in evidence_bundle.items() if k != "evidence_hash"}) != evidence_bundle.get("evidence_hash"):
            reasons.append("EVIDENCE_BUNDLE_HASH_MISMATCH")
        verified = verify_evidence_bundle(evidence_bundle, source_snapshot, candidate)
        if not verified["items"] or verified.get("rejected_items"): reasons.append("SOURCE_ANCHOR_INVALID_OR_MISSING")
    except (KeyError, ValueError, TypeError) as exc:
        reasons.append("SOURCE_SNAPSHOT_OR_INDEX_INVALID")
        verified = {}
    ids = {i["evidence_id"] for i in verified.get("items", [])}
    if not assessments or any(not isinstance(a, dict) or a.get("evidence_id") not in ids for a in assessments): reasons.append("ASSESSMENT_REFERENCES_INVALID")
    if any(a.get("role") not in {"support", "counter", "context", "irrelevant"} for a in assessments): reasons.append("ASSESSMENT_ROLE_INVALID")
    supports = {a["evidence_id"] for a in assessments if a.get("role") == "support"}
    if not supports: reasons.append("SOURCE_SEMANTIC_SUPPORT_MISSING")
    from evidence.units import can_support
    if any(i['evidence_id'] in supports and not can_support(i) for i in verified.get('items',[])):
        reasons.append('NON_SUBSTANTIVE_SOURCE_CANNOT_SUPPORT_FACT')
    batch = decision.get('admission_basis') == 'batch_screening_v2'
    scoped = bool(triple.get('semantic_context')) or any(a.get('knowledge_scope') for a in assessments)
    if batch:
        if any(a.get('scope_status') != 'include' or a.get('expression_status') != 'standard'
               for a in assessments if a.get('role') == 'support'):
            reasons.append('BATCH_THREE_AXIS_APPROVAL_REQUIRED')
    elif scoped:
        from .scope_policy import DEFAULT_POLICY
        scope_policy=(decision.get('admission_policy') or {}).get('scope_policy') or DEFAULT_POLICY
        scopes={a.get('knowledge_scope') for a in assessments if a.get('role')=='support'}
        expressions={a.get('expression_status') for a in assessments if a.get('role')=='support'}
        action_scope = (decision.get('consensus') or {}).get('review_axes', {}).get('scope', {})
        if ((decision.get('admission_policy') or {}).get('tiered_routing')
                and action_scope.get('aggregation_policy') == 'scope_action_majority_v1'
                and action_scope.get('status') == 'include' and action_scope.get('classification_confirmed')):
            scope_voters = set(action_scope.get('action_support_voter_ids') or [])
            scopes = {a.get('knowledge_scope') for a in assessments
                      if a.get('role') == 'support' and a.get('voter_id') in scope_voters}
        same_include_action = (bool((decision.get('admission_policy') or {}).get('tiered_routing'))
            and bool(scopes) and scopes <= {'general', 'conditional'}
            and action_scope.get('status') == 'include' and action_scope.get('classification_confirmed'))
        if not scopes or None in scopes or 'unresolved' in scopes or len(scopes)!=1 and not same_include_action:
            reasons.append('KNOWLEDGE_SCOPE_CONFIRMATION_REQUIRED')
        if scopes & set(scope_policy.get('excluded_scopes',[])): reasons.append('EXCLUDED_BY_SCOPE')
        if expressions!={'faithful'}: reasons.append('FAITHFUL_EXPRESSION_CONFIRMATION_REQUIRED')
    if any(a.get("role") == "counter" for a in assessments): reasons.append("UNRESOLVED_COUNTEREVIDENCE")
    final = decision.get("decision")
    duplicate = decision.get("admission_basis") == "duplicate_review_v1"
    if final == "auto_accept" and duplicate:
        if mode != "active" or not policy.get("auto_accept_enabled"):
            reasons.append("AUTOMATIC_ADMISSION_DISABLED")
        if not decision.get("dedup_parent_decision_id") or not decision.get("dedup_parent_audit_id"):
            reasons.append("EXACT_DUPLICATE_APPROVAL_REQUIRED")
    elif final == "auto_accept" and batch:
        if mode != "active" or not open_schema or not policy.get("auto_routing_enabled") or not policy.get("auto_accept_enabled"):
            reasons.append("AUTOMATIC_ADMISSION_DISABLED")
        if not decision.get("batch_screening_policy_hash") or not decision.get("batch_id"):
            reasons.append("EXACT_BATCH_APPROVAL_REQUIRED")
    elif final == "auto_accept":
        policy = decision.get("admission_policy") or {}
        threshold = policy.get("accept_threshold")
        probability = decision.get("calibrated_probability")
        tiered = bool(policy.get('tiered_routing'))
        fallback = tiered and decision.get('admission_basis') == 'rule_fallback'
        if not fallback and any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1 for value in (threshold, probability)):
            reasons.append("AUTOMATIC_PROBABILITY_OR_THRESHOLD_INVALID")
            threshold, probability = 1, -1
        if mode != "active" or not policy.get("auto_accept_enabled"): reasons.append("AUTOMATIC_ADMISSION_DISABLED")
        if not tiered and (not policy.get("policy_ready") or not policy.get("calibrator_ready") or threshold is None
                or decision.get("calibration_status") != "ok" or decision.get("calibrated_probability") is None
                or probability < (threshold or 0)
                or decision.get("policy_version") != policy.get("policy_version")):
            reasons.append("AUTOMATIC_POLICY_OR_CALIBRATION_INVALID")
        if tiered:
            from types import SimpleNamespace
            from .tiered_routing import compute_proposed_route, classify_axes
            consensus = decision.get('consensus') or {}
            signals = classify_axes(consensus.get('review_axes') or {},
                complete=consensus.get('independent_review_completed',False), guard=guard)
            calibration = SimpleNamespace(probability=decision.get('calibrated_probability'), status=decision.get('calibration_status'))
            rerouted = compute_proposed_route(guard=guard, evidence=verified, consensus=consensus,
                probability=calibration, admission_policy=policy, axes_signal=signals,
                knowledge_value=decision.get('knowledge_value'),
                auto_revision_count=candidate.get('auto_revision_count',0))
            if (rerouted['decision']!='auto_accept' or rerouted.get('admission_basis')!=decision.get('admission_basis')
                    or decision.get('policy_version')!=policy.get('policy_version')
                    or decision.get('calibrator_artifact_sha256')!=policy.get('calibrator_artifact_sha256')):
                reasons.append('AUTOMATIC_POLICY_OR_CALIBRATION_INVALID')
        if decision.get("consensus", {}).get("admission_consensus", {}).get("result") != "accept_consensus": reasons.append("CURRENT_ADMISSION_CONSENSUS_MISSING")
        if not decision.get("selected_proposal_digest") or not decision.get("selected_round_id"): reasons.append("EXACT_PROPOSAL_REQUIRED")
    elif final == "human_accept":
        if decision.get("source") != "human_confirmed" or not decision.get("human_bundle_id"):
            reasons.append("BOUND_HUMAN_BUNDLE_REQUIRED")
    else: reasons.append("DECISION_DOES_NOT_ADMIT")
    try: fact_key = candidate["fact_key"] if open_schema else fact_key_for(candidate)
    except (KeyError, ValueError, TypeError, ArithmeticError): fact_key = "provisional:invalid_literal"
    if not candidate.get("fact_key") or candidate["fact_key"] != fact_key or fact_key.startswith("provisional:"):
        reasons.append("CANONICAL_FACT_KEY_MISMATCH")
    return AdmissionResult(not reasons, sorted(set(reasons)), verified, assessments, guard, fact_key)


def candidate_release_path(candidate, manifest):
    path = (candidate.get('ontology_release_path') or manifest.get('ontology_release_path')
            or candidate.get("ontology_path") or manifest.get("ontology_path"))
    if not path: raise ValueError("ontology release path missing")
    path = Path(path)
    if not path.is_absolute(): path = ROOT / path
    return path.parent if path.is_file() else path


def verify_candidate_release(candidate, release):
    for candidate_key,release_key in (('ontology_release_id','release_id'),('ontology_version','ontology_version'),('profile_hash','profile_hash')):
        if (candidate.get('contract_version')=='extraction_candidate_v4' or candidate.get(candidate_key)) and candidate.get(candidate_key)!=release.manifest.get(release_key):
            raise ValueError('ontology release binding mismatch: '+candidate_key)


def load_admission_artifacts(repository, candidate, *, open_schema=False):
    manifest = repository.get_run(candidate["run_id"])
    release = None
    if not open_schema:
        release = load_release(candidate_release_path(candidate, manifest))
        verify_candidate_release(candidate, release)
    document = load_document_index(manifest["document_path"], candidate.get("source_index_hash"), require_verified=True)
    return release, document


def canonicalize_revision(repository, candidate):
    """Compute identity before freezing a new revision; this grants no admission."""
    if candidate.get("contract_version") != "extraction_candidate_v4": return candidate
    candidate = deepcopy(candidate)
    candidate["fact_key_state"] = "provisional"
    try:
        release, document = load_admission_artifacts(repository, candidate)
        triple = candidate["triple"]
        registry = RelationRegistry(release.ontology)
        guard = OntologyGuard(load_snapshot(release.ontology))
        from schema.candidate_metadata import unique_class_id
        for field in ("head_type", "tail_type"):
            if triple.get(field): triple[field] = unique_class_id(guard.classes, triple[field])
        resolved = registry.resolve(triple.get("relation_id") or "")
        if not resolved["relation_id"] and not triple.get('relation_id'):
            proposed = registry.resolve_references(triple.get('surface_relation'), triple.get('relation_label'))
            if proposed['relation_id']:
                probe=deepcopy(candidate);probe['triple']['relation_id']=proposed['relation_id']
                resolved=(proposed if guard.check(probe).get('status')=='pass' else
                    {'relation_id':None,'status':'needs_full_schema_lookup'})
            else:resolved=proposed
            if resolved.get('relation_id'):
                triple['relation_mapping_source'] = 'unique_alias_auto_bind'
        triple.update(relation_id=resolved["relation_id"], mapping_status=resolved["status"])
        from schema.fact_identity import relation_semantic_hash
        candidate["fact_identity_version"] = "fact_identity_v3" if triple.get('semantic_context') else "fact_identity_v2"
        triple["relation_semantic_hash"] = relation_semantic_hash(release.ontology, resolved["relation_id"])
        for endpoint in ("head", "tail"):
            triple[endpoint + "_entity_id"] = (
                local_entity_id(candidate["document_id"], candidate["document_version"], triple[endpoint])
                if endpoint == "head" or triple.get("tail_kind") in NODE_TAIL_KINDS else None
            )
        statuses = triple.get("qualifier_status") or {}
        complete = set(statuses) == set(QUALIFIERS) and all(v in {"extracted", "not_stated"} for v in statuses.values())
        if resolved["relation_id"] and complete and (triple.get("qualifiers") or {}).get("polarity") in {"positive", "negative"}:
            candidate["fact_key_state"] = "canonical"
        candidate["fact_key"] = fact_key_for(candidate)
    except (ValueError, KeyError, OSError):
        candidate["fact_key_state"] = "provisional"
        candidate["fact_key"] = fact_key_for(candidate)
    return candidate
