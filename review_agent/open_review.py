"""Three-axis model delivery with compatibility for stored V8 votes."""
from copy import deepcopy
from pathlib import Path

PROMPT_VERSION = "triple_validator_v8_three_axes_v2"
PROMPT_VERSIONS = {"triple_validator_v8_three_axes_v1", PROMPT_VERSION}
PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts"
MAPPING_PLACEHOLDER = {"status": "unassigned", "relation_id": None, "competing_relation_ids": [],
                       "evidence_ids": [], "note": "Ontology review disabled"}


def prompt(version=PROMPT_VERSION):
    return (PROMPT_DIR / (version + ".txt")).read_text(encoding="utf-8")


def response_schema(schema, proposal):
    if proposal.get("prompt_version") not in PROMPT_VERSIONS:
        return schema
    schema = deepcopy(schema)
    dimensions = schema["properties"]["dimensions"]
    del dimensions["properties"]["mapping"]
    dimensions["required"].remove("mapping")
    return schema


def restore_mapping(raw):
    dimensions = raw.get("dimensions")
    if isinstance(dimensions, dict):
        # Persist the same shape as historical V8 votes for local validation and replay.
        return {**raw, "dimensions": {**dimensions, "mapping": deepcopy(MAPPING_PLACEHOLDER)}}
    return raw


def normalized_vote(vote):
    axes = vote["review_axes"]
    axes["mapping"] = {"status": "not_applicable"}
    if (vote["verdict"] == "uncertain" and axes["source"]["status"] == "supported"
            and axes["expression"]["status"] == "standard" and vote["knowledge_scope"] != "unresolved"
            and not vote["counter_evidence_ids"]):
        vote["verdict"] = "valid"
    return vote
