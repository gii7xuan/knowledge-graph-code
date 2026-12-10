"""Fact/mapping decoupling and durable batch extension, using offline model fixtures."""
import copy
import unittest

from review_agent.contracts import fact_key_for
from review_agent.ontology_guard import OntologyGuard, load_snapshot
from review_agent.ontology_alignment import dispatch_alignment
from review_agent.llm_clients import MockLLMClient
from ontology_review.runtime import OntologyReviewRuntime
from ontology_review.publisher import OntologyPublisher
from tests import test_review_four_axes as four_axes
from tests.test_ontology_extension_agent import action


class GuardAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.guard = OntologyGuard(load_snapshot({'classes': {'C': {'id': 'C', 'label': 'device'}},
            'object_properties': {'R': {'id': 'R', 'label': 'connects', 'aliases': ['links'],
                'domain': ['C'], 'range': ['C']}}}))
        self.guard.batch_alignment = True

    def check(self, **changes):
        return self.guard.check({'head_type': 'C', 'tail_type': 'C', 'surface_relation': 'links', **changes})

    def test_unique_alias_and_missing_definition_are_nonblocking(self):
        result = self.check(relation_id='stale_id')
        self.assertEqual(result['status'], 'pass')
        self.assertEqual(result['relation_id'], 'R')
        self.assertEqual(result['mapping_status'], 'matched')
        self.assertIn('RELATION_DEFINITION_MISSING_WARNING', result['reason_codes'])

    def test_explicit_strict_flags_still_apply_with_batch_alignment(self):
        self.guard.require_explicit_mapping = True
        self.guard.require_relation_definition = True
        self.assertEqual(self.check()['reason_codes'], ['FORMAL_MAPPING_UNASSIGNED'])
        result = self.check(relation_id='R')
        self.assertEqual(result['status'], 'unknown')
        self.assertIn('RELATION_DEFINITION_UNAVAILABLE', result['reason_codes'])
        self.assertNotIn('RELATION_DEFINITION_MISSING_WARNING', result['reason_codes'])

    def test_unmapped_relation_does_not_depend_on_batch_dispatch(self):
        self.guard.batch_alignment = False
        result = self.check(surface_relation='regulates')
        self.assertEqual(result['mapping_status'], 'unmapped')
        self.assertEqual(result['unmapped_elements'], [{'kind': 'relation', 'value': 'regulates'}])

    def test_new_relation_and_new_type_are_gaps(self):
        self.assertEqual(self.check(surface_relation='regulates')['status'], 'unmapped')
        result = self.check(head_type='NewDevice')
        self.assertEqual(result['status'], 'unmapped')
        self.assertEqual(result['unmapped_elements'], [{'kind': 'head_type', 'value': 'NewDevice'}])

    def test_missing_type_and_property_kind_conflict_stay_blocked(self):
        self.assertEqual(self.check(head_type=None)['status'], 'unknown')
        self.assertEqual(self.check(tail_kind='literal')['status'], 'fail')


class BatchAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.f = four_axes.FourAxisIntegrationTests(methodName='runTest')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def review(self, **kwargs):
        c, _, o = self.f.run_case(version='validator_response_v8', **kwargs)
        o.config['mode'] = 'active'
        o.config['routing'] = {'auto_routing_enabled': True, 'auto_accept_enabled': True,
            'auto_revise_enabled': True, 'semantic_auto_reject_enabled': True, 'cold_start_fallback_enabled': True}
        result = o.audit_candidate(c['candidate_id'], 1, self.f.fixture.index)
        return c, result, o

    def dispatch(self, c, o):
        o.config['ontology_extension']['enabled'] = True
        return dispatch_alignment(o.repository, c['run_id'], o.config)

    def test_fact_pass_is_saved_and_batch_deduplicates_candidates_and_retries(self):
        c, result, o = self.review()
        self.assertEqual(result['decision'], 'pending_ontology_alignment', result)
        self.assertTrue(result['committed'])
        self.assertTrue(result['consensus']['fact_review_completed'])
        again = o.audit_candidate(c['candidate_id'], 1, self.f.fixture.index)
        other = copy.deepcopy(c)
        other['candidate_id'] += '_second'
        other['fact_key'] = fact_key_for(other)
        o.repository.add_candidate(other)
        o.audit_candidate(other['candidate_id'], 1, self.f.fixture.index)
        ids = self.dispatch(c, o)
        self.assertEqual(len(ids), 1)
        task = o.repository.extension_status(ids[0])
        self.assertEqual(len(task['subscriptions']), 2)
        self.assertEqual(task['proposed_changes']['gaps'][0]['frequency'], 2)
        self.assertEqual(self.dispatch(c, o), [])
        self.assertEqual(o.repository.get_candidate(c['candidate_id'])['workflow_state'], 'pending_ontology_alignment')
        self.assertEqual(o.repository.latest_decision(c['candidate_id'])['audit_id'], again['audit_id'])
        with o.repository.connect() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM ontology_gap_registry').fetchone()[0], 2)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM import_outbox WHERE candidate_id=?', (c['candidate_id'],)).fetchone()[0], 0)

    def test_unreviewed_facts_do_not_enter_alignment(self):
        _, result, _ = self.review(missing=True)
        self.assertNotEqual(result['decision'], 'pending_ontology_alignment')

    def test_weighted_fact_review_also_preserves_unmapped_candidate(self):
        _, result, _ = self.review(weighting={'mode': 'static'})
        self.assertEqual(result['decision'], 'pending_ontology_alignment', result)
        self.assertIsNone(result['required_human_action'])

    def test_two_fact_votes_preserve_unmapped_status_through_resolution_snapshot(self):
        from review_agent.input_delivery import LEAN_VERSION
        config = self.f.fixture.config
        config['consensus'].update(required_votes=2, minimum_distinct_families=2)
        config['review_input_delivery'] = LEAN_VERSION
        _, result, _ = self.review(missing=True, weighting={
            'mode': 'dynamic', 'version': 'axis_weighting_v2', 'min_available_mass': .6,
            'min_opinions': 2, 'min_families': 2, 'max_seat_weight': .49,
            'seat_weights': {'a': .36, 'b': .36, 'c': .28},
            'thresholds': {axis: .6 for axis in ('source', 'expression', 'mapping', 'scope')},
        })
        self.assertTrue(result['resolution_snapshot']['snapshot_id'])
        self.assertEqual(result['review_axes']['mapping']['status'], 'unmapped')
        self.assertEqual(result['decision'], 'pending_ontology_alignment')
        self.assertTrue(result['consensus']['fact_review_completed'])

    def test_contradicted_facts_do_not_enter_alignment(self):
        _, result, _ = self.review(semantic=True)
        self.assertNotEqual(result['decision'], 'pending_ontology_alignment')

    def test_definition_warning_is_queued_without_changing_guard_status(self):
        _, result, o = self.review(assigned_mapping=True, model_mapping='matched',
            missing_mapping_definition=True, mapping_preflight=True)
        self.assertEqual(result['guard']['status'], 'pass')
        self.assertEqual(result['decision'], 'auto_accept', result)
        self.assertNotIn('RELATION_DEFINITION_UNAVAILABLE', result['reason_codes'])
        with o.repository.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM ontology_gap_registry WHERE kind='definition'").fetchone()[0], 1)

    def test_batch_completion_dispatches_saved_gaps(self):
        from review_agent.batch import run_review_batch
        c, _, o = self.review()
        o.config['ontology_extension']['enabled'] = True
        state = run_review_batch(o.repository, c['run_id'], o.config, _worker_target=object())
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(len(state['ontology_alignment_tasks']), 1)

    def test_batch_extension_publishes_and_rebinds_to_a_reviewable_revision(self):
        c, _, o = self.review()
        extension = self.dispatch(c, o)[0]
        fixture = self.f.fixture
        runtime = OntologyReviewRuntime(o.repository, fixture.root, fixture.voters,
            MockLLMClient(fixture.plan, model_id='planner', model_family='planner'), o.config)
        reviewed = runtime.run(extension)
        self.assertEqual(reviewed['recommendation'], 'approve', reviewed)
        publisher = OntologyPublisher(o.repository, fixture.root, o.config)
        preview = publisher.preview(extension)
        published = publisher.publish(extension, {'expected_row_version': preview['expected_row_version'],
            'proposal_digest': preview['proposal_digest'], 'expected_base_release_id': preview['base_release_id'],
            'approved_by': 'fixture', 'reason': 'MOCK reviewed batch extension'})
        updated = o.repository.get_candidate(c['candidate_id'])
        self.assertEqual(updated['revision'], 2)
        self.assertTrue(updated['triple']['relation_id'])
        self.assertEqual(updated['workflow_state'], 'reaudit_required')
        self.assertTrue(published['reaudit_jobs'])
        with o.repository.connect() as connection:
            self.assertEqual(connection.execute('SELECT status FROM ontology_gap_registry').fetchone()[0], 'rebound')

    def test_human_fact_pass_survives_ontology_publication_without_a_second_fact_audit(self):
        from review_agent.feedback import FeedbackService
        c, result, o = self.review()
        cid = c['candidate_id']
        o.repository.update_audit_context(result['audit_id'], {'issue_history': [
            {'issue_id': 'model-revision', 'code': 'RELATION_MISMATCH', 'status': 'open', 'requires_revision': True},
        ]})
        current = o.repository.get_candidate(cid)
        saved = FeedbackService(o.repository).submit({
            'candidate_id': cid, 'revision': 1, 'expected_row_version': current['row_version'],
            'action': 'confirm', 'idempotency_key': 'fixture-human-fact',
            'spans': [{'quote': 'A regulates B.', 'occurrence': 1, 'role': 'support', 'note': 'Verified in the source.'}],
        })
        self.assertEqual(saved['candidate']['human_status'], 'confirmed')
        extension = self.dispatch(c, o)[0]
        fixture = self.f.fixture
        runtime = OntologyReviewRuntime(o.repository, fixture.root, fixture.voters,
            MockLLMClient(fixture.plan, model_id='planner', model_family='planner'), o.config)
        reviewed = runtime.run(extension)
        self.assertEqual(reviewed['recommendation'], 'approve', reviewed)
        publisher = OntologyPublisher(o.repository, fixture.root, o.config)
        preview = publisher.preview(extension)
        published = publisher.publish(extension, {'expected_row_version': preview['expected_row_version'],
            'proposal_digest': preview['proposal_digest'], 'expected_base_release_id': preview['base_release_id'],
            'approved_by': 'fixture', 'reason': 'MOCK reviewed batch extension'})
        updated = o.repository.get_candidate(cid)
        self.assertEqual(updated['revision'], 2)
        self.assertEqual(updated['human_status'], 'confirmed')
        self.assertEqual(o.repository.latest_decision(cid)['decision_id'], saved['event']['decision_id'])
        self.assertEqual(published['reaudit_jobs'], [])
        self.assertEqual(updated['import_status'], 'not_queued')

    def test_agent_can_retain_long_tail_without_publishing(self):
        c, result, o = self.review()
        extension = self.dispatch(c, o)[0]
        task = o.repository.extension_status(extension)
        key = task['proposed_changes']['gaps'][0]['gap_key']
        def planner(payload):
            if not runtime.state['full_schema_searched']:
                return action('search_existing_schema', query='regulates')
            if not runtime.state.get('open_gaps'):
                return action('retain_open_candidates', gap_key=key, reason='MOCK long-tail source expression')
            return action('finish_extension_review', stop_reason='MOCK preserved open fact')
        fixture = self.f.fixture
        runtime = OntologyReviewRuntime(o.repository, fixture.root, fixture.voters,
            MockLLMClient(planner, model_id='planner', model_family='planner'), o.config)
        result = runtime.run(extension)
        self.assertEqual(result['recommendation'], 'retain_open', result)
        current = o.repository.get_candidate(c['candidate_id'])
        self.assertEqual(current['revision'], 1)
        self.assertEqual(current['workflow_state'], 'pending_ontology_alignment')
        self.assertIsNone(current['pending_extension_id'])
        self.assertEqual(self.dispatch(c, o), [])


if __name__ == '__main__':
    unittest.main()
