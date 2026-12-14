"""Normalize documented aliases once; conflicting configurations fail explicitly."""
from copy import deepcopy


def normalize_config(source):
    config = deepcopy(source)
    guard = config.get('ontology_guard') or {}
    for flag in ('enabled', 'require_explicit_mapping', 'require_relation_definition'):
        if flag in guard and not isinstance(guard[flag], bool):
            raise ValueError('ontology_guard.' + flag + ' must be boolean')
    routing = config.setdefault("routing", {})
    for key in ('direct_apply_auto_revision','recheck_soft_abstention_enabled','targeted_revision_before_scope_resolution'):
        if key in routing and not isinstance(routing[key],bool):raise ValueError(key+' must be boolean')
    if "mode" in routing:
        if "mode" in config and config["mode"] != routing["mode"]: raise ValueError("conflicting top-level and routing mode")
        config["mode"] = routing.pop("mode")
    agents = config.pop("agents", {})
    for alias, target in (("triple_review", "planner"), ("ontology_extension", "ontology_extension")):
        incoming = agents.get(alias) or {}
        current = config.setdefault(target, {})
        for key, value in incoming.items():
            if key in current and current[key] != value: raise ValueError("conflicting agent configuration: " + alias + "." + key)
            current[key] = value
    committees = config.pop("committees", {})
    for alias, target in (("triple", config.setdefault("consensus", {})), ("ontology", config.setdefault("ontology_extension", {}).setdefault("consensus", {}))):
        incoming = committees.get(alias) or {}
        required = {incoming[k] for k in ("required_votes", "source_support_required_votes", "admission_required_votes") if k in incoming}
        if len(required) > 1: raise ValueError("different source/admission thresholds require an explicit supported experiment configuration")
        updates = {key: value for key, value in incoming.items() if key in {"required_votes", "minimum_distinct_families", "version"}}
        if "size" in incoming: updates["committee_size"] = incoming["size"]
        if required: updates["required_votes"] = next(iter(required))
        for key, value in updates.items():
            if key in target and target[key] != value: raise ValueError("conflicting committee configuration: " + alias + "." + key)
            target[key] = value
    if not config["ontology_extension"].get("consensus"): config["ontology_extension"].pop("consensus", None)
    if "enabled" in (config.get("ontology_evolution") or {}):
        enabled = config["ontology_evolution"]["enabled"]
        if "enabled" in config["ontology_extension"] and config["ontology_extension"]["enabled"] != enabled: raise ValueError("conflicting ontology evolution and agent enablement")
        config["ontology_extension"]["enabled"] = enabled
    if 'scope_policy' in config:
        from .scope_policy import validate_policy
        config['scope_policy']=validate_policy(config['scope_policy'])
    from .vote_weighting import configured_policy
    weighting = configured_policy(config)
    if weighting:
        config['vote_weighting'] = weighting
    return config
