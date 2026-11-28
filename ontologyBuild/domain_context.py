"""Explicit corpus metadata; no built-in subject taxonomy or domain vocabulary."""
from collections.abc import Mapping

DEFAULT_DOMAIN='default'
DEFAULT_ONTOLOGY_NAME='文档知识本体'


def domain_of(*sources):
    for source in sources:
        value=source.get('domain') if isinstance(source,Mapping) else source
        if isinstance(value,str) and value.strip():return value.strip()
    return DEFAULT_DOMAIN


def ontology_name_of(*sources):
    for source in sources:
        value=source.get('ontology_name') if isinstance(source,Mapping) else source
        if isinstance(value,str) and value.strip():return value.strip()
    return DEFAULT_ONTOLOGY_NAME


def empty_ontology(domain=None):
    return {'domain':domain_of(domain),'classes':{},'object_properties':{},'data_properties':{}}


def normalize_module_rules(rules=()):
    """Caller-supplied grouping hints are partitions, never class axioms."""
    if not isinstance(rules,(list,tuple)):raise ValueError('module_rules must be a list')
    result=[]
    for rule in rules:
        if isinstance(rule,Mapping):
            if set(rule)-{'name','keywords'}:raise ValueError('unknown module rule fields')
            name,keywords=rule.get('name'),rule.get('keywords')
        elif isinstance(rule,(list,tuple)) and len(rule)==2:name,keywords=rule
        else:raise ValueError('module rule requires name and keywords')
        if not isinstance(name,str) or not name.strip() or not isinstance(keywords,(list,tuple)) or not keywords or any(
                not isinstance(k,str) or not k.strip() for k in keywords):raise ValueError('module rule requires nonempty name and keywords')
        result.append((name.strip(),tuple(k.strip() for k in keywords)))
    return tuple(result)
