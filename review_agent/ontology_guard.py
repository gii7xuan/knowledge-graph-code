"""Frozen ontology loading and deterministic constraint checks."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

from ontologyBuild.ontology_adapter import (
    class_reference_index,
    iter_classes,
    iter_datatype_properties,
    iter_object_properties,
    normalize_name,
    resolve_class_ref,
)


@dataclass(frozen=True)
class OntologySnapshot:
    ontology: Dict[str, Any]
    ontology_version: str
    source_path: Optional[str] = None
    constraint_semantics: str = "allowed_any"


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def load_snapshot(path_or_data: Any, expected_version: Optional[str] = None) -> OntologySnapshot:
    source_path = None
    if isinstance(path_or_data, (str, Path)):
        path = Path(path_or_data)
        source_path = str(path)
        ontology = json.loads(path.read_text(encoding="utf-8"))
    elif isinstance(path_or_data, Mapping):
        ontology = dict(path_or_data)
    else:
        raise TypeError("ontology snapshot must be a path or mapping")
    version = hashlib.sha256(_canonical_bytes(ontology)).hexdigest()
    if expected_version and version != expected_version:
        raise ValueError("ontology snapshot hash mismatch")
    semantics = (ontology.get("application_profile") or {}).get("constraint_semantics", "allowed_any")
    return OntologySnapshot(ontology, version, source_path, semantics)


def validate_ontology(ontology: Mapping[str, Any]) -> Dict[str, Any]:
    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    class_ids: Set[str] = set()
    aliases: Dict[str, str] = {}
    parent_edges: Dict[str, Set[str]] = {}
    for item in iter_classes(dict(ontology)):
        class_id = str(item.get("id") or "").strip()
        if not class_id:
            errors.append({"code": "CLASS_ID_MISSING"})
            continue
        if class_id in class_ids:
            errors.append({"code": "DUPLICATE_CLASS_ID", "id": class_id})
        class_ids.add(class_id)
        for value in [class_id, item.get("label"), item.get("name"), *(item.get("aliases") or [])]:
            if not value:
                continue
            key = normalize_name(value)
            if key in aliases and aliases[key] != class_id:
                errors.append({"code": "CLASS_ALIAS_CONFLICT", "alias": str(value), "ids": [aliases[key], class_id]})
            aliases[key] = class_id
        parents = item.get("parents") or ([item.get("parent")] if item.get("parent") else [])
        parent_edges[class_id] = {str(value) for value in parents if value}
        if item.get("parent") and item.get("parents") and item["parent"] not in item["parents"]:
            errors.append({"code": "PARENT_DISPLAY_MISMATCH", "class_id": class_id})

    ref_index = class_reference_index(dict(ontology))
    for item in iter_classes(dict(ontology)):
        for child in item.get("subclasses") or []:
            resolved = ref_index.get(normalize_name(child))
            if not resolved:
                warnings.append({"code": "UNDECLARED_SUBCLASS", "class_id": item["id"], "reference": child})
            elif item["id"] not in parent_edges.get(resolved, set()):
                parent_edges.setdefault(resolved, set()).add(item["id"])
    relation_ids: Set[str] = set()
    for kind, iterator in (
        ("object_property", iter_object_properties(dict(ontology))),
        ("datatype_property", iter_datatype_properties(dict(ontology))),
    ):
        for relation in iterator:
            relation_id = str(relation.get("id") or "").strip()
            if not relation_id:
                errors.append({"code": "RELATION_ID_MISSING", "kind": kind})
                continue
            if relation_id in relation_ids:
                errors.append({"code": "PROPERTY_KIND_CONFLICT", "id": relation_id})
            relation_ids.add(relation_id)
            for field in ("domain", "range"):
                if kind == "datatype_property" and field == "range":
                    continue  # Datatype ranges are not class references.
                for value in relation.get(field) or []:
                    if normalize_name(value) not in ref_index:
                        errors.append({
                            "code": "DANGLING_CLASS_REFERENCE", "relation_id": relation_id,
                            "field": field, "value": value,
                        })

    normalized_parents = {
        child: {ref_index.get(normalize_name(parent), parent) for parent in parents}
        for child, parents in parent_edges.items()
    }
    for child, parents in normalized_parents.items():
        for parent in parents:
            if parent not in class_ids:
                errors.append({"code": "DANGLING_PARENT_REFERENCE", "class_id": child, "parent": parent})
    visiting: Set[str] = set()
    visited: Set[str] = set()
    def visit(node: str) -> None:
        if node in visiting:
            errors.append({"code": "CLASS_HIERARCHY_CYCLE", "class_id": node})
            return
        if node in visited:
            return
        visiting.add(node)
        for parent in normalized_parents.get(node, set()):
            if parent in class_ids:
                visit(parent)
        visiting.remove(node)
        visited.add(node)
    for class_id in class_ids:
        visit(class_id)
    return {"valid": not errors, "errors": errors, "warnings": warnings,
            "class_count": len(class_ids), "relation_count": len(relation_ids)}


class OntologyGuard:
    def __init__(self, snapshot: OntologySnapshot):
        self.snapshot = snapshot
        self.ontology = snapshot.ontology
        self.class_index = class_reference_index(self.ontology)
        self.classes = {str(item.get("id")): item for item in iter_classes(self.ontology)}
        self.relations: Dict[str, Dict[str, Any]] = {}
        self.alias_to_relation: Dict[str, str] = {}
        alias_targets: Dict[str, Set[str]] = {}
        for kind, iterator in (
            ("object_property", iter_object_properties(self.ontology)),
            ("datatype_property", iter_datatype_properties(self.ontology)),
        ):
            for item in iterator:
                relation = dict(item)
                relation["kind"] = kind
                relation_id = str(relation.get("id") or "")
                self.relations[relation_id] = relation
                for value in [relation_id, relation.get("label"), relation.get("name"), *(relation.get("aliases") or [])]:
                    if value:
                        alias_targets.setdefault(normalize_name(value), set()).add(relation_id)
        self.alias_to_relation = {alias: next(iter(ids)) for alias, ids in alias_targets.items() if len(ids) == 1}
        self.parents: Dict[str, Set[str]] = {}
        for item in self.classes.values():
            values = item.get("parents") or ([item.get("parent")] if item.get("parent") else [])
            self.parents[str(item["id"])] = {
                self.class_index.get(normalize_name(value), str(value)) for value in values if value
            }
        for item in self.classes.values():
            for child in item.get("subclasses") or []:
                resolved = self.class_index.get(normalize_name(child))
                if resolved:
                    self.parents.setdefault(resolved, set()).add(item["id"])

    def lookup_relation(self, value: Any) -> Dict[str, Any]:
        from schema.relation_registry import RelationRegistry
        if not hasattr(self, "registry"):
            self.registry = RelationRegistry(self.ontology)
        return self.registry.resolve(value)

    def resolve_relation(self, value: Any) -> Optional[str]:
        return self.lookup_relation(value)["relation_id"]

    def is_subclass_or_same(self, class_ref: Any, allowed_ref: Any) -> Optional[bool]:
        class_id = self.class_index.get(normalize_name(class_ref))
        allowed_id = self.class_index.get(normalize_name(allowed_ref))
        if not class_id or not allowed_id:
            return None
        stack = [class_id]
        seen: Set[str] = set()
        while stack:
            current = stack.pop()
            if current == allowed_id:
                return True
            if current in seen:
                continue
            seen.add(current)
            stack.extend(self.parents.get(current, ()))
        return False

    def _endpoint_status(self, actual: Any, allowed: Iterable[Any], semantics: str = "any") -> str:
        allowed = list(allowed or [])
        if not allowed or not actual or str(actual) in {"Unknown", "unknown"}:
            return "unknown"
        checks = [self.is_subclass_or_same(actual, value) for value in allowed]
        if semantics == "all":
            if any(value is False for value in checks):
                return "fail"
            return "unknown" if any(value is None for value in checks) else "pass"
        if any(value is True for value in checks):
            return "pass"
        if any(value is None for value in checks):
            return "unknown"
        return "fail"

    def hierarchy_path(self, actual, allowed):
        start = self.class_index.get(normalize_name(actual)); target = self.class_index.get(normalize_name(allowed))
        queue = [[start]] if start and target else []
        seen = set()
        while queue:
            path = queue.pop(0)
            if path[-1]==target: return path
            if path[-1] in seen: continue
            seen.add(path[-1]); queue.extend(path+[p] for p in sorted(self.parents.get(path[-1],[])))
        return []

    @staticmethod
    def _datatype_status(triple, relation):
        from schema.datatypes import canonical_datatype
        expected = relation.get("datatypes") or ([relation["datatype"]] if relation.get("datatype") else [])
        if len(expected) != 1:
            return "unknown"
        xsd = "http://www.w3.org/2001/XMLSchema#"
        wanted = canonical_datatype(expected[0])
        actual = canonical_datatype(triple.get("datatype"))
        if not actual:
            return "unknown"
        if actual != wanted:
            return "fail"
        value = triple.get("value", triple.get("tail"))
        if value is None:
            return "unknown"
        text = str(value)
        kind = wanted.removeprefix(xsd)
        try:
            if kind in {"integer", "int", "long", "short", "byte", "nonNegativeInteger", "positiveInteger"}:
                if not re.fullmatch(r"[+-]?[0-9]+", text):
                    return "fail"
                number = int(text)
                bounds = {"byte": (-128, 127), "short": (-32768, 32767),
                          "int": (-2**31, 2**31-1), "long": (-2**63, 2**63-1)}
                if kind in bounds and not bounds[kind][0] <= number <= bounds[kind][1]:
                    return "fail"
                if (kind == "nonNegativeInteger" and number < 0) or (kind == "positiveInteger" and number <= 0):
                    return "fail"
            elif kind == "decimal":
                if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", text) or not Decimal(text).is_finite():
                    return "fail"
            elif kind in {"float", "double"}:
                if not math.isfinite(float(text)):
                    return "fail"
            elif kind == "boolean":
                if not isinstance(value, bool) and text not in {"true", "false", "1", "0"}:
                    return "fail"
            elif kind == "date":
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
                    return "fail"
                date.fromisoformat(text)
            elif kind == "dateTime":
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?", text):
                    return "fail"
                datetime.fromisoformat(text.replace("Z", "+00:00"))
            elif kind in {"string", "anyURI"}:
                if not isinstance(value, str):
                    return "fail"
            elif wanted == "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString":
                if not isinstance(value, str) or not triple.get("language"):
                    return "fail"
            else:
                return "unknown"
        except (ValueError, TypeError, InvalidOperation, OverflowError):
            return "fail"
        return "pass"

    def check(self, candidate: Mapping[str, Any]) -> Dict[str, Any]:
        triple = candidate.get("triple") if isinstance(candidate.get("triple"), Mapping) else candidate
        requested_relation_id = triple.get("relation_id")
        surface = triple.get("surface_relation") or triple.get("relation")
        require_definition = getattr(self, 'require_relation_definition', False)
        recalled = self.lookup_relation(surface or requested_relation_id or '') if requested_relation_id not in self.relations else {}
        if getattr(self,'require_explicit_mapping',False) and recalled:
            return {'status':'unknown','relation_known':bool(recalled.get('relation_id') or recalled.get('matched_ids')),
                'relation_id':None,'mapping_status':'ambiguous' if recalled['status']=='ambiguous' else 'unassigned',
                'mapping_candidates':sorted(set(recalled.get('matched_ids',[]))|({recalled['relation_id']} if recalled.get('relation_id') else set())),
                'reason_codes':['FORMAL_MAPPING_UNASSIGNED'],'domain_status':'unknown','range_status':'unknown',
                'type_unknown':True,'hard_failure':False,'ontology_version':self.snapshot.ontology_version}
        relation_id = recalled.get('relation_id') if recalled else requested_relation_id
        if not relation_id:
            ambiguous = recalled['status'] == 'ambiguous'
            relation_value = surface or requested_relation_id
            elements = [{"kind": "relation", "value": relation_value}] if relation_value else []
            elements.extend({'kind': field, 'value': value} for field in ('head_type', 'tail_type')
                if (value := triple.get(field) or candidate.get(field)) and str(value).lower() != 'unknown'
                and normalize_name(value) not in self.class_index
                and not (field == 'tail_type' and triple.get('tail_kind') == 'literal'))
            profile_blocked = bool((self.ontology.get('application_profile') or {}).get('auto_review_blocked'))
            status = "unknown" if ambiguous or profile_blocked or not relation_value else "unmapped"
            reasons = ["RELATION_MAPPING_AMBIGUOUS" if ambiguous else "SCHEMA_GAP"]
            if profile_blocked:
                reasons.append("UNSUPPORTED_APPLICATION_PROFILE")
            return {
                "status": status,
                "mapping_status": "ambiguous" if ambiguous else "unmapped" if status == "unmapped" else "unassigned",
                "unmapped_elements": elements if status == "unmapped" else [],
                "mapping_candidates": recalled.get('matched_ids', []),
                "relation_known": False, "relation_id": None,
                "domain_status": "unknown", "range_status": "unknown", "type_unknown": True,
                "mapping_ambiguous": ambiguous, "hard_failure": False,
                "reason_codes": reasons,
                "constraint_semantics": self.snapshot.constraint_semantics,
            }
        relation = self.relations[relation_id]
        head_type = triple.get("head_type") or candidate.get("head_type")
        tail_type = triple.get("tail_type") or candidate.get("tail_type")
        domain_status = self._endpoint_status(head_type, relation.get("domain") or [],
                                              relation.get("domain_semantics", "all" if self.snapshot.constraint_semantics == "required_all" else "any"))
        range_status = (self._datatype_status(triple, relation) if relation["kind"] == "datatype_property"
                        else self._endpoint_status(tail_type, relation.get("range") or [],
                                                   relation.get("range_semantics", "all" if self.snapshot.constraint_semantics == "required_all" else "any")))
        tail_kind = str(triple.get("tail_kind") or "entity")
        kind_failure = (
            relation.get("kind") == "datatype_property" and tail_kind != "literal"
        ) or (
            relation.get("kind") == "object_property" and tail_kind != "entity"
        )
        reason_codes: List[str] = []
        if domain_status == "fail":
            reason_codes.append("DOMAIN_CONSTRAINT_FAILED")
        if range_status == "fail":
            reason_codes.append("DATATYPE_CONSTRAINT_FAILED" if relation["kind"] == "datatype_property"
                                else "RANGE_CONSTRAINT_FAILED")
        if kind_failure:
            reason_codes.append("PROPERTY_KIND_MISMATCH")
        type_unknown = domain_status == "unknown" or range_status == "unknown"
        if type_unknown:
            reason_codes.append("ENTITY_TYPE_UNKNOWN")
        hard_failure = kind_failure or "fail" in {domain_status, range_status}
        status = "fail" if hard_failure else ("unknown" if type_unknown else "pass")
        unmapped = [{"kind": side, "value": value} for side, value in
                    (("head_type", head_type), ("tail_type", tail_type))
                    if value and str(value).lower() != "unknown"
                    and normalize_name(value) not in self.class_index
                    and not (side == "tail_type" and relation["kind"] == "datatype_property")]
        if getattr(self, 'batch_alignment', False) and unmapped and not hard_failure:
            status = 'unmapped'
        structural_status = status
        definition_missing = not (relation.get('definition') or relation.get('description') or relation.get('definitions'))
        if definition_missing:
            if require_definition:
                reason_codes.append('RELATION_DEFINITION_UNAVAILABLE')
                if status != 'fail':
                    status = 'unknown'
            else:
                reason_codes.append('RELATION_DEFINITION_MISSING_WARNING')
        profile = self.ontology.get("application_profile") or {}
        if (profile.get("auto_review_blocked") or relation.get("auto_review_blocked")
                or relation_id in profile.get("blocked_relation_ids", [])):
            reason_codes.append("UNSUPPORTED_APPLICATION_PROFILE")
            if status != "fail":
                status = "unknown"
        return {
            "status": status, "relation_known": True, "relation_id": relation_id,
            'unmapped_elements': unmapped,
            'structural_status': structural_status, 'definition_available': not definition_missing,
            'require_relation_definition': require_definition,
            'mapping_status':'constraint_conflict' if hard_failure else 'unmapped' if status=='unmapped' else 'matched' if (requested_relation_id==relation_id or getattr(self,'batch_alignment',False))
                and not (require_definition and status!='pass') else 'unassigned',
            'requested_head_type':head_type,'requested_tail_type':tail_type,
            'allowed_domain':relation.get('domain',[]),'allowed_range':relation.get('range',[]),
            'hierarchy_paths':{'head':{str(x):self.hierarchy_path(head_type,x) for x in relation.get('domain',[])},
                'tail':{str(x):self.hierarchy_path(tail_type,x) for x in relation.get('range',[])} if relation['kind']=='object_property' else {}},
            "relation": relation, "domain_status": domain_status, "range_status": range_status,
            "type_unknown": type_unknown, "mapping_ambiguous": False,
            "hard_failure": hard_failure, "reason_codes": reason_codes,
            "constraint_semantics": self.snapshot.constraint_semantics,
            "ontology_version": self.snapshot.ontology_version,
        }


def disabled_check():
    return {"status": "pass", "mode": "disabled", "relation_known": True}
