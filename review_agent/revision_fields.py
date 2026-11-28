"""Compute actual expression changes before asking a model for field grounding."""
from copy import deepcopy
from .revision_patch import merge_triple_patch
from .contracts import sha256_json


def preview(candidate, changes):
    updated=merge_triple_patch(candidate['triple'],changes,
        strict=candidate.get('contract_version')=='extraction_candidate_v4')
    clean={};checklist={}
    for key in changes:
        before=candidate['triple'].get(key);after=updated.get(key)
        if key in {'qualifiers','qualifier_status'}:
            for field in changes[key]:
                if (before or {}).get(field)!=(after or {}).get(field):
                    checklist[key+'.'+field]={'before':(before or {}).get(field),'after':(after or {}).get(field)}
        elif before!=after:
            clean[key]=deepcopy(changes[key]);checklist[key]={'before':deepcopy(before),'after':deepcopy(after)}
    groups={p.split('.')[1] for p in checklist if p.startswith(('qualifiers.','qualifier_status.'))}
    if groups:
        # Copying an unchanged paired value is preservation, never a default.
        for key in ('qualifiers','qualifier_status'):clean[key]={f:updated[key][f] for f in groups}
    if not checklist:raise ValueError('revision needs a substantive changed field')
    result={'candidate_hash':sha256_json(candidate),'changes':clean,'field_review_checklist':checklist}
    result['preview_id']='preview_'+sha256_json(result)[:24]
    return result
