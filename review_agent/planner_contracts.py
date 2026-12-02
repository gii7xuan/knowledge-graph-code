"""Planner actions are requests, never votes, observations or admission decisions."""

from .response_contract import CONTEXT_SCOPES
from pathlib import Path
import hashlib

PLANNER_CONTRACT_VERSION = "planner_action_v4"
PLANNER_PROMPT_VERSION = "triple_planner_v4"
AGENT_STRATEGY_VERSION = "bounded_react_v4"
PURPOSES = ("check_qualifiers", "find_counterevidence", "find_definition", "resolve_reference", "check_support")
TOOL_SCHEMAS = {
    "inspect_context": {"evidence_id": "current evidence ID", "before": "integer 0..5", "after": "integer 0..5"},
    "search_evidence": {"scope": list(CONTEXT_SCOPES), "query": "nonempty string <=600", "purpose": list(PURPOSES), "limit": "integer 1..6"},
    "inspect_ontology": {"relation_id": "string <=200 or null", "endpoint_types": "optional object with head/tail string or null", "issue": "string <=400",
                         "surface_relation": "optional string <=400", "query": "optional string <=600"},
    "lookup_review_memory": {"relation_id": "string <=200", "issue_type": "string <=200", "limit": "integer 1..3"},
    "run_validation": {},
    'recover_validation':{},
    'review_revision':{'draft_id':'current proposed draft ID'},
    'apply_reviewed_revision':{'draft_id':'current approved draft ID','draft_hash':'exact approved draft hash'},
    "propose_revision": {"changes": "nonempty object containing triple fields only", "evidence_ids": "current evidence IDs", "reason": "string <=400",
        'field_evidence':'per-changed-field evidence','reviewed_scopes':'optional per-field checked source scope','field_notes':'per-changed-field source interpretation',
        'preview_id':'optional server-computed revision preview ID'},
    "finish_review": {"stop_reason": "nonempty string <=200", "unresolved_issues": "array of strings <=400, max 10", "evidence_ids": "current evidence IDs"},
    "request_ontology_extension": {"change_kind": "add_class/add_object_property/add_data_property/add_alias/revise_definition/revise_constraint/merge_terms",
                                   "description": "nonempty string <=800", "proposed_changes": "bounded draft object", "evidence_ids": "current evidence IDs"},
    "get_ontology_extension_status": {"extension_id": "subscribed task ID"},
}
DISPUTE_TOOLS={'review_dispute':{'dispute_id':'exact open dispute ID'}}
RESOLUTION_TOOLS={
    'prepare_revision':{'changes':'source-grounded proposed triple edits, before field grounding'},
    'propose_mapping':{'relation_id':'retrieved formal ID','head_type':'source-grounded class ID','tail_type':'class ID or null',
        'identity_evidence':'per-entity source IDs','type_evidence':'per-entity source justification',
        'competing_relations':'explicit competing relation exclusions','evidence_ids':'source IDs','reason':'mapping reason'},
    'propose_split_revision':{'children':'2..4 independently reviewable child changes and evidence','reason':'split reason'},
    'review_split_revision':{'group_id':'current proposed split group'},
    'apply_reviewed_split':{'group_id':'current independently approved split group'},
    'review_semantic_contract':{'voter_id':'one completed invalid original seat'},
    'assess_ontology_coverage':{'exclusions':'optional recalled relation IDs with source-grounded exclusion hypotheses; unseen properties are checked by the backend','search_queries':'queries used for ontology search'},
}
SYSTEM_PROMPT = (Path(__file__).resolve().parents[1] / "prompts" / "triple_planner_v4.txt").read_text(encoding="utf-8")
PLANNER_PROMPT_HASH = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()


class ActionError(ValueError):
    pass


class PolicyRejection(ActionError):
    def __init__(self, message, obligations):
        super().__init__(message)
        self.feedback={'code':'funded_recovery_remaining','error':message,
            'legal_actions':[{'action':o['legal_next_tool'],'target_issue':o['obligation_id'],
                'arguments':o['arguments'],'ready':o['ready'],'required_budget':o['required_budget']}
                for o in obligations]}


def _text(value, maximum, *, nonempty=False):
    return isinstance(value, str) and len(value) <= maximum and (not nonempty or bool(value.strip()))


def validate_action(value):
    if not isinstance(value, dict) or set(value) != {"action", "arguments", "target_issue", "rationale_summary"}:
        raise ActionError("expected exactly action, arguments, target_issue, rationale_summary")
    name, args = value["action"], value["arguments"]
    shapes={**TOOL_SCHEMAS,**DISPUTE_TOOLS,**RESOLUTION_TOOLS}
    if not isinstance(name, str) or name not in shapes or not isinstance(args, dict):
        raise ActionError("unknown tool or invalid arguments object")
    if not _text(value["target_issue"], 400) or not _text(value["rationale_summary"], 600):
        raise ActionError("issue/rationale must be bounded strings")
    if name in RESOLUTION_TOOLS:
        from .schema_validation import schema_errors
        errors=schema_errors(args,argument_schemas(True,True)[name])
        if errors:raise ActionError('; '.join(errors))
        if name=='propose_split_revision':
            for child in args['children']:
                validate_action({'action':'propose_revision','arguments':{**child,'reason':args['reason']},
                    'target_issue':value['target_issue'],'rationale_summary':value['rationale_summary']})
        return value
    optional=({'endpoint_types','surface_relation','query'} if name=='inspect_ontology' else
              {'field_evidence','reviewed_scopes','field_notes','preview_id'} if name=='propose_revision' else set())
    required = set(shapes[name]) - optional
    if not required <= set(args) or set(args) - set(shapes[name]):
        raise ActionError("missing or forbidden tool arguments")
    for key, item in args.items():
        if key in {'field_evidence','reviewed_scopes','field_notes'}:
            from .schema_validation import schema_errors
            errors=schema_errors(item,argument_schemas(False,True)[name]['properties'][key])
            if errors:raise ActionError('; '.join(errors))
            continue
        if name == "inspect_ontology" and key == "relation_id" and item is None:
            continue
        if key == "change_kind":
            if item not in {"add_class", "add_object_property", "add_data_property", "add_alias", "revise_definition", "revise_constraint", "merge_terms"}:
                raise ActionError("invalid ontology change kind")
        elif key == "proposed_changes":
            import json
            if not isinstance(item, dict) or not item or len(json.dumps(item, ensure_ascii=False)) > 6000:
                raise ActionError("invalid bounded ontology draft")
        elif key in {"before", "after", "limit"}:
            low, high = (0, 5) if key != "limit" else (1, 3 if name == "lookup_review_memory" else 6)
            if type(item) is not int or not low <= item <= high:
                raise ActionError(f"{key} outside allowed integer range")
        elif key == "scope":
            if not isinstance(item, str) or item not in CONTEXT_SCOPES:
                raise ActionError("unsupported evidence scope")
        elif key == "purpose":
            if not isinstance(item, str) or item not in PURPOSES:
                raise ActionError("unsupported search purpose")
        elif key in {"evidence_ids", "unresolved_issues"}:
            maximum = 10 if key == "unresolved_issues" else 24
            if not isinstance(item, list) or len(item) > maximum or any(not _text(x, 400, nonempty=True) for x in item):
                raise ActionError("invalid bounded string array")
        elif key == "endpoint_types":
            if not isinstance(item, dict) or set(item) - {"head", "tail"} or any(v is not None and not _text(v, 200) for v in item.values()):
                raise ActionError("invalid endpoint types")
        elif key == "changes":
            from .repository import EDITABLE_TRIPLE_FIELDS
            if not isinstance(item, dict) or not item or set(item) - EDITABLE_TRIPLE_FIELDS:
                raise ActionError("revision changes must be triple fields only")
            import json
            if len(json.dumps(item, ensure_ascii=False)) > 3000:
                raise ActionError("revision draft too large")
            for field, content in item.items():
                if field in {"qualifiers", "qualifier_status"}:
                    if not isinstance(content, dict) or set(content) - {"polarity", "condition", "time_scope", "applicability", "modality", "quantifier"}:
                        raise ActionError("invalid qualifiers")
                    if any(v is not None and not _text(v, 600) for v in content.values()):
                        raise ActionError("qualifiers must be bounded strings")
                    from extract_triplets.candidate_contract import STATUS_VALUES, MODALITIES
                    if field=='qualifier_status' and any(v not in STATUS_VALUES for v in content.values()):
                        raise ActionError('invalid qualifier status enum')
                    if field=='qualifiers' and ('polarity' in content and content['polarity'] not in {'positive','negative','unknown'} or
                        'modality' in content and content['modality'] is not None and content['modality'] not in MODALITIES):
                        raise ActionError('invalid polarity/modality enum')
                elif field=='value':
                    import math
                    if not (content is None or isinstance(content,(str,bool,int,float))) or isinstance(content,float) and not math.isfinite(content):
                        raise ActionError('value must be a finite scalar')
                elif field=='semantic_context':
                    from extract_triplets.semantic_context import validate_context
                    if not isinstance(content,dict) or set(content)-{'entity_mentions','relation_meaning','qualifier_attachments','knowledge_scope'}:
                        raise ActionError('semantic context may change meaning fields only; source provenance is server-owned')
                    try:validate_context(content)
                    except ValueError as exc:raise ActionError(str(exc)) from exc
                elif content is not None and not _text(content, 600):
                    raise ActionError("revision fields must be bounded strings")
        elif not _text(item, 800 if key == "description" else 600 if key == "query" else 400,
                       nonempty=key in {"query", "evidence_id", "stop_reason", "reason", "description", "extension_id"}):
            raise ActionError(f"invalid {key}")
    return value


def argument_schemas(include_disputes=False,include_resolution=False):
    """The model sees the same required/optional fields enforced by validate_action."""
    def text(limit=400,nullable=False,nonempty=False):
        return {"type":["string","null"] if nullable else "string","maxLength":limit,
                **({"minLength":1} if nonempty else {})}
    def array(limit): return {"type":"array","maxItems":limit,"items":text(nonempty=True)}
    def obj(properties,optional=()):
        return {"type":"object","properties":properties,"required":[k for k in properties if k not in optional],"additionalProperties":False}
    from .repository import EDITABLE_TRIPLE_FIELDS
    qualifiers=obj({k:text(600,nullable=True) for k in ("polarity","condition","time_scope","applicability","modality","quantifier")},
                   optional=("polarity","condition","time_scope","applicability","modality","quantifier"))
    changes=obj({k:qualifiers if k in {"qualifiers","qualifier_status"} else text(600,nullable=True) for k in sorted(EDITABLE_TRIPLE_FIELDS)},
                optional=EDITABLE_TRIPLE_FIELDS)
    changes["minProperties"]=1
    from extract_triplets.candidate_contract import STATUS_VALUES,MODALITIES,QUALIFIER_FIELDS
    changes['properties']['qualifier_status']=obj({k:{'enum':sorted(STATUS_VALUES)} for k in QUALIFIER_FIELDS},optional=QUALIFIER_FIELDS)
    changes['properties']['qualifiers']['properties']['polarity']={'enum':['positive','negative','unknown']}
    changes['properties']['qualifiers']['properties']['modality']={'enum':[None,*sorted(MODALITIES)]}
    changes['properties']['value']={'type':['string','number','boolean','null']}
    changes['properties']['tail_kind']={'enum':['entity','literal','event','proposition']}
    if include_resolution:
        from copy import deepcopy
        from extract_triplets.semantic_context import SCHEMA
        context=deepcopy(SCHEMA);context['required']=[]
        context['properties']['entity_mentions']['required']=[]
        for mention in context['properties']['entity_mentions']['properties'].values():mention['required']=[]
        context['properties']['relation_meaning']['required']=[]
        changes['properties']['semantic_context']=context
    schemas = {
        "inspect_context":obj({"evidence_id":text(nonempty=True),"before":{"type":"integer","minimum":0,"maximum":5},"after":{"type":"integer","minimum":0,"maximum":5}}),
        "search_evidence":obj({"scope":{"type":"string","enum":list(CONTEXT_SCOPES)},"query":text(600,nonempty=True),"purpose":{"type":"string","enum":list(PURPOSES)},"limit":{"type":"integer","minimum":1,"maximum":6}}),
        "inspect_ontology":obj({"relation_id":text(200,nullable=True),"issue":text(),"endpoint_types":obj({"head":text(200,nullable=True),"tail":text(200,nullable=True)},optional=("head","tail")),"surface_relation":text(),"query":text(600)},optional=("endpoint_types","surface_relation","query")),
        "lookup_review_memory":obj({"relation_id":text(200),"issue_type":text(200),"limit":{"type":"integer","minimum":1,"maximum":3}}),
        "run_validation":obj({}),
        'recover_validation':obj({}),
        'review_revision':obj({'draft_id':text(nonempty=True)}),
        'apply_reviewed_revision':obj({'draft_id':text(nonempty=True),'draft_hash':text(nonempty=True)}),
        "propose_revision":obj({"changes":changes,"evidence_ids":array(24),"reason":text(nonempty=True)}),
        "finish_review":obj({"stop_reason":text(200,nonempty=True),"unresolved_issues":array(10),"evidence_ids":array(24)}),
        "request_ontology_extension":obj({"change_kind":{"type":"string","enum":["add_class","add_object_property","add_data_property","add_alias","revise_definition","revise_constraint","merge_terms"]},"description":text(800,nonempty=True),"proposed_changes":{"type":"object","minProperties":1},"evidence_ids":array(24)}),
        "get_ontology_extension_status":obj({"extension_id":text(nonempty=True)}),
    }
    if include_disputes:schemas['review_dispute']=obj({'dispute_id':text(nonempty=True)})
    qualifier_fields=('polarity','condition','time_scope','applicability','modality','quantifier')
    field_evidence=obj({f:array(24) for f in qualifier_fields},optional=qualifier_fields)
    reviewed_scopes=obj({f:obj({'scope':{'enum':[*CONTEXT_SCOPES,'adjacent_sentence']},'evidence_ids':array(24)})
                         for f in qualifier_fields},optional=qualifier_fields)
    field_notes=obj({f:text(800,nonempty=True) for f in qualifier_fields},optional=qualifier_fields)
    if include_resolution:
        revision_fields=(*qualifier_fields,*(p+'.'+f for p in ('qualifiers','qualifier_status') for f in qualifier_fields),
                         *sorted(EDITABLE_TRIPLE_FIELDS-{'qualifiers','qualifier_status'}))
        schemas['propose_revision']=obj({**schemas['propose_revision']['properties'],
            'field_evidence':obj({f:array(24) for f in revision_fields},optional=revision_fields),
            'reviewed_scopes':reviewed_scopes,
            'field_notes':obj({f:text(800,nonempty=True) for f in revision_fields},optional=revision_fields),
            'preview_id':text(200)},
            optional=('field_evidence','reviewed_scopes','field_notes','preview_id'))
        source_ids=array(24);source_ids['minItems']=1
        justification=obj({'evidence_ids':source_ids,'basis':{'enum':['source']},'note':text(800,nonempty=True)})
        entity_ids=obj({'head':source_ids,'tail':source_ids},optional=('tail',))
        typing=obj({'head':justification,'tail':justification},optional=('tail',))
        exclusion=obj({'relation_id':text(200,nonempty=True),'evidence_ids':source_ids,'note':text(800,nonempty=True)})
        exclusions={'type':'array','maxItems':200,'items':exclusion}
        schemas.update({
            'prepare_revision':obj({'changes':changes}),
            'propose_mapping':obj({'relation_id':text(200,nonempty=True),'head_type':text(200,nonempty=True),
                'tail_type':text(200,nullable=True),'identity_evidence':entity_ids,'type_evidence':typing,
                'competing_relations':exclusions,'evidence_ids':source_ids,'reason':text(nonempty=True),
                'qualifier_changes':changes,'field_evidence':field_evidence,'reviewed_scopes':reviewed_scopes,'field_notes':field_notes},
                optional=('qualifier_changes','field_evidence','reviewed_scopes','field_notes')),
            'propose_split_revision':obj({'children':{'type':'array','minItems':2,'maxItems':4,
                'items':obj({'changes':changes,'evidence_ids':source_ids})},'reason':text(nonempty=True)}),
            'review_split_revision':obj({'group_id':text(nonempty=True)}),
            'apply_reviewed_split':obj({'group_id':text(nonempty=True)}),
            'review_semantic_contract':obj({'voter_id':text(nonempty=True)}),
            'assess_ontology_coverage':obj({'exclusions':exclusions,'search_queries':source_ids})})
    return schemas


def response_schema(tools):
    names=sorted(tools)
    return {"type":"object","additionalProperties":False,
        "required":["action","arguments","target_issue","rationale_summary"],
        "properties":{"action":{"type":"string","enum":names},"arguments":{"type":"object"},
            "target_issue":{"type":"string","maxLength":400},"rationale_summary":{"type":"string","maxLength":600}},
        "$defs":tools,
        "oneOf":[{"properties":{"action":{"const":name},"arguments":{"$ref":"#/$defs/"+name}}} for name in names]}
