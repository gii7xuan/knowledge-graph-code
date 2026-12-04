"""Bounded, exact source units. Never shorten text under an existing evidence ID."""
from copy import deepcopy
import re
from .contracts import sha256_json

VERSION='review_evidence_selection_v1'
POLICY={'version':VERSION,'initial_items':4,'initial_quote_chars':2400,'max_item_chars':400,
        'followup_items':5,'followup_quote_chars':3000,'retrieval_items':3,'retrieval_quote_chars':1600,
        'filter':'substantive_verified_units','splitting':'complete_prose_sentences_with_new_source_ids',
        'protected':'preserve_all_old_ids_or_stop','supplement':'explicit_evidence_insufficiency_only'}

def policy_for(config):
    value=config.get('review_evidence_selection')
    if value is None:return None
    if value!=VERSION:raise ValueError('unsupported evidence selection policy')
    if config.get('validator_contract_version') not in {'validator_response_v7','validator_response_v8'}:
        raise ValueError('bounded evidence selection requires semantic source-unit review')
    return deepcopy(POLICY)

def enabled(proposal):
    if 'evidence_selection_policy' not in proposal:return False
    policy=proposal['evidence_selection_policy']
    if policy!=POLICY or proposal.get('evidence_selection_policy_hash')!=sha256_json(policy):
        raise ValueError('frozen evidence selection policy mismatch')
    return True

def substantive(item):
    from evidence.units import can_support
    quote=item.get('quote') or ''
    # A chapter about file directories is not a table of contents merely because
    # its breadcrumb contains “目录”. Only reject the actual navigational text.
    if re.match(r'^\s*#{1,6}\s+',quote):return False
    if re.fullmatch(r'\s*(?:目录|Contents|Table of contents)\s*',quote,re.I):return False
    return can_support(item)

def _parts(item,index,maximum,candidate):
    if len(item['quote'])<=maximum:return [deepcopy(item)]
    if (index.get('schema_version')!='document_index_v3' or item.get('offset_basis')!='canonical_document'
            or item.get('bound_child_document_id')):
        return None
    from evidence.units import classify_quote
    if classify_quote(item['quote'])['block_type']!='paragraph':return None
    text=item['quote']
    ends=[m.end() for m in re.finditer(r'[。！？!?]+|\.(?=\s+[A-Z])|\n',text)]
    ends=sorted(set([*ends,len(text)]))
    spans=[];start=0;last=0
    for end in ends:
        if end-start>maximum:
            if last==start:return None
            spans.append((start,last));start=last
            if end-start>maximum:return None
        last=end
    if start<len(text):spans.append((start,len(text)))
    from evidence.hierarchical_retriever import document_sentence_evidence
    from evidence.verification import make_evidence_bundle,verify_evidence_bundle
    pieces=[]
    for left,right in spans:
        piece=document_sentence_evidence(index,{'document_start':item['start']+left,
            'document_end':item['start']+right,'text':text[left:right],
            'section_id':item['section_id'],'sentence_id':None},item.get('retrieval_level','local_sentence'))
        piece.update(classify_quote(piece['quote']),split_from_evidence_id=item['evidence_id'])
        pieces.append(piece)
    # The union is the ENTIRE original quote, including conditions and whitespace.
    if ''.join(p['quote'] for p in pieces)!=text:raise ValueError('source splitting changed the original quote')
    verified=verify_evidence_bundle(make_evidence_bundle(pieces,[]),index,candidate)
    if len(verified['items'])!=len(pieces):return None
    return verified['items']

def select(candidate,index,bundle,*,protected_ids=(),initial=False):
    from evidence.verification import make_evidence_bundle,verify_evidence_bundle
    from evidence.units import enrich_bundle
    checked=verify_evidence_bundle(bundle,index,candidate)
    expanded=enrich_bundle(checked,index,candidate)
    items=expanded['items'];by_id={e['evidence_id']:e for e in items}
    protected=set(protected_ids)
    anchors={e['evidence_id'] for e in candidate.get('evidence_items') or []}
    if not anchors:
        anchors={e['evidence_id'] for e in items if e.get('retrieval_level')=='local_sentence'
                 and e.get('match_status') in {'exact','normalized','retrieved'}}
    required=[];missing=[]
    for eid in sorted(protected|anchors):
        item=by_id.get(eid)
        if item is None:
            if eid in protected:missing.append(eid)
            continue
        if not substantive(item):
            if eid in protected:missing.append(eid);continue
            # A formula/code fragment needs its entire verified source block.
            covers=[e for e in items if substantive(e) and e.get('section_id')==item.get('section_id')
                    and e['start']<=item['start'] and e['end']>=item['end']]
            if not covers:continue
            item=min(covers,key=lambda e:len(e['quote']))
        parts=[deepcopy(item)] if eid in protected and len(item['quote'])<=POLICY['max_item_chars'] else (
            None if eid in protected else _parts(item,index,POLICY['max_item_chars'],candidate))
        if parts is None:missing.append(eid)
        else:required.extend(parts)
    required=make_evidence_bundle(required,[])['items']
    max_items=POLICY['initial_items'] if initial else POLICY['followup_items']
    max_chars=POLICY['initial_quote_chars'] if initial else POLICY['followup_quote_chars']
    if len(required)>max_items or sum(len(e['quote']) for e in required)>max_chars:
        missing.extend(e['evidence_id'] for e in required)
    if missing:
        result=make_evidence_bundle([],bundle.get('searched_levels',[]))
        result['selection_error']={'code':'REQUIRED_EVIDENCE_EXCEEDS_BOUND',
            'evidence_ids':sorted(set(missing)),
            'reason':'Complete protected source cannot fit. No source text was cut and no model call is allowed.'}
    else:
        selected=list(required);seen={e['evidence_id'] for e in selected};used=sum(len(e['quote']) for e in selected)
        ranked=sorted((e for e in items if substantive(e) and e['evidence_id'] not in seen),
            key=lambda e:(e.get('retrieval_level')=='adjacent_sentence',
                          e.get('lexical_relevance_score',0),e.get('retrieval_score',0)),reverse=True)
        for item in ranked:
            # Do not flood the packet with fragments of optional long paragraphs.
            if len(item['quote'])>POLICY['max_item_chars']:continue
            if len(selected)>=max_items:break
            if used+len(item['quote'])>max_chars:continue
            if any(e.get('section_id')==item.get('section_id') and e['start']<=item['start']
                   and e['end']>=item['end'] for e in selected):continue
            selected.append(item);seen.add(item['evidence_id']);used+=len(item['quote'])
        result=verify_evidence_bundle(make_evidence_bundle(selected,bundle.get('searched_levels',[])),index,candidate)
    result['selection_report']={'version':VERSION,'initial':initial,'retrieved_items':len(items),
        'selected_items':len(result['items']),'quote_chars':sum(len(e['quote']) for e in result['items']),
        'excluded_evidence_ids':sorted(set(by_id)-{e['evidence_id'] for e in result['items']}),
        'source_text_truncated':False,'protected_evidence_ids':sorted(protected)}
    result['evidence_hash']=sha256_json({k:v for k,v in result.items() if k!='evidence_hash'})
    return result

def initial(candidate,index):
    from evidence.hierarchical_retriever import retrieve_initial
    return select(candidate,index,retrieve_initial(candidate,index,max_items=32),initial=True)

def needs_more_source(votes,*,preflight=None):
    # An explicit server diagnosis of missing source referents also needs source
    # context. Missing formal definitions and scope disagreement alone do not.
    if any('referent_source_context_unavailable' in (b.get('fields') or [])
           for b in (preflight or {}).get('blocking_information',[]) if isinstance(b,dict)):
        return True
    for vote in votes:
        if vote.get('response_status')!='ok':continue
        if 'EVIDENCE_INSUFFICIENT' in (vote.get('reason_codes') or []):return True
        dims=vote.get('dimensions') or {}
        if dims.get('evidence_sufficiency',{}).get('status') in {'fail','unknown'}:return True
        if dims.get('triple_support',{}).get('status') in {'insufficient','unknown'}:return True
    return False
