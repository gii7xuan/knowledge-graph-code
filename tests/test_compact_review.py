from copy import deepcopy
import hashlib
import json
import unittest
from unittest.mock import patch

from review_agent import compact_review as compact, response_contract_v8 as v8
from review_agent.contracts import proposal_digest
from review_agent.llm_clients import LLMResponse
from review_agent.request_cache import validation_request_key
from review_agent.request_identity import semantic_request_key
from review_agent.validator_contracts import versions_for, prompt_for
from review_agent.validators import validator_payload, _judge_validator_once
from tests import test_field_spec as fixtures


class CompactReviewTests(unittest.TestCase):
    def setUp(self):
        fixture=fixtures.FieldSpecIntegrationTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        _,_,owner,audit,self.legacy=fixture.run_case(frequency=False)
        self.voter=owner.validators[0]
        self.raw=deepcopy(audit['votes'][0]['raw_response'])
        self.proposal=deepcopy(self.legacy)
        self.proposal.update(versions_for({'validator_contract_version':v8.CONTRACT_VERSION,
                                          'validator_prompt_version':compact.PROMPT_VERSION}))
        self.proposal['proposal_digest']=proposal_digest(self.proposal)

    def test_schema_compression_round_trips_every_constraint(self):
        schema=compact.compact_schema(v8.RESPONSE_SCHEMA)
        definitions=schema.pop('$defs')
        def expand(value):
            if isinstance(value,dict):
                if '$ref' in value:
                    return expand(definitions[value['$ref'].split('/')[-1]])
                return {key:expand(item) for key,item in value.items()}
            return [expand(item) for item in value] if isinstance(value,list) else value
        self.assertEqual(expand(schema),v8.RESPONSE_SCHEMA)
        self.assertLess(len(json.dumps(compact.compact_schema(v8.RESPONSE_SCHEMA))),len(json.dumps(v8.RESPONSE_SCHEMA)))

    def test_one_instruction_and_smaller_wire_with_unchanged_local_checks(self):
        with patch.object(self.voter['client'],'complete_json',return_value=LLMResponse(self.raw)) as call:
            result=_judge_validator_once(self.voter,self.proposal)
        self.assertEqual(result['response_status'],'ok',result)
        payload=call.call_args.args[0];options=call.call_args.kwargs
        self.assertNotIn('output_instruction',payload)
        self.assertNotIn(options['user_suffix'],options['system_prompt'])
        self.assertTrue(options['compact_json'])
        self.assertEqual(payload['field_spec'],self.legacy['field_spec'])
        self.assertEqual(payload['response_consistency_policy'],self.legacy['response_consistency_policy'])
        self.assertEqual(payload['output_template'],validator_payload(self.legacy,self.voter)['output_template'])
        old_payload=validator_payload(self.legacy,self.voter)
        old_size=len(prompt_for(self.legacy))+len(json.dumps(old_payload,ensure_ascii=False))+len(old_payload['output_instruction'])
        new_size=len(options['system_prompt'])+len(json.dumps(payload,ensure_ascii=False,separators=(',',':')))+len(options['user_suffix'])
        self.assertLess(new_size,old_size*.85)
        bad=deepcopy(self.raw);bad['dimensions']['counterevidence']['evidence_ids']=[]
        with patch.object(self.voter['client'],'complete_json',return_value=LLMResponse(bad)):
            self.assertEqual(_judge_validator_once(self.voter,self.proposal)['response_status'],'invalid_contract')

    def test_legacy_wire_unchanged_and_unknown_outcome_fence_shared(self):
        old=validator_payload(self.legacy,self.voter)
        self.assertEqual(old['output_contract'],v8.RESPONSE_SCHEMA)
        self.assertEqual(old['output_instruction'],v8.USER_SUFFIX)
        self.assertEqual(prompt_for(self.legacy),v8.SYSTEM_PROMPT)
        self.assertNotEqual(validation_request_key(self.voter,self.legacy),validation_request_key(self.voter,self.proposal))
        self.assertEqual(semantic_request_key('triple_review',self.voter,self.legacy),
                         semantic_request_key('triple_review',self.voter,self.proposal))
        self.assertEqual(hashlib.sha256(prompt_for(self.proposal).encode()).hexdigest(),self.proposal['prompt_hash'])
        self.proposal['prompt_hash']='tampered'
        self.proposal['proposal_digest']=proposal_digest(self.proposal)
        with self.assertRaisesRegex(ValueError,'prompt hash mismatch'):prompt_for(self.proposal)


if __name__=='__main__':unittest.main()
