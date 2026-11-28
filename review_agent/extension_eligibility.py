"""One change-kind policy for planner menus, request validation and execution."""
from ontologyBuild.ontology_adapter import normalize_name

KINDS = ('add_class', 'add_object_property', 'add_data_property', 'add_alias',
         'revise_definition', 'revise_constraint', 'merge_terms')


def extension_eligibility(state):
    validation = state.current_validation() or {}
    consensus = validation.get('consensus', {})
    lookup = state.ontology_lookup
    eligible = set(consensus.get('eligible_voter_ids', []))
    votes = [v for v in validation.get('votes', []) if v.get('voter_id') in eligible]
    issues = {v.get('schema_issue') for v in votes}
    blockers = []
    candidate_blockers = []
    from .ontology_coverage import current_assessment
    coverage_ready=bool(state.context.get('resolution_snapshots_enabled') and current_assessment(state))
    pipeline=bool(state.context.get('agent_resolution_policy',{}).get('ontology_pipeline_enabled'))
    if consensus.get('expression_status') not in (None,'faithful'):
        candidate_blockers.append('faithful candidate expression required before extension')
    from .scope_policy import classification_decision
    scope_policy=(state.context.get('admission_policy') or {}).get('scope_policy') or state.context.get('review_scope_policy')
    if classification_decision(consensus.get('knowledge_scope'),consensus.get('scope_confirmed'),scope_policy)['status']=='exclude':
        blockers.append('knowledge scope is excluded from the main graph')
    if consensus.get('source_support_consensus', {}).get('result') != 'supported':
        blockers.append('current independent source-support consensus required')
    if (lookup.get('scope') != 'full_frozen_ontology' or
            lookup.get('candidate_revision') != state.candidate['revision']):
        blockers.append('current full frozen ontology lookup required')
    gap_blocker=None
    if state.context.get('response_contract_version')in {'validator_response_v6_3','validator_response_v7','validator_response_v8'} and 'not_covered' in issues:
        # Preserve the opinions, but a recalled subset cannot certify global absence.
        if not consensus.get('ontology_coverage_review',{}).get('global_gap_confirmable') and not coverage_ready:
            gap_blocker='retrieved ontology subset cannot confirm a global gap; further semantic lookup or manual review required'
    if any(i.get('status', 'open') != 'resolved' and i['code'] in {'source_conflict', 'counterevidence'} for i in state.issues):
        blockers.append('unresolved source conflict requires independent source review')
    if any(i.get('status', 'open') != 'resolved' and i['code'] in {
        'CONDITION_MISSING', 'QUALIFIER_MISMATCH', 'DIRECTION_MISMATCH', 'revision_proposed'} for i in state.issues):
        candidate_blockers.append('unresolved candidate issue requires revision or source review')
    if state.pending_extension_id:
        blockers.append('candidate already subscribed to an extension')
    triple = state.candidate.get('triple',{})
    if triple.get('tail_kind','entity') not in {'entity','literal'}:
        candidate_blockers.append('event/proposition requires an explicit modeling revision before ontology extension')
    matches = lookup.get('matched_ids', [])
    missing = {side: name for side, name in lookup.get('endpoint_class_queries', {}).items()
               if name and not lookup.get('endpoint_class_matches', {}).get(side)}
    definitions = lookup.get('matched_definitions', [])
    targets = sorted(set(matches) | {v for v in lookup.get('endpoint_class_matches', {}).values() if v})
    missing_definitions={r['id'] for r in (lookup.get('mapping_preflight') or {}).get('relation_candidates',[])
                         if 'definition_missing_in_bound_release' in r.get('missing_information',[])}
    if pipeline:
        relevant=set(targets)|{triple.get(side+'_type') for side in ('head','tail')}
        missing_definitions.update(t['class_id'] for e in (lookup.get('mapping_preflight') or {}).get('entities',{}).values()
            for t in e.get('type_candidates',[]) if t['class_id'] in relevant and not t.get('definition_available'))
    if state.context.get('resolution_snapshots_enabled'):targets=sorted(set(targets)|missing_definitions)
    diagnostics = issues & {'suspected_schema_error', 'incompatible'}
    allowed, reasons = [], {}
    for kind in KINDS:
        # A missing definition is a separate reviewed ontology object. Completing
        # it must not depend on a candidate mapping which needs that definition.
        # This does not validate the candidate or waive source/extension review.
        definition_fill = kind=='revise_definition' and pipeline and bool(missing_definitions) and not diagnostics
        reason = '; '.join(blockers + ([] if definition_fill else candidate_blockers))
        additions=kind in {'add_class','add_object_property','add_data_property'}
        if not reason and (additions or not pipeline and kind!='revise_definition') and gap_blocker:reason=gap_blocker
        if not reason and pipeline and additions and not coverage_ready:
            reason='new terms require current independent full-catalogue gap confirmation; map existing terms or complete definitions first'
        preparation = (consensus.get('review_axes') or {}).get('mapping', {}).get('preflight') or lookup.get('mapping_preflight')
        if not reason and 'mapping_preflight_policy' in state.context and kind in {'add_class','add_object_property','add_data_property'}:
            incomplete=[b for b in (preparation or {}).get('blocking_information',[]) if
                set(b.get('fields',[]))-({'no_relation_candidate_recalled','endpoint_type_unassigned_or_ambiguous'} if pipeline else {'no_relation_candidate_recalled'})]
            if not preparation or not preparation.get('judgment_ready') and not (coverage_ready and not incomplete):
                reason = 'mapping information incomplete; supplement definitions and identity before proposing new ontology terms'
        if not reason and kind in {'add_object_property', 'add_data_property'}:
            if (state.guard.get('relation_known') and not (pipeline and coverage_ready)) or (matches or issues != {'not_covered'}) and not coverage_ready:
                reason = 'existing/ambiguous mapping must be revised; confirmed absent relation required'
            elif (kind == 'add_data_property') != (triple.get('tail_kind', 'entity') == 'literal'):
                reason = 'property kind must match the frozen tail kind'
        elif not reason and kind == 'add_class':
            if (issues != {'not_covered'} and not (pipeline and coverage_ready)) or not missing:
                reason = 'a named missing endpoint class from full lookup is required'
        elif not reason and kind == 'add_alias':
            if not targets:
                reason = 'alias requires an existing unambiguous target term'
            elif not any(isinstance(v.get('schema_change_hint'),dict) and
                         (v['schema_change_hint'].get('change_kind')=='add_alias' or
                          set(v['schema_change_hint']) & {'alias','synonym','synonym_evidence'}) for v in votes):
                reason = 'alias requires independent synonym diagnosis'
        elif not reason and kind in {'revise_definition', 'revise_constraint'}:
            definition_fill=kind=='revise_definition' and state.context.get('resolution_snapshots_enabled') and bool(missing_definitions)
            if not targets or not diagnostics and not definition_fill:
                reason = 'existing target and independent schema-error diagnosis required'
        elif not reason and kind == 'merge_terms':
            if len(targets) < 2 or not diagnostics:
                reason = 'two existing targets and independent equivalence diagnosis required'
        if reason:
            reasons[kind] = reason
        else:
            allowed.append(kind)
    return {'allowed_change_kinds': allowed, 'blocked_change_kinds': reasons,
            'target_term_ids': targets, 'missing_endpoint_classes': missing,
            'definition_fill_only_ids':sorted(missing_definitions) if state.context.get('resolution_snapshots_enabled') and not diagnostics else [],
            'matched_definitions': definitions}


def validate_extension(state, kind, changes):
    from .planner_contracts import ActionError
    eligibility = extension_eligibility(state)
    if kind not in eligibility['allowed_change_kinds']:
        raise ActionError(eligibility['blocked_change_kinds'].get(kind, 'unsupported change kind'))
    permitted={
        'add_class':{'label','name','definition','parents'},
        'add_object_property':{'label','name','definition','domain','range'},
        'add_data_property':{'label','name','definition','domain','datatype','datatypes'},
        'add_alias':{'term_id','target_id','alias'},
        'revise_definition':{'term_id','target_id','definition'},
        'revise_constraint':{'term_id','target_id','domain','range','datatype','datatypes','constraints'},
        'merge_terms':{'term_ids','label','definition'}}
    if set(changes)-permitted[kind]: raise ActionError('unsupported proposed_changes fields for '+kind)
    for field,value in changes.items():
        if field in {'parents','domain','range','datatypes','term_ids'}:
            if not isinstance(value,list) or len(value)>16 or any(not isinstance(v,str) or not v.strip() for v in value):
                raise ActionError('ontology target list must contain bounded term IDs')
        elif field=='constraints':
            if not isinstance(value,dict) or not value: raise ActionError('constraints must be an explicit object')
        elif not isinstance(value,str) or not value.strip() or len(value)>2000:
            raise ActionError('ontology change values must be bounded nonempty text')
    if kind == 'add_class':
        label = changes.get('label') or changes.get('name')
        if normalize_name(label) not in {normalize_name(v) for v in eligibility['missing_endpoint_classes'].values()}:
            raise ActionError('class label must name a confirmed missing endpoint type')
    elif kind in {'add_object_property', 'add_data_property'}:
        if not isinstance(changes.get('label') or changes.get('name'), str):
            raise ActionError('new property requires a source-supported label')
    elif kind == 'merge_terms':
        targets = changes.get('term_ids')
        if not isinstance(targets, list) or len(set(targets)) != 2 or not set(targets) <= set(eligibility['target_term_ids']):
            raise ActionError('merge_terms requires two existing term_ids')
    else:
        target = changes.get('term_id') or changes.get('target_id')
        if target not in eligibility['target_term_ids']:
            raise ActionError('ontology change requires an existing target term_id')
        if kind == 'add_alias' and not str(changes.get('alias') or '').strip():
            raise ActionError('add_alias requires an explicit synonym')
        if kind == 'revise_definition' and not str(changes.get('definition') or '').strip():
            raise ActionError('revise_definition requires a definition')
        if kind=='revise_definition' and eligibility.get('definition_fill_only_ids') and target not in eligibility['definition_fill_only_ids']:
            raise ActionError('definition-fill eligibility applies only to the actual missing-definition targets')
        if kind == 'revise_constraint' and not (set(changes) & {'domain', 'range', 'datatype', 'datatypes', 'constraints'}):
            raise ActionError('revise_constraint requires explicit constraint fields')
    return eligibility


def proposed_change_schemas():
    text={'type':'string','minLength':1,'maxLength':2000}
    ids={'type':'array','maxItems':16,'items':{'type':'string','minLength':1}}
    fields={
        'add_class':{'label':text,'name':text,'definition':text,'parents':ids},
        'add_object_property':{'label':text,'name':text,'definition':text,'domain':ids,'range':ids},
        'add_data_property':{'label':text,'name':text,'definition':text,'domain':ids,'datatype':text,'datatypes':ids},
        'add_alias':{'term_id':text,'target_id':text,'alias':text},
        'revise_definition':{'term_id':text,'target_id':text,'definition':text},
        'revise_constraint':{'term_id':text,'target_id':text,'domain':ids,'range':ids,'datatype':text,'datatypes':ids,'constraints':{'type':'object','minProperties':1}},
        'merge_terms':{'term_ids':{'type':'array','minItems':2,'maxItems':2,'uniqueItems':True,'items':text},'label':text,'definition':text}}
    return {kind:{'type':'object','properties':properties,'additionalProperties':False,'minProperties':1}
            for kind,properties in fields.items()}
