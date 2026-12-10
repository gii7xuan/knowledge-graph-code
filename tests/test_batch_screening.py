"""Exercise grouped review, fallback and durable evidence with synthetic fixtures."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from document.hierarchy_index import build_document_index, persist_document_index, split_markdown_text
from extract_triplets.candidate_contract import normalize_candidate
from extract_triplets.pipeline_v4 import source_scope
from review_agent.batch import run_review_batch
from review_agent.batch_protocol import accepted_rows, _response_rows
from review_agent.batch_review import run_screening, settings
from review_agent.contracts import fact_key_for, sha256_json
from review_agent.llm_clients import LLMResponse, MockLLMClient
from review_agent.repository import ReviewRepository
from tests.test_source_candidate_v4 import ONTOLOGY, raw_candidate


def vote(cid, direction="valid", quote="A relates B."):
    return {"candidate_id": cid, "source_status": "supported" if direction == "valid" else "contradicted",
            "expression_status": "standard", "mapping_status": "valid", "scope_status": "include",
            "verdict": direction, "confidence": .98, "evidence_quote": quote, "suggested_fix": None,
            "reason_codes": []}


class BatchScreeningTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path("runs/_test_batch_screening") / uuid4().hex
        self.folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.folder)
        self.index = build_document_index(split_markdown_text("A relates B. C relates D.", "doc", 400, 20))
        self.ontology = deepcopy(ONTOLOGY)
        self.ontology["object_properties"]["R"]["definition"] = "A test relation between devices."
        self.version = sha256_json(self.ontology)
        self.binding = {"ontology_release_id": "release_fixture", "ontology_version": self.version,
                        "profile_hash": "profile_fixture"}
        persist_document_index(self.index, self.folder / "source.json")
        ontology_file = self.folder / "ontology.json"
        ontology_file.write_text(json.dumps(self.ontology), encoding="utf-8")
        self.manifest = {"run_id": "run", "document_path": str(self.folder / "source.json"),
                         "document_id": self.index["document_id"], "source_hash": self.index["document_version"],
                         "source_index_hash": self.index["index_content_hash"],
                         "ontology_path": str(ontology_file), "ontology_hash": self.version, **self.binding,
                         "candidate_contract_version": "extraction_candidate_v4", "mode": "active"}
        self.repo = ReviewRepository(self.folder / "db.sqlite")
        self.repo.initialize()
        self.config = {"mode": "active", "batch_review": {"enabled": True},
                       "prefilter": {"enabled": True, "deduplicate_canonical": True},
                       "routing": {"semantic_auto_reject_enabled": True},
                       "cascade_routing": {"enabled": True, "audit_sample_rate": 0},
                       "budget": {"max_parallel_batches": 2, "batch_per_call_timeout_seconds": 4}}

    def candidate(self, n, head="A", tail="B"):
        raw = raw_candidate(head, tail)
        raw.update(head_type_candidate="C", tail_type_candidate="C", relation_id_candidate="R")
        return normalize_candidate(raw, index=self.index, scope=source_scope(self.index, self.index["chunks"][0]),
            ontology=self.ontology, release_binding=self.binding, run_id="run", ordinal=n, prompt_hash="prompt")

    def install(self, *candidates):
        self.repo.register_v4_run(self.manifest, candidates)
        return [self.repo.get_candidate(c["candidate_id"]) for c in candidates]

    @staticmethod
    def voters(callbacks):
        return [{"id": f"judge_{slot}", "model_id": slot, "model_family": slot, "model_identity": slot,
                 "client": MockLLMClient(callback, model_id=slot, model_family=slot)}
                for slot, callback in zip(("a", "b", "c"), callbacks)]

    def screen(self, candidates, voters):
        return run_screening(self.repo, self.repo, self.manifest, self.config, settings(self.config),
            voters, candidates, execution_id="batch_fixture", job_binding=None, force=True,
            cancelled=lambda: False, on_result=lambda *_: None)

    def test_workbench_batch_entrypoint_preserves_dedup_provenance_and_admission(self):
        rejected = self.candidate(2, head="……")
        rejected["triple"]["head_type"] = None
        rejected["fact_key"] = fact_key_for(rejected)
        sample, duplicate, noise = self.install(self.candidate(0), self.candidate(1), rejected)
        def respond(payload):
            self.assertEqual(len(payload["sources"]), 1)
            return {"results": [vote(candidate["candidate_id"]) for candidate in payload["candidates"]]}
        voters = self.voters([respond] * 3)
        with (patch("review_agent.cli._configured_validators", return_value=voters),
              patch("review_agent.batch.configured_members", return_value=voters)):
            result = run_review_batch(self.repo, "run", self.config,
                                      candidate_ids=[c["candidate_id"] for c in (sample, duplicate, noise)], force=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["screening"]["model_calls"], 1)
        self.assertEqual(result["screening"]["deduplicated"], 1)
        self.assertEqual(result["screening"]["prefilter_rejected"], 1)
        self.assertEqual(result["completed"], 3)
        decisions = [self.repo.latest_decision(c["candidate_id"]) for c in (sample, duplicate)]
        self.assertEqual({d["decision"] for d in decisions}, {"manual_review"})
        self.assertEqual({d["review_tier"] for d in decisions}, {"tier1_fast_accept"})
        child = next(d for d in decisions if d["dedup_parent_candidate_id"])
        self.assertIn(child["dedup_parent_audit_id"], {d["audit_id"] for d in decisions})
        self.assertFalse(child["independent_review_completed"])
        self.assertEqual(self.repo.latest_decision(noise["candidate_id"])["decision"], "auto_reject")
        with self.repo.connect() as connection:
            self.assertFalse(connection.execute("SELECT 1 FROM import_outbox").fetchone())

    def test_truncation_retries_only_missing_id_and_preserves_finished_vote(self):
        first, second = self.install(self.candidate(0), self.candidate(1, head="C", tail="D"))
        calls = []
        def partial(payload):
            ids = [c["candidate_id"] for c in payload["candidates"]]
            calls.append(ids)
            if len(ids) > 1:
                return LLMResponse('{"results":[' + json.dumps(vote(ids[0])) + ',{"candidate_id":', finish_reason="length")
            return {"results": [vote(ids[0], quote="C relates D.")]}
        voters = self.voters([partial] * 3)
        remaining, report = self.screen([first, second], voters)
        self.assertEqual(remaining, [])
        self.assertEqual(report["model_calls"], 2)
        self.assertEqual(calls, [[first["candidate_id"], second["candidate_id"]], [second["candidate_id"]]])
        self.assertEqual(report["split_requests"], 1)

    def test_high_risk_forces_second_review_and_falls_back_with_review_trace(self):
        item, = self.install(self.candidate(0))
        self.config["cascade_routing"]["high_risk_relation_ids"] = ["R"]
        respond = lambda payload: {"results": [vote(candidate["candidate_id"]) for candidate in payload["candidates"]]}
        voters = self.voters([respond] * 3)
        remaining, report = self.screen([item], voters)
        self.assertEqual([len(v["client"].calls) for v in voters], [1, 0, 1])
        self.assertEqual(report["settled"], 0)
        self.assertEqual(len(remaining[0]["_batch_screening"]["observations"]), 2)
        self.assertIsNone(self.repo.latest_decision(item["candidate_id"]))

    def test_sample_disagreement_is_reported_and_falls_back(self):
        item, = self.install(self.candidate(0))
        self.config["cascade_routing"]["audit_sample_rate"] = 1
        def from_direction(direction):
            return lambda payload: {"results": [vote(c["candidate_id"], direction) for c in payload["candidates"]]}
        voters = self.voters([from_direction("invalid"), from_direction("valid"), from_direction("valid")])
        remaining, report = self.screen([item], voters)
        self.assertEqual(report["sample_checked"], 1)
        self.assertEqual(report["sample_agreement"], 0)
        self.assertTrue(report["sample_alert"])
        self.assertEqual(len(remaining), 1)

    def test_two_source_votes_can_handoff_unresolved_mapping_without_admission(self):
        self.config["ontology_guard"] = {"require_explicit_mapping": True}
        candidate = self.candidate(0)
        candidate["triple"]["relation_id"] = None
        candidate["fact_key"] = fact_key_for(candidate)
        item, = self.install(candidate)
        def respond(payload):
            return {"results": [{**vote(c["candidate_id"]), "mapping_status": "unmapped", "verdict": "uncertain"}
                                for c in payload["candidates"]]}
        voters = self.voters([respond] * 3)
        remaining, report = self.screen([item], voters)
        self.assertEqual(remaining, [])
        self.assertEqual(report["mapping_review"], 1)
        decision = self.repo.latest_decision(item["candidate_id"])
        self.assertEqual(decision["workflow_state"], "mapping_review")
        self.assertEqual(len(decision["batch_observations"]), 2)
        self.assertFalse(decision["independent_review_completed"])

    def test_relaxed_mapping_sends_screened_fact_to_standard_review(self):
        candidate = self.candidate(0)
        candidate["triple"]["relation_id"] = None
        candidate["fact_key"] = fact_key_for(candidate)
        item, = self.install(candidate)

        def respond(payload):
            return {"results": [{**vote(c["candidate_id"]), "mapping_status": "unmapped", "verdict": "uncertain"}
                                for c in payload["candidates"]]}

        remaining, report = self.screen([item], self.voters([respond] * 3))
        self.assertEqual(report["mapping_review"], 0)
        self.assertEqual(remaining[0]["candidate_id"], item["candidate_id"])
        self.assertEqual(len(remaining[0]["_batch_screening"]["observations"]), 2)
        self.assertIsNone(self.repo.latest_decision(item["candidate_id"]))

    def test_duplicate_wire_ids_and_unfrozen_quotes_are_ignored(self):
        raw = {"results": [vote("first"), vote("first"), vote("second", quote="invented")]}
        payload = {"sources": [{"source_id": "s1", "text": "A relates B."}],
                   "candidates": [{"candidate_id": key, "source_id": "s1"} for key in ("first", "second")]}
        self.assertEqual(accepted_rows(_response_rows(raw, False), payload), {})

    def test_unknown_provider_outcome_records_interruption_without_resending(self):
        item, = self.install(self.candidate(0))
        voters = self.voters([lambda _: None] * 3)
        with patch("review_agent.batch_review.judge_typed",
                   return_value={"outcome_unknown": True, "request_key": "unsettled", "actual_calls": 1}) as invoke:
            remaining, report = self.screen([item], voters)
        self.assertEqual(remaining, [])
        self.assertEqual(report["settled"], 0)
        self.assertEqual(invoke.call_count, 1)
        audit = self.repo.get_audit(item["candidate_id"])
        self.assertEqual(audit["status"], "interrupted")
        self.assertEqual(audit["context"]["execution_failure"]["request_key"], "unsettled")
