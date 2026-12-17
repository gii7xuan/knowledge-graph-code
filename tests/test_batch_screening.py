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
from review_agent.batch_review import Prepared, SourcePackets, run_screening, settings
from review_agent.contracts import fact_key_for, sha256_json
from review_agent.llm_clients import LLMResponse, MockLLMClient
from review_agent.repository import ReviewRepository
from tests.test_source_candidate_v4 import ONTOLOGY, raw_candidate


def vote(cid, direction="valid", quote="A relates B."):
    return {"candidate_id": cid, "source_status": "supported" if direction == "valid" else "contradicted",
            "expression_status": "standard", "scope_status": "include",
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

    def test_resume_reuses_valid_receipt_after_candidate_commit_fails(self):
        first, second = self.install(self.candidate(0), self.candidate(1, head="C", tail="D"))
        def respond(payload):
            return {"results": [vote(c["candidate_id"], quote="A relates B." if c["head"] == "A" else "C relates D.")
                                for c in payload["candidates"]]}
        with patch.object(self.repo, "record_batch_screening", side_effect=RuntimeError("interrupted after provider response")):
            with self.assertRaisesRegex(RuntimeError, "interrupted after provider response"):
                self.screen([first, second], self.voters([respond] * 3))

        self.config["_resume_batch_namespace"] = "batch_fixture"
        voters = self.voters([respond] * 3)
        remaining, report = run_screening(self.repo, self.repo, self.manifest, self.config, settings(self.config),
            voters, [first], execution_id="resume_fixture", job_binding=None, force=True,
            cancelled=lambda: False, on_result=lambda *_: None)
        self.assertEqual(remaining, [])
        self.assertEqual(report["cached_rows"], 1)
        self.assertEqual(report["model_calls"], 0)
        self.assertEqual(self.repo.latest_decision(first["candidate_id"])["screening_verdict"], "valid")

    def test_high_risk_goes_directly_to_single_review(self):
        item, = self.install(self.candidate(0))
        self.config["cascade_routing"]["high_risk_relation_ids"] = ["R"]
        respond = lambda payload: {"results": [vote(candidate["candidate_id"]) for candidate in payload["candidates"]]}
        voters = self.voters([respond] * 3)
        remaining, report = self.screen([item], voters)
        self.assertEqual([len(v["client"].calls) for v in voters], [0, 0, 0])
        self.assertEqual(report["settled"], 0)
        self.assertEqual(report["low_risk_bypassed"], 1)
        self.assertEqual(remaining[0]["_batch_screening"]["reason"], "BATCH_LOW_RISK_GATE")
        self.assertIsNone(self.repo.latest_decision(item["candidate_id"]))

    def test_duplicate_needing_revision_keeps_its_own_review(self):
        parent, child = self.install(self.candidate(0), self.candidate(1))
        with self.repo.transaction(immediate=True) as connection:
            connection.execute("UPDATE candidates SET workflow_state='revision_required' WHERE candidate_id=?",
                               (child["candidate_id"],))
        child = self.repo.get_candidate(child["candidate_id"])

        def respond(payload):
            self.assertEqual([item["candidate_id"] for item in payload["candidates"]], [parent["candidate_id"]])
            return {"results": [vote(parent["candidate_id"], "invalid")]}

        remaining, report = self.screen([parent, child], self.voters([respond] * 3))
        self.assertEqual(report["settled"], 1)
        self.assertEqual(report["low_risk_bypassed"], 1)
        self.assertEqual([item["candidate_id"] for item in remaining], [child["candidate_id"]])
        self.assertIsNone(self.repo.latest_decision(child["candidate_id"]))

    def test_follow_up_seats_regroup_and_both_must_confirm_missing_support(self):
        items = self.install(*(self.candidate(i, head=f"A{i}") for i in range(20)))
        def initial(payload):
            return {"results": [
                vote(c["candidate_id"]) if int(c["head"][1:]) % 2 == 0
                else {**vote(c["candidate_id"], "invalid", quote=None),
                      "source_status": "insufficient", "expression_status": "revise"}
                for c in payload["candidates"]
            ]}

        def follow_up(payload):
            return {"results": [{**vote(c["candidate_id"], "invalid", quote=None),
                "source_status": "insufficient", "expression_status": "revise"} for c in payload["candidates"]]}

        voters = self.voters([follow_up, follow_up, initial])
        remaining, report = self.screen(items, voters)
        self.assertEqual(remaining, [])
        self.assertEqual(report["settled"], 20)
        self.assertEqual([report["tiers"][f"tier{t}"]["model_calls"] for t in (1, 2, 3)], [2, 1, 1])
        self.assertEqual(report["tiers"]["tier2"]["average_candidates_per_call"], 10)
        self.assertEqual(report["tiers"]["tier3"]["average_candidates_per_call"], 10)
        for item in items[1::2]:
            self.assertEqual(self.repo.latest_decision(item["candidate_id"])["review_tier"], "tier3_agreement")

    def test_admission_fallback_keeps_representative_and_observations(self):
        from review_agent.repository import UnprocessableEntityError
        self.config["ontology_guard"] = {"enabled": False}
        self.config["routing"].update(auto_routing_enabled=True, auto_accept_enabled=True)
        parent, child = self.install(self.candidate(0), self.candidate(1))
        def respond(payload):
            return {"results": [{**vote(c["candidate_id"]), "suggested_fix": "无需修改"}
                                for c in payload["candidates"]]}

        with patch.object(self.repo, "prepare_batch_admission", side_effect=UnprocessableEntityError("QUALIFIER_STATUS_UNKNOWN")):
            remaining, report = self.screen([parent, child], self.voters([respond] * 3))
        self.assertEqual([item["candidate_id"] for item in remaining], [parent["candidate_id"]])
        self.assertEqual(remaining[0]["_dedup_children"], [child])
        self.assertEqual(report["fallback"], 2)
        self.assertEqual(report["admission_fallback_reasons"], {"QUALIFIER_STATUS_UNKNOWN": 1})
        self.assertEqual(len(remaining[0]["_batch_screening"]["observations"]), 1)

    def test_batch_projection_normalizes_field_defaults_with_frozen_revisions(self):
        from schema.entity_registry import local_entity_id
        from to_neo4j.fact_projection import prepare

        self.config["ontology_guard"] = {"enabled": False}
        self.config["routing"].update(auto_routing_enabled=True, auto_accept_enabled=True)
        entity = self.candidate(0)
        literal = self.candidate(1, head="C", tail="D")
        for item, kind in ((entity, "unknown"), (literal, "literal")):
            item.update(fact_key_state="provisional", fact_key=f"provisional:{item['candidate_id']}:1")
            triple = item["triple"]
            triple.update(tail_kind=kind, tail_entity_id=None, datatype=None, value=None)
            triple["qualifiers"].update(polarity="unknown", modality="unknown", condition=" 无 ")
            triple["qualifier_status"].update(polarity="unknown", modality="unknown", condition="unknown")
        literal["triple"]["qualifiers"].update(polarity="negative", condition=" under load ")
        candidates = self.install(entity, literal)

        def respond(payload):
            return {"results": [vote(row["candidate_id"], quote="A relates B." if row["head"] == "A" else "C relates D.")
                                for row in payload["candidates"]]}

        remaining, report = self.screen(candidates, self.voters([respond] * 3))
        self.assertEqual(remaining, [])
        self.assertEqual(report["settled"], 2)
        for raw in (entity, literal):
            cid = raw["candidate_id"]
            self.assertEqual(self.repo.get_revision(cid, 1)["triple"], raw["triple"])
            desired = self.repo.current_admitted_contributions(cid)["desired"][0]
            triple = desired["candidate"]["triple"]
            graph = prepare(desired)
            self.assertEqual(graph["fact_key"], desired["admission"]["canonical_fact_key"])
            self.assertIsNone(triple["qualifiers"]["modality"])
            self.assertEqual(triple["qualifier_status"]["modality"], "not_stated")
            self.assertEqual(triple["qualifier_status"]["polarity"], "extracted")
            if raw is entity:
                self.assertEqual(graph["tail_kind"], "entity")
                self.assertEqual(graph["tail_key"], local_entity_id(raw["document_id"], raw["document_version"], "B"))
                self.assertEqual(triple["qualifiers"]["polarity"], "positive")
                self.assertEqual(triple["qualifier_status"]["condition"], "not_stated")
            else:
                self.assertEqual(graph["tail_kind"], "literal")
                self.assertEqual(json.loads(graph["literal_json"])["value"], "D")
                self.assertEqual(triple["qualifiers"]["polarity"], "negative")
                self.assertEqual(triple["qualifiers"]["condition"], "under load")

    def test_batch_projection_preserves_explicit_unsupported_modality(self):
        self.config["ontology_guard"] = {"enabled": False}
        self.config["routing"].update(auto_routing_enabled=True, auto_accept_enabled=True)
        item = self.candidate(0)
        item.update(fact_key_state="provisional", fact_key=f"provisional:{item['candidate_id']}:1")
        item["triple"].update(tail_kind="proposition", tail_entity_id=None)
        item["triple"]["qualifiers"]["modality"] = "must_not"
        item["triple"]["qualifier_status"]["modality"] = "unknown"
        candidate, = self.install(item)
        respond = lambda payload: {"results": [vote(row["candidate_id"]) for row in payload["candidates"]]}

        remaining, report = self.screen([candidate], self.voters([respond] * 3))
        self.assertEqual(len(remaining), 1)
        self.assertNotIn("TAIL_KIND_UNSUPPORTED", report["admission_fallback_reasons"])
        self.assertNotIn("ENTITY_IDENTITY_UNVERIFIED", report["admission_fallback_reasons"])
        self.assertEqual(report["admission_fallback_reasons"]["MODALITY_UNKNOWN_OR_UNSUPPORTED"], 1)
        self.assertIsNone(self.repo.latest_decision(item["candidate_id"]))

    def test_batch_admits_event_and_proposition_tails_without_changing_source_revisions(self):
        from review_agent.admission import admitted_candidate
        from schema.entity_registry import local_entity_id
        from to_neo4j.fact_projection import prepare

        self.config["ontology_guard"] = {"enabled": False}
        self.config["routing"].update(auto_routing_enabled=True, auto_accept_enabled=True)
        event, proposition = self.candidate(0), self.candidate(1, head="C", tail="D")
        for item, kind in ((event, "event"), (proposition, "proposition")):
            item["triple"].update(tail_kind=kind, tail_entity_id=None)
            item["fact_key_state"] = "provisional"
            item["fact_key"] = fact_key_for(item)
        candidates = self.install(event, proposition)

        def respond(payload):
            return {"results": [vote(row["candidate_id"], quote="A relates B." if row["head"] == "A" else "C relates D.")
                                for row in payload["candidates"]]}

        remaining, report = self.screen(candidates, self.voters([respond] * 3))
        self.assertEqual(remaining, [])
        self.assertEqual(report["settled"], 2)
        for item in (event, proposition):
            cid = item["candidate_id"]
            state = self.repo.current_admitted_contributions(cid)
            self.assertEqual(state["admission_reasons"], [])
            desired = state["desired"][0]
            graph = prepare(desired)
            self.assertEqual(graph["tail_kind"], item["triple"]["tail_kind"])
            self.assertEqual(graph["tail_key"], local_entity_id(item["document_id"], item["document_version"], item["triple"]["tail"]))
            self.assertIsNone(graph["literal_key"])
            self.assertFalse(graph["direct_edge"])
            self.assertEqual(self.repo.get_revision(cid, 1)["triple"], item["triple"])

        # Project immutable rows through the single-review path with the same subject and predicate.
        policy = {"ontology_guard_enabled": False}
        fields = {"normalized_relation": "relates"}
        other_event = {**event, "triple": {**event["triple"], "tail": "D"}}
        same_text_proposition = {**event, "triple": {**event["triple"], "tail_kind": "proposition"}}
        projected = [admitted_candidate(item, policy, fields) for item in (event, other_event, same_text_proposition)]
        self.assertTrue(all(item["triple"]["tail_entity_id"] for item in projected))
        self.assertEqual(len({item["fact_key"] for item in projected}), 3)

    def test_packed_groups_keep_distinct_sources_and_the_character_limit(self):
        first, second = self.candidate(0), self.candidate(1, head="C", tail="D")
        items = [Prepared(first, 0, 12, "section1", 0, True),
                 Prepared(second, 13, 25, "section2", 1, True)]
        self.config["batch_review"].update(group_by="section_id", max_evidence_chars_per_batch=8000)
        source = SourcePackets(self.manifest, settings(self.config))
        self.assertEqual(source.groups(items), [[items[0]], [items[1]]])
        self.assertEqual(source.groups(items, cross_section=True), [items])
        self.config["batch_review"]["group_by"] = "packed"
        source = SourcePackets(self.manifest, settings(self.config))
        self.assertEqual(source.groups(items), [items])
        packet = source.payload(items)
        self.assertEqual(len({row["source_id"] for row in packet["candidates"]}), 2)
        self.assertEqual(set(accepted_rows([vote(first["candidate_id"]), vote(second["candidate_id"])], packet)),
                         {first["candidate_id"]})
        source.limit = 23
        self.assertEqual(source.groups(items), [[items[0]], [items[1]]])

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

    def test_open_synonyms_share_screening_and_project_one_fact(self):
        self.config.update(ontology_guard={"enabled": False}, synonym_normalization={"enabled": True})
        self.config["routing"].update(auto_routing_enabled=True, auto_accept_enabled=True)
        first, second = self.candidate(0), self.candidate(1)
        for candidate, surface in [(first, "由...组成"), (second, "由…构成")]:
            candidate.update(fact_key_state="provisional")
            candidate["triple"].update(relation_id=None, relation_semantic_hash=None, surface_relation=surface)
            candidate["fact_key"] = fact_key_for(candidate)
        candidates = self.install(first, second)
        with self.repo.transaction(immediate=True) as connection:
            connection.executemany("UPDATE candidates SET workflow_state=? WHERE candidate_id=?", [
                ("reaudit_required", first["candidate_id"]),
                ("awaiting_ontology_review", second["candidate_id"]),
            ])
        candidates = [self.repo.get_candidate(item["candidate_id"]) for item in candidates]

        def respond(payload):
            self.assertNotIn("ontology", payload)
            self.assertEqual(len(payload["candidates"]), 1)
            self.assertNotIn("ontology_relation", payload["candidates"][0])
            return {"results": [vote(payload["candidates"][0]["candidate_id"])]}

        remaining, report = self.screen(candidates, self.voters([respond] * 3))
        self.assertEqual(remaining, [])
        self.assertEqual(report["model_calls"], 1)
        self.assertEqual(report["deduplicated"], 1)

        from to_neo4j.fact_projection import prepare
        projections = []
        for candidate in candidates:
            cid = candidate["candidate_id"]
            self.assertEqual(self.repo.latest_decision(cid)["decision"], "auto_accept")
            current = self.repo.get_candidate(cid)["triple"]
            self.assertEqual(current["surface_relation"], candidate["triple"]["surface_relation"])
            self.assertEqual(current["normalized_relation"], "组成")
            self.assertEqual(current["normalization_source"], "project_synonym")
            state = self.repo.current_admitted_contributions(cid)
            self.assertEqual(state["admission_reasons"], [])
            contribution = deepcopy(state["desired"][0])
            for key in ("ontology_release_id", "ontology_version", "profile_hash"):
                contribution["candidate"].pop(key, None)
            projected = prepare(contribution)
            self.assertEqual(projected["ontology_version"], "open_schema")
            projections.append(projected)
        self.assertEqual({v["fact_key"] for v in projections}, {projections[0]["fact_key"]})
        self.assertEqual({v["relation_id"] for v in projections}, {"组成"})
        self.assertEqual({v["relation_semantic_hash"] for v in projections}, {projections[0]["relation_semantic_hash"]})

    def test_normalizer_prefers_project_terms_and_uses_book_aliases_before_open_surface(self):
        from review_agent.synonym_normalizer import normalizer_for
        self.ontology["synonym_mapping"] = {"引发": "R", "独有谓词": "R"}
        self.ontology["object_properties"]["R"].update(label="触发", aliases=["可触发"])
        ontology_path = self.folder / "aliases.json"
        ontology_path.write_text(json.dumps(self.ontology), encoding="utf-8")
        normalizer = normalizer_for({}, ontology_path.resolve())
        self.assertEqual(normalizer.normalize_relation(" 引发 "), ("导致", "project_synonym"))
        self.assertEqual(normalizer.normalize_relation("独有谓词"), ("触发", "book_ontology_alias"))
        self.assertEqual(normalizer.normalize_relation("可触发"), ("触发", "book_ontology_alias"))
        self.assertEqual(normalizer.normalize_relation(" ＯＰＥＮ　relation "), ("open relation", "open_surface"))

    def test_uncertain_open_relation_reaches_standard_review(self):
        self.config["ontology_guard"] = {"enabled": False}
        candidate = self.candidate(0)
        candidate["triple"]["relation_id"] = None
        candidate["fact_key"] = fact_key_for(candidate)
        item, = self.install(candidate)

        def respond(payload):
            return {"results": [{**vote(c["candidate_id"]), "source_status": "insufficient",
                                "verdict": "uncertain"} for c in payload["candidates"]]}

        remaining, report = self.screen([item], self.voters([respond] * 3))
        self.assertEqual(report["settled"], 0)
        self.assertEqual(remaining[0]["candidate_id"], item["candidate_id"])
        self.assertEqual(len(remaining[0]["_batch_screening"]["observations"]), 3)
        self.assertIsNone(self.repo.latest_decision(item["candidate_id"]))

    def test_single_review_admits_open_relation_without_ontology_payload(self):
        from review_agent.open_review import PROMPT_VERSION
        from review_agent.orchestrator import ReviewOrchestrator
        from review_agent.response_contract_v8 import CHECK_NAMES

        candidate = self.candidate(0)
        candidate["triple"].update(relation_id=None, relation_semantic_hash=None, surface_relation=" ＲＥＬＡＴＥＳ ")
        candidate["fact_key_state"] = "provisional"
        candidate["fact_key"] = fact_key_for(candidate)
        duplicate = self.candidate(1)
        duplicate.update(triple=deepcopy(candidate["triple"]), fact_key_state="provisional")
        duplicate["fact_key"] = fact_key_for(duplicate)
        item, child = self.install(candidate, duplicate)
        def respond(payload):
            from review_agent.input_delivery import unpack
            payload = unpack(payload)
            self.assertNotIn("ontology_context", payload)
            self.assertNotIn("mapping_preflight", payload)
            self.assertNotIn("ontology_check", payload)
            self.assertNotIn("relation_id", payload["candidate"]["triple"])
            self.assertNotIn("relation_id", payload["field_standardization"]["original_expression"])
            self.assertNotIn("mapping", {t["check"] for t in payload.get("claim_review_context", {}).get("targets", [])})
            eid = payload["evidence"][0]["evidence_id"]
            dimensions = {check: {"status": "pass", "evidence_ids": [eid], "note": "Source confirms the claim."}
                          for check in CHECK_NAMES if check != "mapping"}
            dimensions["triple_support"]["status"] = "supported"
            dimensions["knowledge_scope"]["status"] = "general"
            return {"dimensions": dimensions, "expression_findings": [],
                    "evidence_assessments": [{"evidence_id": eid, "role": "support", "note": "Direct statement."}],
                    "primary_evidence_ids": [eid], "counterevidence_reviewed_ids": [],
                    "requested_context": None, "suggested_revision": None}

        config = {"mode": "active", "ontology_guard": {"enabled": False}, "mapping_preflight": {"enabled": True},
                  "synonym_normalization": {"enabled": True}, "memory": {"enabled": False},
                  "validator_contract_version": "validator_response_v8",
                  "consensus": {"committee_size": 3, "required_votes": 3, "minimum_distinct_families": 3},
                  "routing": {"auto_routing_enabled": True, "auto_accept_enabled": True, "cold_start_fallback_enabled": True}}
        production = json.loads(Path("config/review_agent.json").read_text(encoding="utf-8"))
        config.update({key: production[key] for key in ("review_input_delivery", "review_evidence_selection",
                       "vote_weighting", "dispute_review", "scope_policy", "validator_prompt_version", "ontology_guard")})
        orchestrator = ReviewOrchestrator(self.repo, None, self.voters([respond] * 3), config=config)
        result = orchestrator.audit_candidate(item["candidate_id"], item["revision"], self.index)
        audit = self.repo.get_audit(item["candidate_id"], result["audit_id"])
        self.assertEqual(audit["rounds"][0]["prompt_version"], PROMPT_VERSION)
        self.assertEqual([v["response_status"] for v in audit["votes"]], ["ok"] * 3, audit["votes"])
        self.assertEqual(result["decision"], "auto_accept", (result["reason_codes"], result.get("admission")))
        self.assertEqual(result["review_axes"]["mapping"]["status"], "not_applicable")
        state = self.repo.current_admitted_contributions(item["candidate_id"])
        self.assertEqual(state["admission_reasons"], [])
        self.assertEqual(state["desired"][0]["candidate"]["triple"]["normalized_relation"], "relates")
        from review_agent.duplicate_review import reuse_single_review
        parent = self.repo.latest_decision(item["candidate_id"])
        child_audit = reuse_single_review(self.repo, child, self.repo.get_revision(item["candidate_id"]),
            parent, job_binding=None, execution_id="duplicate_reuse_fixture")
        self.assertTrue(child_audit)
        self.assertEqual(self.repo.get_audit(child["candidate_id"], child_audit)["votes"], [])
        child_state = self.repo.current_admitted_contributions(child["candidate_id"])
        self.assertEqual(child_state["admission_reasons"], [])
        self.assertEqual(child_state["desired"][0]["candidate"]["fact_key"],
                         state["desired"][0]["candidate"]["fact_key"])

    def test_quote_matching_reanchors_whitespace_but_rejects_ambiguity(self):
        row = vote("candidate", quote="A relates B.")
        payload = {"sources": [{"source_id": "s", "text": "A\r\n  relates B."}],
                   "candidates": [{"candidate_id": "candidate", "source_id": "s"}]}
        self.assertEqual(accepted_rows([row], payload)["candidate"]["evidence_quote"], "A\r\n  relates B.")
        payload["sources"][0]["text"] += " A\trelates B."
        self.assertEqual(accepted_rows([row], payload), {})

    def test_manual_acceptance_of_open_relation_preserves_the_source_revision(self):
        from review_agent.feedback import FeedbackService
        candidate = self.candidate(0)
        triple = candidate["triple"]
        triple.update(relation_id=None, relation_semantic_hash=None, surface_relation="  Relates  ")
        candidate["fact_key_state"] = "provisional"
        candidate["fact_key"] = fact_key_for(candidate)
        item, = self.install(candidate)
        config = {"ontology_guard": {"enabled": False}, "synonym_normalization": {"enabled": True}}
        result = FeedbackService(self.repo, config=config).submit({
            "candidate_id": item["candidate_id"], "revision": 1, "expected_row_version": item["row_version"],
            "idempotency_key": "open-human-accept", "action": "accept",
            "scope_review": {"knowledge_scope": "general", "expression_status": "faithful",
                             "note": "The statement expresses reusable knowledge."},
            "spans": [{"quote": "A relates B.", "role": "support", "note": "Original statement confirms the fact."}],
        })
        self.assertEqual(result["candidate"]["triple"]["normalized_relation"], "relates")
        self.assertNotIn("normalized_relation", self.repo.get_revision(item["candidate_id"], 1)["triple"])
        self.assertEqual(len(self.repo.current_admitted_contributions(item["candidate_id"])["desired"]), 1)

    def test_durable_worker_dispatches_the_v2_batch_contract(self):
        from unittest.mock import Mock
        from review_agent.batch_protocol import TASK_TYPE, VERSION, RESPONSE_SCHEMA
        from review_agent.output_structure import resolve_profile
        from review_agent.request_pool import POOL_SUPPORTED_TASK_TYPES
        from review_agent.request_worker import execute
        self.assertIn(TASK_TYPE, POOL_SUPPORTED_TASK_TYPES)
        client = MockLLMClient(lambda packet: {"results": [vote("candidate")]}, model_id="mock", model_family="mock")
        slot = {"id": "judge_c", "model_id": "mock", "model_family": "mock", "model_identity": "mock"}
        repo = Mock()
        repo.service_pause.return_value = None
        repo.request_attempt.return_value = {"state": "running", "deadline_at": float("inf"), "started_at": 0,
            "metadata": {"service_key": "synthetic", "proposal": {"batch_id": "batch",
                "input": {"version": VERSION, "sources": [{"source_id": "source", "text": "A relates B."}],
                          "candidates": [{"candidate_id": "candidate", "source_id": "source"}]},
                "output_transport": resolve_profile({**slot, "client": client}, {}, RESPONSE_SCHEMA)}}}
        with (patch("review_agent.request_worker.ReviewRepository", return_value=repo),
              patch("review_agent.request_worker.OpenAICompatibleClient", return_value=client)):
            execute({"database": "synthetic", "attempt_id": "attempt", "client": {}, "voter": slot,
                     "max_output_tokens": 512, "task_type": TASK_TYPE, "owner": "owner"})
        saved_vote = repo.finish_request_attempt.call_args.args[2]
        self.assertEqual(saved_vote["response_status"], "ok")
        self.assertEqual(saved_vote["usable_results"], {"candidate": vote("candidate")})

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
