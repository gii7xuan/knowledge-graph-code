"""Small model inputs with full, locally retained source and ontology bindings."""
from copy import deepcopy
from evidence.verification import verify_evidence_bundle
from .evidence_selection import select
from .ontology_context import review_record


def checked_current_scope(candidate,document):
    chunk=(document.get('by_chunk_id') or {}).get(candidate.get('source_chunk_id')) or {}
    content=chunk.get('content') or ''
    if not isinstance(content,str) or not content or len(content)>4000:return {}
    return {'current_chunk':{'chunk_id':candidate.get('source_chunk_id'),
        'document_version':candidate['document_version'],'content':content,'complete':True}}


def parent_proposal(repository,candidate,task):
    parent=task['payload']['result']
    audit=repository.get_audit(candidate['candidate_id'],task['parent_audit_id'])
    selected=next((p for p in audit['rounds'] if p['round_id']==(parent.get('selected_round_id') or parent.get('final_round_id'))
        and (not parent.get('selected_proposal_digest') or p['proposal_digest']==parent['selected_proposal_digest'])),None)
    if selected and selected['evidence_bundle']['evidence_hash']!=parent['evidence_bundle']['evidence_hash']:
        raise ValueError('automatic revision source differs from its selected parent proposal')
    return selected,audit


def draft_context(repository,candidate,task,document,*,source_only=False):
    parent=task['payload']['result']
    material=set(parent.get('consensus',{}).get('counter_evidence_ids',[]))
    material.update(parent.get('consensus',{}).get('supporting_evidence_ids',[]))
    bundle=select(candidate,document,verify_evidence_bundle(parent['evidence_bundle'],document,candidate),
        protected_ids=material,initial=False)
    if bundle.get('selection_error') or not bundle.get('items'):
        raise ValueError('automatic revision needs a complete bounded packet of verified material evidence')
    chunk=(document.get('by_chunk_id') or {}).get(candidate.get('source_chunk_id')) or {}
    content=chunk.get('content') or ''
    checked=checked_current_scope(candidate,document)
    payload={'candidate':{k:deepcopy(candidate[k]) for k in ('candidate_id','revision','triple','contract_version') if k in candidate},
        'evidence_bundle':{'items':[{'evidence_id':e['evidence_id'],'section':e.get('section_title') or e.get('section_id'),
            'quote':e['quote']} for e in bundle['items']]},
        'checked_source_scopes':checked,
        'source_scope_coverage':{'current_chunk_complete':'current_chunk' in checked,
            'full_chunk_chars':len(content),'max_full_chunk_chars':4000,
            'partial_context_does_not_establish_not_stated':True},
        'repair_targets':deepcopy(parent.get('repair_targets',[])),
        'issues':[{k:i[k] for k in ('code','description','target','dimensions') if k in i}
                  for i in parent.get('issue_history',[]) if i.get('status','open')!='resolved']}
    proposal,_=parent_proposal(repository,candidate,task)
    if source_only:
        from .revision_patch import source_expression
        payload['candidate']['triple']=source_expression(candidate['triple'])
        payload['source_only']=True
        return bundle,checked,payload,proposal
    context=(proposal or {}).get('ontology_context') or {}
    if context:
        payload['ontology_context']={k:[review_record(r,lean=True) for r in context.get(k,[])] for k in ('properties','classes')}
        payload['ontology_context']['absence_from_subset']='not_proof_of_gap'
    preflight=(proposal or {}).get('mapping_preflight') or parent.get('mapping_preflight') or {}
    if preflight:
        assigned=candidate['triple'].get('relation_id')
        rows=deepcopy(preflight.get('relation_candidates',[]))
        rows.sort(key=lambda r:r.get('id')!=assigned)
        payload['mapping_preflight']={'formal_mapping':deepcopy(preflight.get('formal_mapping')),
            'relation_candidates':[{k:r[k] for k in ('id','label','kind','definition','domain','range','missing_information') if k in r} for r in rows[:3]],
            'blocking_information':deepcopy(preflight.get('blocking_information',[]))}
    return bundle,checked,payload,proposal
