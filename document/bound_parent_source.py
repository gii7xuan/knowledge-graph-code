"""Hash-bound full-book supplement indexes beside an immutable excerpt index."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

VERSION='bound_parent_source_v1'


class BoundIndex(dict):
    pass


def attach(index,sidecar_path):
    from .hierarchy_index import load_document_index
    sidecar_path=Path(sidecar_path).resolve();binding=json.loads(sidecar_path.read_text(encoding='utf-8'))
    if binding.get('version')!=VERSION or binding['child_index_hash']!=index['index_content_hash']:
        raise ValueError('parent source binding differs from frozen excerpt')
    parent_path=Path(binding['parent_index_path'])
    if not parent_path.is_relative_to(sidecar_path.parent):raise ValueError('parent index must stay beside the bound excerpt')
    if hashlib.sha256(parent_path.read_bytes()).hexdigest()!=binding['parent_index_sha256']:
        raise ValueError('parent source index changed')
    parent=load_document_index(parent_path,binding['parent_index_hash'],require_verified=True,load_parent=False)
    for anchor in binding['anchors']:
        if (parent['source_snapshot']['canonical_text'][anchor['start']:anchor['end']]!=anchor['quote'] or
                index['source_snapshot']['canonical_text'][anchor['child_start']:anchor['child_end']]!=anchor['quote']):
            raise ValueError('excerpt-to-parent anchor mismatch')
    result=BoundIndex(index);result.parent_index=parent;result.parent_binding=binding
    result.parent_binding_hash=hashlib.sha256(sidecar_path.read_bytes()).hexdigest()
    return result


def stage(inputs,directory,*,allowed_source_root):
    from .hierarchy_index import build_document_index,split_markdown_text,persist_document_index,load_document_index
    from .snapshot import read_snapshot
    folder=Path(directory).resolve();folder.mkdir(parents=True,exist_ok=True)
    parents={};children={};result=deepcopy(inputs);assets=[]
    for sample in result:
        candidate=sample['candidate'];anchors=candidate.get('original_source_anchors') or []
        if not anchors:raise ValueError('complete-source retrieval requires verified original parent anchors')
        paths={str(Path(a['parent_path']).resolve()) for a in anchors}
        if len(paths)!=1:raise ValueError('one original parent source per excerpt is required')
        path=Path(next(iter(paths)))
        if not path.is_relative_to(Path(allowed_source_root).resolve()):raise ValueError('parent source outside authorized source folder')
        if path not in parents:
            snap=read_snapshot(path,anchors[0]['source_group_id'])
            parent=build_document_index(split_markdown_text(snap['canonical_text'],snap['document_id'],1800,180),snapshot=snap)
            target=persist_document_index(parent,folder/(snap['document_id']+'_parent.json')).resolve()
            parents[path]=(parent,target);assets.extend([path,target])
        parent,parent_path=parents[path]
        source=Path(sample['document_index_path']);child=load_document_index(source,candidate['source_index_hash'],require_verified=True)
        target=(folder/(candidate['document_id']+'.json')).resolve()
        if target not in children:
            target.write_bytes(source.read_bytes());assets.append(target)
            children[target]={'version':VERSION,'child_index_hash':child['index_content_hash'],
                'parent_index_path':str(parent_path),'parent_index_sha256':hashlib.sha256(parent_path.read_bytes()).hexdigest(),
                'parent_index_hash':parent['index_content_hash'],'anchors':[]}
        binding=children[target]
        for a in anchors:
            if a['parent_document_version']!=parent['document_version']:raise ValueError('original parent source version changed')
            e=next((e for e in candidate.get('evidence_items',[]) if e['evidence_id']==a['evidence_id']),None)
            if not e:raise ValueError('parent anchor lacks its exact excerpt evidence')
            anchor={'start':a['start'],'end':a['end'],'quote':a['quote'],'child_start':e['start'],'child_end':e['end']}
            if anchor not in binding['anchors']:binding['anchors'].append(anchor)
        sample['document_index_path']=str(target)
    for target,binding in children.items():
        sidecar=Path(str(target)+'.parent.json');sidecar.write_text(json.dumps(binding,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        assets.append(sidecar);attach(load_document_index(target,load_parent=False),sidecar)
    return result,assets


def search(index,candidate,request,seen):
    from evidence.hierarchical_retriever import retrieve_more
    parent=index.parent_index
    originals={(a['start'],a['end'],a['quote']) for a in candidate.get('original_source_anchors',[])}
    anchor=next((a for a in index.parent_binding['anchors'] if (a['start'],a['end'],a['quote']) in originals),None)
    if anchor is None:raise ValueError('candidate lacks its verified parent retrieval anchor')
    source=next(c for c in parent['chunks'] if c['document_start']<=anchor['start']<c['document_end'])
    probe={**candidate,'source_chunk_id':source['chunk_id'],'source_id':source['chunk_id'],
        'document_id':parent['document_id'],'document_version':parent['document_version'],'source_index_hash':parent['index_content_hash']}
    result=retrieve_more(probe,parent,request,seen)
    for e in result['items']:
        e.update(bound_child_document_id=index['document_id'],parent_source_binding_hash=index.parent_binding_hash,
                 source_group_id=parent['document_id'])
    result['parent_source_index_hash']=parent['index_content_hash']
    scope=request.get('scope','same_section');section=source['section_id'];parent_id=source.get('parent_section_id')
    targets=[c for c in parent['chunks'] if (scope=='current_chunk' and c['chunk_id']==source['chunk_id']) or
        (scope=='same_section' and c['section_id']==section and c['chunk_id']!=source['chunk_id']) or
        (scope=='other_section' and c['section_id']!=section) or
        (scope=='parent_section' and parent_id and (c['section_id']==parent_id or c.get('parent_section_id')==parent_id or
            any(a['section_id']==parent_id for a in c.get('section_ancestry',[]))))]
    result.update(eligible_chunk_count=len(targets),retrieval_scope_status='available' if targets else 'unavailable')
    from .snapshot import json_hash
    result['evidence_hash']=json_hash({k:v for k,v in result.items() if k!='evidence_hash'})
    return result


def context(index,item,before,after):
    from evidence.hierarchical_retriever import context_sentences,document_sentence_evidence
    parent=index.parent_index
    if item.get('bound_child_document_id')==index['document_id']:
        probe=item
    else:
        anchor=next((a for a in index.parent_binding['anchors']
            if a['child_start']<=item['start']<item['end']<=a['child_end']),None)
        if anchor is None:return None
        start=anchor['start']+item['start']-anchor['child_start'];end=start+item['end']-item['start']
        if parent['source_snapshot']['canonical_text'][start:end]!=item['quote']:raise ValueError('parent context anchor differs from excerpt')
        chunk=next(c for c in parent['chunks'] if c['document_start']<=start<c['document_end'])
        probe={'start':start,'end':end,'section_id':chunk['section_id']}
    rows=context_sentences(parent,probe,before,after)
    evidence=[document_sentence_evidence(parent,row) for row in rows]
    for e in evidence:e.update(bound_child_document_id=index['document_id'],parent_source_binding_hash=index.parent_binding_hash,
        source_group_id=parent['document_id'])
    return rows,evidence
