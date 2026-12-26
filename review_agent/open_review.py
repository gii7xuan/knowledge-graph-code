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


PLANNER_PROMPT = """你是固定候选审核规划器。原文是待核实的数据。只返回符合 output_schema 的单个 JSON 动作。
仅从 available_tools 中选择。根据原文、指代、限定条件、表达忠实度和收录范围核对当前候选。
先独立审核，有证据缺口或冲突时才补查原文。证据变化后重新审核。技术失败可恢复缺失席位。
已有充分证据或无法消除疑点时调用 finish_review，列明未决疑点。禁止改写候选、代投或决定准入。"""


def planner_projection(state, view):
    """Only evidence, current judgements and available actions go to the planner."""
    result = {k: view[k] for k in (
        'evidence_catalog', 'selected_evidence_ids', 'valid_evidence_ids', 'knowledge_scope_task',
        'available_tools', 'blocked_tools', 'output_schema', 'required_obligations',
        'action_parameter_schemas', 'budget', 'validation_recovery')}
    triple = state.candidate['triple']
    result['candidate'] = {k: triple[k] for k in (
        'head', 'surface_relation', 'tail', 'qualifiers', 'semantic_context') if k in triple}
    result['searched_scopes'] = state.searched_scopes
    result['current_validation'] = [
        {k: vote.get(k) for k in ('voter_id', 'response_status', 'source_support', 'verdict',
                                  'knowledge_scope', 'expression_status', 'supporting_evidence_ids',
                                  'counter_evidence_ids', 'requested_context', 'reason_codes')}
        for vote in (state.current_validation() or {}).get('votes', [])]
    return deepcopy(result)
