"""Encode explicit mock judgments in the same short wire contract as a provider."""
from copy import deepcopy


def planner_reply(payload,action):
    if 'legal_choices' not in payload:return action
    name=action['action'];args=deepcopy(action['arguments'])
    choices=[x for x in payload['legal_choices'] if x['tool']==name]
    if not choices and name=='propose_revision':
        choice=next(x for x in payload['legal_choices'] if x['tool']=='prepare_revision')
        return {'choice_id':choice['choice_id'],'parameters':{'changes':args['changes']}}
    choice=choices[0]
    if 'field_review_checklist' in choice:
        entries={}
        for path in choice['field_review_checklist']:
            field=path.split('.')[-1]
            entries[path]={'evidence_ids':args.get('field_evidence',{}).get(path,
                args.get('field_evidence',{}).get(field,args['evidence_ids'])),
                'note':args.get('field_notes',{}).get(path,args.get('field_notes',{}).get(field,'MOCK source judgment for '+path)),
                'reviewed_scope':args.get('reviewed_scopes',{}).get(field,{}).get('scope')}
        return {'choice_id':choice['choice_id'],'parameters':{'field_grounding':entries}}
    parameters={k:v for k,v in args.items() if k in choice['parameters_schema']['properties']}
    return {'choice_id':choice['choice_id'],'parameters':parameters}
