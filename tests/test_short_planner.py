from copy import deepcopy
import unittest
from review_agent.agent_state import AgentState,AgentBudget
from review_agent.planner_contracts import argument_schemas
from review_agent import planner_delivery
from review_agent.expression_revision import validate_revision_action
from review_agent.revision_fields import preview


class ShortPlannerTests(unittest.TestCase):
    def setUp(self):
        from tests.test_expression_revision import ExpressionGroundingTests
        f=ExpressionGroundingTests('runTest');f.setUp();self.candidate=deepcopy(f.candidate)
        self.candidate.update(candidate_id='case',revision=1)
        self.state=AgentState(self.candidate,{'agent_resolution_policy':{'require_revision_preview':True}},'a')
        self.payload={'available_tools':['prepare_revision','propose_revision','finish_review'],
            'valid_evidence_ids':['source'],'required_obligations':[],
            'unresolved_issues':[{'issue_id':'actor','description':'Correct the actor from source.'}]}
        self.tools=argument_schemas(True,True)

    def test_preview_has_only_changed_fields_then_model_grounds_named_paths(self):
        changes={'head':'we','tail':self.candidate['triple']['tail'],
                 'qualifier_status':{'condition':'not_stated'}}
        p=preview(self.candidate,changes)
        self.assertEqual(set(p['field_review_checklist']),{'head'})
        self.state.context['revision_previews']={p['preview_id']:p}
        wire,choices=planner_delivery.build(self.state,self.payload,self.tools)
        choice=next(c for c in choices if c['tool']=='propose_revision')
        raw={'choice_id':choice['choice_id'],'parameters':{'field_grounding':{
            'head':{'evidence_ids':['source'],'note':'we is the source actor.','reviewed_scope':None}}}}
        action=planner_delivery.project(raw,{'payload':wire})
        fields=validate_revision_action(action,self.candidate,{'items':[{'evidence_id':'source','anchor_valid':True}]})
        self.assertEqual(fields,{'head':['source']})
        self.assertEqual(action['arguments']['preview_id'],p['preview_id'])

    def test_program_binds_fixed_stop_code_and_target(self):
        wire,choices=planner_delivery.build(self.state,self.payload,self.tools)
        choice=next(c for c in choices if c['tool']=='finish_review')
        action=planner_delivery.project({'choice_id':choice['choice_id'],'parameters':{}},{'payload':wire})
        self.assertLessEqual(len(action['arguments']['stop_reason']),200)
        self.assertIn('Correct the actor',action['arguments']['unresolved_issues'][0])
        with self.assertRaises(ValueError):
            planner_delivery.project({'choice_id':choice['choice_id'],'parameters':{'target_issue':'fake'}},{'payload':wire})

    def test_focused_work_preserves_revision_chain_and_agent_selects_question(self):
        from review_agent.action_availability import required_budget,unavailable_reason
        self.state.context.update(resolution_snapshots_enabled=True,agent_resolution_policy={
            'reserve_revision_budget':True,'reserve_final_committee_calls':3,'reserve_revision_planner_calls':2})
        self.state.context['committee_members']=[{'id':str(x)} for x in range(3)]
        self.state.context['dispute_report']={'disputes':[{'dispute_id':'d','status':'open'}]}
        self.state.context['dispute_baseline']={'proposal_digest':'frozen'}
        budget=AgentBudget({'max_llm_calls_per_candidate':13,'total_timeout_seconds':60})
        need=required_budget('review_dispute',self.state)
        self.assertEqual(need['model_calls'],6);self.assertEqual(need['reserved_model_calls'],8)
        self.assertIn('insufficient',unavailable_reason('review_dispute',self.state,budget,{'review_dispute'}))
        self.state.context['agent_resolution_policy']['final_review_only']=True
        self.assertEqual(required_budget('review_dispute',self.state)['reserved_model_calls'],0)

    def test_truncated_planner_receipt_gets_one_distinct_repair_in_the_same_wire_contract(self):
        from unittest.mock import patch
        from tests.test_agent_resolution import DurablePlannerTests
        from review_agent.planner import LLMPlanner
        from review_agent.llm_clients import LLMResponse
        fixture=DurablePlannerTests('runTest');fixture.setUp();self.addCleanup(fixture.doCleanups)
        fixture.state.context['planner_delivery_version']=planner_delivery.VERSION
        fixture.payload={'available_tools':['inspect_ontology'],'valid_evidence_ids':[],
            'required_obligations':[],'unresolved_issues':[]}
        seen=[]
        def respond(payload):
            seen.append(payload)
            if len(seen)==1:return LLMResponse('{"choice_id":',finish_reason='length',input_tokens=10,output_tokens=4)
            choice=next(c for c in payload['legal_choices'] if c['tool']=='inspect_ontology')
            feedback=payload['correction_feedback']
            self.assertEqual(set(feedback['output_schema']['properties']),{'choice_id','parameters'})
            self.assertTrue(feedback['previous_attempt_id'])
            return LLMResponse({'choice_id':choice['choice_id'],'parameters':{'relation_id':None}},input_tokens=12,output_tokens=5)
        fixture.client._callable=respond
        planner=LLMPlanner(fixture.client,max_retries=1,max_output_tokens=4096,repository=fixture.repo)
        budget=AgentBudget({'max_llm_calls_per_candidate':4,'total_timeout_seconds':30})
        with patch.object(AgentState,'planner_input',return_value=fixture.payload):
            result=planner.next_action(fixture.state,budget,argument_schemas())
        self.assertEqual(result['status'],'ok',result)
        self.assertEqual(budget.usage['llm_calls'],2)
        self.assertEqual(len(seen),2)
        self.assertNotEqual(result['attempts'][0]['proposal_digest'],result['attempts'][1]['proposal_digest'])


if __name__=='__main__':unittest.main()
