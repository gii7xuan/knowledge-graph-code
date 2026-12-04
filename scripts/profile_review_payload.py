"""Measure frozen review request sizes offline, without audits or model calls."""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import socket
import sys
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def wire_size(proposal,voter):
    from review_agent.compact_review import PROMPT_VERSION
    from review_agent.validator_contracts import prompt_for
    from review_agent.validators import validator_payload
    payload=validator_payload(proposal,voter)
    from review_agent.input_delivery import enabled as input_enabled,project
    if input_enabled(proposal):payload=project(payload,proposal['review_input_policy'])
    system=prompt_for(proposal)
    suffix=payload.get('output_instruction','')
    compact=proposal['prompt_version']==PROMPT_VERSION
    if compact:system,suffix=system.split('\nFINAL_RESPONSE_INSTRUCTION\n',1)
    encoded=json.dumps(payload,ensure_ascii=False,**({'separators':(',',':')} if compact else {}))
    content=system+encoded+suffix.strip()
    from review_agent.input_delivery import unpack
    expanded=unpack(payload)
    return {'system_chars':len(system),'payload_chars':len(encoded),'suffix_chars':len(suffix.strip()),
            'expanded_field_chars':{k:len(json.dumps(v,ensure_ascii=False,separators=(',',':'))) for k,v in expanded.items()},
            'total_message_chars':len(content),'total_message_utf8_bytes':len(content.encode())}


def profile(config,candidate_ids):
    from review_agent.compact_review import compact_schema,prompt
    from document.hierarchy_index import load_document_index
    from evidence.hierarchical_retriever import retrieve_initial
    from evidence.verification import verify_evidence_bundle
    from evidence.units import enrich_bundle
    from review_agent.cli import _configured_validators
    from review_agent.contracts import proposal_digest
    from review_agent.ontology_guard import OntologyGuard,load_snapshot
    from review_agent.orchestrator import ReviewOrchestrator,bounded_evidence_bundle
    from review_agent.repository import ReviewRepository
    from review_agent import response_contract_v8 as legacy
    from review_agent.mapping_preflight import model_view
    repository=ReviewRepository(ROOT/config.get('database_path','runs/v3/review.sqlite3'))
    voters=_configured_validators(config)  # Lazy clients; no network I/O.
    rows=[];documents={};guards={}
    budget=config.get('budget') or {}
    max_items=int(budget.get('max_evidence_items',12));max_chars=int(budget.get('max_evidence_chars',12000))
    for candidate_id in candidate_ids:
        candidate=repository.get_candidate(candidate_id)
        manifest=repository.get_run(candidate['run_id'])
        if candidate['run_id'] not in documents:
            documents[candidate['run_id']]=load_document_index(manifest['document_path'],manifest.get('source_index_hash'),
                require_verified=manifest.get('candidate_contract_version')=='extraction_candidate_v4')
        document=documents[candidate['run_id']]
        path=candidate.get('ontology_path') or manifest['ontology_path']
        if path not in guards:
            guards[path]=OntologyGuard(load_snapshot(path,candidate.get('ontology_version') or manifest.get('ontology_hash')))
        guard=guards[path]
        owner=ReviewOrchestrator(repository,guard,voters,config=config)
        bundle=bounded_evidence_bundle(verify_evidence_bundle(retrieve_initial(dict(candidate),dict(document),
            max_items=min(6,max_items)),document,candidate),max_items=max_items,max_chars=max_chars)
        expanded=enrich_bundle(bundle,document,candidate)
        expanded['items'].sort(key=lambda item:item.get('substantive') is False)
        bundle=bounded_evidence_bundle(expanded,max_items=max_items,max_chars=max_chars)
        from review_agent.evidence_selection import policy_for as evidence_policy_for,initial as select_initial
        if evidence_policy_for(config):bundle=select_initial(candidate,document)
        try:
            current=owner._proposal('offline_size_profile',candidate,guard.check(candidate),bundle,1,{})
            old=deepcopy(current)
            old.update(prompt_version=legacy.PROMPT_VERSION,prompt_hash=legacy.PROMPT_HASH)
            old['proposal_digest']=proposal_digest(old)
            before=wire_size(old,voters[0]);after=wire_size(current,voters[0])
            rows.append({'candidate_id':candidate_id,'evidence_items':len(bundle['items']),
                'before':before,'after':after,
                'ontology_context':{'version':current['ontology_context_policy_version'],
                    'properties':len(current['ontology_context']['properties']),
                    'classes':len(current['ontology_context']['classes']),
                    'context_chars':len(json.dumps(current['ontology_context'],ensure_ascii=False)),
                    'preflight_chars':len(json.dumps(model_view(current['mapping_preflight']),ensure_ascii=False))
                        if 'mapping_preflight' in current else 0,
                    'optional_char_budget':current['ontology_context']['retrieval'].get('optional_char_budget')},
                'selection_error':bundle.get('selection_error'),
                'evidence_quote_chars':sum(len(e['quote']) for e in bundle['items']),
                'message_char_reduction_percent':round(100*(1-after['total_message_chars']/before['total_message_chars']),2)})
        except ValueError as exc:
            rows.append({'candidate_id':candidate_id,'profile_error':str(exc),
                         **({'budget_details':exc.budget_details} if hasattr(exc,'budget_details') else {})})
    return {'offline_only':True,'model_calls':0,'audits_created':0,
        'prompt_version':config.get('validator_prompt_version'),
        'prompt_sha256':hashlib.sha256(prompt().encode()).hexdigest(),
        'fixed_components':{'old_system_prompt_chars':len(legacy.SYSTEM_PROMPT),
            'new_versioned_prompt_chars':len(prompt()),
            'old_output_schema_chars':len(json.dumps(legacy.RESPONSE_SCHEMA,ensure_ascii=False)),
            'new_output_schema_chars':len(json.dumps(compact_schema(legacy.RESPONSE_SCHEMA),ensure_ascii=False)),
            'legacy_final_instruction_occurrences':3,'new_final_instruction_occurrences':1},
        'ontology_max_chars':config.get('ontology_context',{}).get('max_chars'),
        'request_pool':config.get('request_pool'),
        'measurement':'Message content characters/UTF-8 bytes, not provider tokens; excludes wire response_format schema and historical memory retrieval. Before/after compare legacy/compact prompts with the same selected context; context-packing success is measured separately.',
        'candidates':rows}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True)
    parser.add_argument('--candidates',required=True,help='JSON list of candidate IDs or objects containing candidate_id')
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    config=json.loads(Path(args.config).read_text(encoding='utf-8'))
    selected=json.loads(Path(args.candidates).read_text(encoding='utf-8'))
    ids=[value['candidate_id'] if isinstance(value,dict) else value for value in selected]
    with patch.object(socket.socket,'connect',side_effect=RuntimeError('offline profiling forbids network access')):
        result=profile(config,ids)
    Path(args.output).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=True))


if __name__=='__main__':main()
