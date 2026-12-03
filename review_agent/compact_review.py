"""Versioned, lossless compaction of the V8 review instructions and schema."""
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path

PROMPT_VERSION = 'triple_validator_v8_compact_v7'
PROMPT_PATH = Path(__file__).resolve().parents[1] / 'prompts/triple_validator_v8_compact_v7.txt'


def compact_schema(schema):
    """Use standard local $defs for repeated schemas; retain every constraint."""
    counts = Counter()
    values = {}

    def key(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    def collect(value):
        if isinstance(value, dict):
            encoded = key(value)
            counts[encoded] += 1
            values[encoded] = value
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(schema)
    names = {encoded: 's_' + hashlib.sha256(encoded.encode()).hexdigest()[:12]
             for encoded, count in counts.items() if count > 1 and len(encoded) >= 120}
    definitions = {}

    def rewrite(value, *, defining=None):
        if isinstance(value, dict):
            encoded = key(value)
            if encoded in names and encoded != defining:
                name = names[encoded]
                if name not in definitions:
                    definitions[name] = rewrite(values[encoded], defining=encoded)
                return {'$ref': '#/$defs/' + name}
            return {name: rewrite(item) for name, item in value.items()}
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        return deepcopy(value)

    if '$defs' in schema or '$ref' in key(schema):
        raise ValueError('compact review v1 expects an inline schema')
    result = rewrite(schema)
    if definitions:
        result['$defs'] = definitions
    return result


def prompt():
    return PROMPT_PATH.read_text(encoding='utf-8')
