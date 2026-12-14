"""Conservative structure checks and duplicate detection for bulk review."""
from collections import defaultdict
import unicodedata

from .contracts import sha256_json
from .synonym_normalizer import normalize_entity, surface_relation


def canonical_name(value):
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def structural_issues(candidate, policy):
    triple = candidate.get("triple") or {}
    names = [triple.get("head"), triple.get("tail")]
    for side, name in zip(("head", "tail"), names):
        if not isinstance(name, str) or not name.strip():
            return ["EMPTY_ENTITY"]
        if side == "tail" and triple.get("tail_kind") == "literal":
            continue
        if all(unicodedata.category(ch)[0] in {"P", "Z", "C"} for ch in name):
            if not (triple.get("relation_id") and triple.get(f"{side}_type")):
                return ["PUNCTUATION_ONLY_ENTITY"]
        if (len(name.strip()) > policy.get("max_entity_chars", 80) and any(ch in name for ch in "。！？\n")
                and not triple.get(f"{side}_type")):
            return ["SENTENCE_AS_ENTITY"]
    if (policy.get("drop_self_loops") and triple.get("tail_kind", "entity") == "entity"
            and canonical_name(names[0]) == canonical_name(names[1])):
        # A formal reflexive relation or distinct identifiers can legitimately
        # use the same surface name. Only flag unmapped, identical mentions.
        ids = {triple[key] for key in ("head_entity_id", "tail_entity_id")
               if isinstance(triple.get(key), str) and triple[key]}
        if not triple.get("relation_id") and len(ids) == 1 and names[0].strip() == names[1].strip():
            return ["UNMAPPED_SELF_LOOP"]
    return []


def duplicate_key(candidate, normalizer=None):
    triple = candidate.get("triple") or {}
    anchors = candidate.get("evidence_items") or []
    binding = [candidate.get(key) for key in
               ("run_id", "document_version", "source_index_hash", "ontology_release_id", "ontology_version", "profile_hash")]
    if not all(binding) or not anchors:
        return None
    if any(not a.get("anchor_valid") or type(a.get("start")) is not int or type(a.get("end")) is not int
           or a["start"] >= a["end"] or not a.get("quote") for a in anchors):
        return None
    # Aliases already bound to an ontology ID share the same canonical relation.
    # Keep the original expression, all qualifiers and source spans in the key
    # so wording changes, negation and conflicting evidence get their own review.
    fields = (triple.get("head"), surface_relation(triple), triple.get("tail"))
    if not all(isinstance(value, str) and value.strip() for value in fields):
        return None
    signatures = (canonical_name(fields[0]), triple.get("relation_id") or canonical_name(fields[1]),
                  canonical_name(fields[2]))
    evidence = sorted((a["start"], a["end"], a["quote"]) for a in anchors)
    normalized_fields = tuple(" ".join(unicodedata.normalize("NFKC", value).split()) for value in fields)
    expression = {key: value for key, value in triple.items() if key not in {"head", "surface_relation", "tail"}}
    if normalizer is not None:
        signatures = (normalize_entity(fields[0]), normalizer.normalize_relation(fields[1])[0],
                      fields[2] if triple.get("tail_kind") == "literal" else normalize_entity(fields[2]))
        # Entity IDs are derived from the original spelling. Preserve types, literal
        # values, qualifiers and source anchors when grouping aliases.
        ignored = {"relation", "relation_id", "relation_label", "relation_semantic_hash",
                   "relation_mapping_source", "mapping_status", "head_entity_id", "tail_entity_id",
                   "normalized_relation", "normalization_source"}
        return sha256_json([binding, signatures, {k: v for k, v in expression.items() if k not in ignored}, evidence])
    return sha256_json([binding, signatures, normalized_fields, expression, evidence])


def partition(candidates, policy, *, normalizer=None):
    rejected, representatives, duplicates = [], [], defaultdict(list)
    seen = {}
    for candidate in candidates:
        issues = structural_issues(candidate, policy)
        if issues:
            rejected.append((candidate, issues))
            continue
        key = duplicate_key(candidate, normalizer) if policy.get("deduplicate_canonical") else None
        if key and key in seen:
            duplicates[seen[key]].append(candidate)
        else:
            representatives.append(candidate)
            if key:
                seen[key] = candidate["candidate_id"]
    return rejected, representatives, duplicates
