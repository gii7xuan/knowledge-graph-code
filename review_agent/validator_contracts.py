"""Explicit version dispatch; historical contracts are never silently corrected."""
from .contracts import sha256_json


def contract_for(version=None):
    from . import response_contract
    if version in (None,response_contract.CONTRACT_VERSION): return response_contract
    from . import response_contract_v4
    if version==response_contract_v4.CONTRACT_VERSION: return response_contract_v4
    from . import response_contract_v5
    if version==response_contract_v5.CONTRACT_VERSION: return response_contract_v5
    from . import response_contract_v5_1
    if version==response_contract_v5_1.CONTRACT_VERSION: return response_contract_v5_1
    from . import response_contract_v5_2
    if version==response_contract_v5_2.CONTRACT_VERSION: return response_contract_v5_2
    from . import response_contract_v6
    if version==response_contract_v6.CONTRACT_VERSION: return response_contract_v6
    from . import response_contract_v6_1
    if version==response_contract_v6_1.CONTRACT_VERSION: return response_contract_v6_1
    from . import response_contract_v6_2
    if version==response_contract_v6_2.CONTRACT_VERSION: return response_contract_v6_2
    from . import response_contract_v6_3
    if version==response_contract_v6_3.CONTRACT_VERSION: return response_contract_v6_3
    from . import response_contract_v7
    if version==response_contract_v7.CONTRACT_VERSION: return response_contract_v7
    from . import response_contract_v8
    if version==response_contract_v8.CONTRACT_VERSION: return response_contract_v8
    raise ValueError('unsupported validator response contract: '+str(version))


ACTIVE_CONTRACT_VERSION = 'validator_response_v8'


def versions_for(config):
    requested_version = config.get('validator_contract_version') or ACTIVE_CONTRACT_VERSION
    if requested_version != ACTIVE_CONTRACT_VERSION:
        raise ValueError(f'legacy validator contract disabled for new audits: {requested_version}; use {ACTIVE_CONTRACT_VERSION}')
    contract=contract_for(requested_version)
    open_schema = (config.get('ontology_guard') or {}).get('enabled') is False
    from .ontology_context import LEAN_VERSION as lean_ontology
    from .input_delivery import LEAN_VERSION as lean_input, LEGACY_LEAN_VERSION
    if not open_schema and config.get('ontology_context_version')==lean_ontology and config.get('review_input_delivery') not in {lean_input,LEGACY_LEAN_VERSION}:
        raise ValueError('ontology context V3 requires its frozen V2 or V3 model projection')
    correction={}
    if getattr(contract,'TARGETED_REPAIRS',False):
        from .response_corrections import policy_for
        policy=policy_for(config)
        correction={'correction_policy':policy,'correction_policy_version':policy['version'],'correction_policy_hash':sha256_json(policy)}
    ontology={}
    if not open_schema and getattr(contract,'DYNAMIC_ONTOLOGY',False):
        from .ontology_context import policy_for
        policy=policy_for(config)
        ontology={'ontology_context_policy':policy,'ontology_context_policy_version':policy['version'],
                  'ontology_context_policy_hash':sha256_json(policy)}
    mapping = {}
    if not open_schema and contract.CONTRACT_VERSION in {'validator_response_v7','validator_response_v8'} and (config.get('mapping_preflight') or {}).get('enabled'):
        from .mapping_preflight import policy_for
        policy = policy_for(config)
        mapping = {'mapping_preflight_policy': policy, 'mapping_preflight_policy_hash': sha256_json(policy)}
    fields = {}
    if contract.CONTRACT_VERSION == 'validator_response_v8':
        from .field_spec import specification
        spec = specification()
        fields = {'field_spec':spec,'field_spec_version':spec['version'],'field_spec_hash':sha256_json(spec)}
        from .response_consistency import policy as consistency_policy
        consistency=consistency_policy()
        fields.update(response_consistency_policy=consistency,response_consistency_policy_hash=sha256_json(consistency),
                      response_consistency_binding_version='response_consistency_digest_v1')
        from .response_projection import policy as projection_policy
        projection=projection_policy()
        fields.update(response_projection_policy=projection,response_projection_policy_hash=sha256_json(projection),
                      response_projection_policy_version=projection['version'])
        if (config.get('dispute_review') or {}).get('enabled'):
            from .disputes import policy_for
            policy=policy_for(config)
            fields.update(dispute_policy=policy,dispute_policy_hash=sha256_json(policy))
    from .compact_review import PROMPT_VERSION as COMPACT_PROMPT_VERSION, prompt as compact_prompt_text
    requested_prompt = config.get('validator_prompt_version') or COMPACT_PROMPT_VERSION
    from .open_review import PROMPT_VERSIONS as OPEN_PROMPT_VERSIONS
    if requested_prompt not in OPEN_PROMPT_VERSIONS | {COMPACT_PROMPT_VERSION}:
        raise ValueError(f'legacy validator prompt disabled for new audits: {requested_prompt}; use {COMPACT_PROMPT_VERSION}')
    import hashlib
    if open_schema:
        from .open_review import PROMPT_VERSION, prompt
        prompt_version, prompt_hash = PROMPT_VERSION, hashlib.sha256(prompt().encode()).hexdigest()
    else:
        prompt_version, prompt_hash = COMPACT_PROMPT_VERSION, hashlib.sha256(compact_prompt_text().encode()).hexdigest()
    from .input_delivery import policy_for as input_policy_for
    input_policy=input_policy_for(config)
    from .constraint_repair import policy_for as repair_policy_for
    repair_policy=None if open_schema else repair_policy_for(config)
    from .evidence_selection import policy_for as evidence_policy_for
    evidence_policy=evidence_policy_for(config)
    return {'response_contract_version':contract.CONTRACT_VERSION,'response_contract_hash':sha256_json(contract.RESPONSE_SCHEMA),
            'prompt_version':prompt_version,'prompt_hash':prompt_hash,
            **({'evidence_bundle_version':'evidence_bundle_v3'} if contract.CONTRACT_VERSION in {'validator_response_v5','validator_response_v5_1','validator_response_v5_2','validator_response_v6','validator_response_v6_1','validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'} else {}),
            **({'summary_policy_version':contract.SUMMARY_POLICY_VERSION,'summary_policy_hash':sha256_json(contract.SUMMARY_POLICY)}
               if hasattr(contract,'SUMMARY_POLICY') else {}),
            **({'output_delivery_version':contract.OUTPUT_DELIVERY_VERSION,'output_delivery_hash':sha256_json(contract.OUTPUT_DELIVERY_POLICY)}
               if hasattr(contract,'OUTPUT_DELIVERY_POLICY') else {}),**correction,**ontology,**mapping,**fields,
            **({'review_input_policy':input_policy,'review_input_policy_hash':sha256_json(input_policy)} if input_policy else {}),
            **({'constraint_repair_policy':repair_policy,'constraint_repair_policy_hash':sha256_json(repair_policy)} if repair_policy else {}),
            **({'evidence_selection_policy':evidence_policy,'evidence_selection_policy_hash':sha256_json(evidence_policy)} if evidence_policy else {})}


def prompt_for(proposal):
    """Frozen v4 tickets retain their original prompt and request identity."""
    from pathlib import Path
    import hashlib
    contract = contract_for(proposal.get('response_contract_version'))
    from .input_delivery import enabled as input_enabled
    input_enabled(proposal)
    from .evidence_selection import enabled as evidence_enabled
    evidence_enabled(proposal)
    if 'review_scope_policy' in proposal:
        from .scope_policy import validate_policy
        validate_policy(proposal['review_scope_policy'])
    if getattr(contract,'DYNAMIC_ONTOLOGY',False) and proposal.get('ontology_check', {}).get('mode') != 'disabled':
        from .ontology_context import frozen_context
        frozen_context(proposal)
    if 'mapping_preflight_policy' in proposal:
        from .mapping_preflight import frozen
        frozen(proposal)
    if proposal.get('response_contract_version') == 'validator_response_v8':
        from .field_spec import frozen
        frozen(proposal)
        from .response_consistency import frozen as consistency_frozen
        consistency_frozen(proposal)
        from .response_projection import frozen as projection_frozen
        projection_frozen(proposal)
    if 'dispute_policy' in proposal:
        from .disputes import frozen
        frozen(proposal)
    if getattr(contract,'TARGETED_REPAIRS',False):
        from .response_corrections import POLICY_VERSION,PROMPT_HASH
        policy=proposal.get('correction_policy') or {}
        if policy.get('version') not in {'targeted_review_repairs_v1',POLICY_VERSION} or policy.get('prompt_hash')!=PROMPT_HASH or sha256_json(policy)!=proposal.get('correction_policy_hash'):
            raise ValueError('frozen field correction policy mismatch')
    if hasattr(contract,'OUTPUT_DELIVERY_POLICY') and (proposal.get('output_delivery_version')!=contract.OUTPUT_DELIVERY_VERSION
            or proposal.get('output_delivery_hash')!=sha256_json(contract.OUTPUT_DELIVERY_POLICY)):
        raise ValueError('frozen output delivery hash/version mismatch')
    if hasattr(contract,'SUMMARY_POLICY') and (proposal.get('summary_policy_version')!=contract.SUMMARY_POLICY_VERSION
            or proposal.get('summary_policy_hash')!=sha256_json(contract.SUMMARY_POLICY)):
        raise ValueError('frozen summary policy hash/version mismatch')
    version = proposal.get('prompt_version')
    from .open_review import PROMPT_VERSIONS as open_versions, prompt as open_prompt
    if version in open_versions:
        prompt = open_prompt(version)
        if (proposal.get('ontology_check', {}).get('mode') != 'disabled'
                or hashlib.sha256(prompt.encode()).hexdigest() != proposal.get('prompt_hash')):
            raise ValueError('frozen open review prompt mismatch')
        return prompt
    from .compact_review import PROMPT_VERSION as compact_version, prompt as compact_prompt
    if contract.CONTRACT_VERSION == 'validator_response_v8' and version == compact_version:
        prompt = compact_prompt()
        if hashlib.sha256(prompt.encode()).hexdigest() != proposal.get('prompt_hash'):
            raise ValueError('frozen source prompt hash mismatch')
    else:
        prompt = contract.SYSTEM_PROMPT
    if contract.CONTRACT_VERSION == 'validator_response_v8' and version not in {compact_version,'triple_validator_v8_field_rules_v1','triple_validator_v8_citations_v2','triple_validator_v8_citations_v3','triple_validator_v8_citations_v4','triple_validator_v8_citations_v5','triple_validator_v8_consistency_v6'}:
        raise ValueError('unsupported frozen V8 prompt version')
    if version in {'triple_validator_v4', 'triple_validator_v4_direction_scope_v1', 'triple_validator_v5_semantic_units_v1', 'triple_validator_v5_1_complete_output_v1', 'triple_validator_v5_2_auxiliary_format_v1', 'triple_validator_v6_dimensions_v1', 'triple_validator_v6_1_structured_output_v1', 'triple_validator_v6_2_targeted_repairs_v1', 'triple_validator_v6_3_dynamic_ontology_v1','triple_validator_v7_four_axes_v1','triple_validator_v8_field_rules_v1','triple_validator_v8_citations_v2','triple_validator_v8_citations_v3','triple_validator_v8_citations_v4','triple_validator_v8_citations_v5','triple_validator_v8_consistency_v6'} and proposal.get('prompt_hash'):
        if hashlib.sha256(prompt.encode()).hexdigest() != proposal['prompt_hash']:
            raise ValueError('frozen source prompt hash mismatch')
    return prompt


def raw_from_vote(vote,version=None):
    """Read stored model fields for every supported frozen response contract."""
    contract=contract_for(version or vote.get('response_contract_version'))
    from .open_review import PROMPT_VERSIONS as open_versions, restore_mapping
    if vote.get('prompt_version') in open_versions:
        return restore_mapping(contract.raw_from_vote(vote))
    return contract.raw_from_vote(vote) if hasattr(contract,'raw_from_vote') else {k:vote[k] for k in contract.RESPONSE_SCHEMA['properties'] if k in vote}


def validate_vote(vote,version=None):
    contract=contract_for(version or vote.get('response_contract_version'))
    raw=raw_from_vote(vote,version)
    errors=contract.validate_response(raw)
    if not errors and hasattr(contract,'validate_correction_trace'):errors+=contract.validate_correction_trace(vote)
    if not errors and hasattr(contract,'normalize'):
        normalized=contract.normalize(raw)
        from .open_review import PROMPT_VERSIONS as open_versions, normalized_vote, restore_mapping
        if vote.get("prompt_version") in open_versions:
            if 'counter_evidence_repair' in vote or 'repaired_counter_ids' in vote:
                from .counter_evidence_repair import replay
                from .response_contract_v6 import canonicalize
                from .validators import _parse_content
                try:
                    original = restore_mapping(_parse_content(vote['raw_response']))
                    if canonicalize(replay(original, vote, raw))[0] != canonicalize(raw)[0]:
                        errors.append('counterevidence repair differs from stored model fields')
                except (KeyError, ValueError, TypeError):
                    errors.append('invalid counterevidence repair provenance')
            normalized = normalized_vote(normalized)
        fields=getattr(contract,'NORMALIZED_COMPARE_FIELDS',('schema_status','schema_issue','checks'))
        if any(vote.get(k)!=normalized.get(k) for k in fields):
            errors.append('server-normalized schema assessment mismatch')
    return errors


def proposal_errors(value,proposal):
    if proposal.get('response_contract_version') == 'validator_response_v8':
        from .field_spec import finding_errors
        errors = finding_errors(value,proposal)
        if errors: return errors
    elif proposal.get('response_contract_version') == 'validator_response_v7':
        from .review_axes import normalization_errors
        errors = normalization_errors(value, proposal)
        if errors: return errors
    return mapping_reference_errors(value,proposal)


def mapping_reference_errors(value,proposal):
    """Formal references can be checked without inventing other dimension fields."""
    if proposal.get("ontology_check", {}).get("mode") == "disabled":
        return []
    if proposal.get('response_contract_version') in {'validator_response_v5_1','validator_response_v5_2','validator_response_v6','validator_response_v6_1','validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'}:
        # A model's semantic opinion is valid even when the server cannot admit it.
        # Only references to nonexistent formal properties are protocol errors.
        if proposal.get('response_contract_version')in {'validator_response_v6_3','validator_response_v7','validator_response_v8'}:
            from .ontology_context import frozen_context
            catalog=frozen_context(proposal)
        else:
            catalog=proposal.get('ontology_catalog')
        mapping=((value.get('dimensions') or {}).get('mapping') if proposal.get('response_contract_version') in {'validator_response_v6','validator_response_v6_1','validator_response_v6_2','validator_response_v6_3','validator_response_v7','validator_response_v8'} else value.get('mapping')) or {}
        if catalog is not None:
            known={p.get('id') for p in catalog.get('properties',[])}
            referenced=set(mapping.get('competing_relation_ids') or [])
            if mapping.get('relation_id'): referenced.add(mapping['relation_id'])
            if referenced-known:
                prefix=('mapping references relation IDs outside frozen ontology context: '
                        if proposal.get('response_contract_version')in {'validator_response_v6_3','validator_response_v7','validator_response_v8'}
                        else 'mapping references unknown formal relation IDs: ')
                return [prefix+str(sorted(referenced-known))]
        return []
    if proposal.get('response_contract_version')!='validator_response_v5': return []
    mapping=value.get('mapping') or {}
    assigned=(proposal.get('candidate') or {}).get('triple',{}).get('relation_id')
    if mapping.get('status')=='matched' and mapping.get('relation_id')!=assigned:
        return ['mapping matched requires the current formal relation_id; propose a new revision instead']
    catalog=proposal.get('ontology_catalog')
    if mapping.get('status')=='matched' and catalog is not None:
        prop=next((p for p in catalog.get('properties',[]) if p.get('id')==assigned),None)
        if not prop or not (prop.get('definition') or prop.get('description') or prop.get('definitions')):
            return ['formal relation definition unavailable: keep mapping unresolved, not matched']
        if proposal.get('ontology_check',{}).get('status')!='pass':
            return ['matched mapping requires confirmed endpoint types and compatible constraints']
    return []
