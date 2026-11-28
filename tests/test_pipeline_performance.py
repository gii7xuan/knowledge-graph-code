"""Offline invariants for concurrent extraction, budgets and safe resumption."""
import json
import shutil
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from document.hierarchy_index import build_document_index, split_markdown_text
from extract_triplets.pipeline_v4 import extract_candidates, extract_source_scope, source_scope
from llm_runtime import JsonCheckpoint, RequestGate, fingerprint, performance_options
from ontologyBuild import pipeline, ontology_candidate
from ontologyBuild.config import OntologyPipelineConfig
from tests.test_source_candidate_v4 import ONTOLOGY, raw_candidate


class ConcurrentClient:
    def __init__(self, callback=None, delay=0.01):
        self.chat = SimpleNamespace(completions=self)
        self.base_url = "https://fixture.invalid/v1"
        self.calls, self.active, self.peak = [], 0, 0
        self.lock = threading.Lock()
        self.callback, self.delay = callback, delay

    def create(self, **kwargs):
        with self.lock:
            self.calls.append(kwargs)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            source = json.loads(kwargs["messages"][1]["content"])
            payload = self.callback(source) if self.callback else {
                "triplets": [raw_candidate(quote=source["core_text"].strip())],
                "coverage_status": "complete_for_supplied_scope"}
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)), finish_reason="stop")],
                                   model="fixture", id="response", usage=None)
        finally:
            with self.lock:
                self.active -= 1


class PipelinePerformanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1] / "runs" / "_test_pipeline_performance" / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root)

    def index(self, count=8):
        text = "\n".join(f"# Section {number}\nA{number} relates B{number}." for number in range(count))
        return build_document_index(split_markdown_text(text, "fixture", 600, 0))

    def extract(self, index, client, **settings):
        return extract_candidates(index, ONTOLOGY, {"ontology_version": "v1"}, llm_client=client,
                                  model=settings.pop("model", "fixture"), run_id="run_fixture", settings=settings)

    def test_parallel_requests_and_candidate_identities_match_serial_merge(self):
        index = self.index(12)
        serial = self.extract(index, ConcurrentClient(), max_workers=1)
        client = ConcurrentClient()
        concurrent = self.extract(index, client, max_workers=4)
        self.assertGreater(client.peak, 1)
        self.assertLessEqual(client.peak, 4)
        self.assertEqual(serial["candidates"], concurrent["candidates"])
        self.assertEqual([e["scope"] for e in serial["requests"]], [e["scope"] for e in concurrent["requests"]])

    def test_concurrent_budget_is_never_exceeded(self):
        client = ConcurrentClient()
        result = self.extract(self.index(20), client, max_workers=8, max_model_calls=5)
        self.assertEqual(len(client.calls), 5)
        self.assertEqual(result["model_calls"], 5)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(sum(e["status"] == "not_requested_budget" for e in result["requests"]), 15)

    def test_partial_run_resumes_completed_chunks_and_preserves_identities(self):
        index = self.index(8)
        directory = str(self.root / "checkpoints")
        first = self.extract(index, ConcurrentClient(), max_workers=1, max_model_calls=3, checkpoint_dir=directory)
        self.assertEqual(first["model_calls"], 3)
        resumed = self.extract(index, ConcurrentClient(), max_workers=4, checkpoint_dir=directory)
        fresh = self.extract(index, ConcurrentClient(), max_workers=1)
        self.assertEqual(resumed["model_calls"], 5)
        self.assertEqual(resumed["resumed_scopes"], 3)
        self.assertEqual(resumed["intake_metrics"]["model_request_count"], 5)
        self.assertEqual(resumed["intake_metrics"]["checkpoint_reused_request_count"], 3)
        self.assertEqual(resumed["candidates"], fresh["candidates"])
        self.assertEqual(resumed["status"], "completed_for_selected_policy")

    def test_checkpoint_invalidates_model_source_ontology_and_resume_flag(self):
        directory = str(self.root / "checkpoints")
        index = self.index(1)
        self.extract(index, ConcurrentClient(), checkpoint_dir=directory)
        self.assertEqual(self.extract(index, ConcurrentClient(), checkpoint_dir=directory)["model_calls"], 0)
        self.assertEqual(self.extract(index, ConcurrentClient(), model="changed", checkpoint_dir=directory)["model_calls"], 1)
        self.assertEqual(self.extract(self.index(2), ConcurrentClient(), checkpoint_dir=directory)["model_calls"], 2)
        self.assertEqual(self.extract(index, ConcurrentClient(), checkpoint_dir=directory, resume_from_checkpoint=False)["model_calls"], 1)
        result = extract_candidates(index, {**ONTOLOGY, "domain": "changed"}, {}, llm_client=ConcurrentClient(), model="fixture",
                                    run_id="run_fixture", settings={"checkpoint_dir": directory})
        self.assertEqual(result["model_calls"], 1)

    def test_split_children_run_concurrently_without_worker_deadlock(self):
        text = "A relates B. C relates D. E relates F. G relates H."
        index = build_document_index(split_markdown_text(text, "fixture", 600, 0))
        def respond(source):
            return {"triplets": [], "coverage_status": "partial" if len(source["core_text"]) > 25 else "complete_for_supplied_scope"}
        client = ConcurrentClient(respond)
        result = self.extract(index, client, max_workers=2, max_split_depth=2, min_scope_chars=4)
        self.assertEqual(result["status"], "completed_for_selected_policy")
        self.assertTrue(result["requests"][0]["recovered_by_subscopes"])
        self.assertEqual(client.peak, 2)

    def test_permanent_http_failure_is_not_retried(self):
        class BadRequest(Exception):
            status_code = 400
        def fail(_source):
            raise BadRequest("bad request")
        client = ConcurrentClient(fail)
        result = self.extract(self.index(1), client, request_attempts=3, max_split_depth=0)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result["status"], "incomplete")

    def test_subschema_is_forwarded_without_rebuilding_an_index(self):
        index = self.index(1)
        subset = {"class_list": []}
        client = ConcurrentClient()
        with patch("extract_triplets.pipeline_v4.SubOntologyRetriever") as retriever:
            extract_source_scope(source_scope(index, index["chunks"][0]), index=index, ontology=ONTOLOGY,
                                 llm_client=client, model="fixture", settings={"sub_schema": subset})
        retriever.assert_not_called()
        source = json.loads(client.calls[0]["messages"][1]["content"])
        self.assertEqual(source["subontology"], subset)

    def test_corrupt_checkpoint_is_ignored(self):
        store = JsonCheckpoint(self.root / "cache")
        key = fingerprint("input")
        store.put(key, {"result": 1})
        path = store.directory / (key + ".json")
        record = json.loads(path.read_text(encoding="utf-8"))
        record["payload"]["result"] = 2
        path.write_text(json.dumps(record), encoding="utf-8")
        self.assertIsNone(store.get(key))

    def test_rate_gate_spaces_requests_without_serializing_transport(self):
        gate = RequestGate(3, rpm_limit=6000)
        starts = []
        with patch("llm_runtime.time.monotonic", side_effect=[0, 0.002, 0.01, 0.014, 0.02]), \
             patch("llm_runtime.time.sleep") as sleep:
            for _ in range(3):
                gate.call(lambda: starts.append(True))
        self.assertEqual(len(starts), 3)
        self.assertEqual(sleep.call_count, 2)

    def test_tpm_rejects_an_oversized_request_before_transport(self):
        create = Mock()
        with self.assertRaisesRegex(ValueError, "exceed"):
            RequestGate(1, tpm_limit=10).call(create, messages=[{"content": "long text"}], max_tokens=20)
        create.assert_not_called()

    def test_ontology_results_are_ordered_and_resume_only_successful_chunks(self):
        chunks = [{"chunk_id": str(n), "content": f"source {n}"} for n in range(6)]
        builder = SimpleNamespace(for_chunk=lambda _: {"document_id": "fixture"})
        config = OntologyPipelineConfig(model="fixture", ontology_max_workers=3, checkpoint_dir=str(self.root / "ontology"))
        active, peak, lock = 0, 0, threading.Lock()
        def extract(chunk, **_kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep((6-int(chunk["chunk_id"]))*0.002)
            with lock:
                active -= 1
            if chunk["chunk_id"] == "2":
                raise ontology_candidate.ChunkExtractionError("2", "fixture failure")
            return {**ontology_candidate.empty_extraction_result(), "candidate_classes": [{"name": chunk["chunk_id"]}]}
        arguments = dict(config=config, client=Mock(), context_builder=builder, module_index={}, run_id="fixture")
        with patch.object(pipeline, "extract_candidates_from_chunk", side_effect=extract):
            result, status, stats = pipeline.extract_with_llm(chunks, **arguments)
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, 3)
        self.assertEqual([row["name"] for row in result["candidate_classes"]], ["0", "1", "3", "4", "5"])
        self.assertEqual([row["chunk_id"] for row in status], [str(n) for n in range(6)])
        self.assertEqual(stats["failed_chunks"], 1)
        with patch.object(pipeline, "extract_candidates_from_chunk", return_value=ontology_candidate.empty_extraction_result()) as retry:
            _, _, resumed = pipeline.extract_with_llm(chunks, **arguments)
        self.assertEqual(retry.call_count, 1)
        self.assertEqual(resumed["resumed_chunks"], 5)

    def test_workbench_performance_keys_and_validation(self):
        result = performance_options({"ontology_max_workers": 3, "rpm_limit": 90, "resume_from_checkpoint": "false"}, prefix="ONTOLOGY", environ={})
        self.assertEqual(result["max_workers"], 3)
        self.assertFalse(result["resume_from_checkpoint"])
        for values in ({"max_workers": 0}, {"rpm_limit": -1}, {"resume_from_checkpoint": "invalid"}):
            with self.assertRaises(ValueError):
                performance_options(values, environ={})

    def test_workbench_forwards_performance_and_reports_locked_progress(self):
        import workbench_app as workbench
        model = {"id": "fixture", "name": "Fixture", "api_key": "fixture", "base_url": "https://fixture.invalid/v1", "model": "fixture"}
        with patch.object(workbench, "ontology_job", {"running": False}), \
             patch.object(workbench, "safe_markdown_path", return_value=self.root / "source.md"), \
             patch.object(workbench, "resolve_model_config", return_value=model), \
             patch.object(workbench.threading, "Thread") as thread:
            result = workbench.start_ontology_build({"ontology_max_workers": 3, "rpm_limit": 90, "resume_from_checkpoint": False})
        options = thread.call_args.kwargs["kwargs"]["performance"]
        self.assertEqual(options["max_workers"], 3)
        self.assertFalse(options["resume_from_checkpoint"])
        self.assertEqual(result["performance"]["rpm_limit"], 90)

    def test_app_passes_performance_to_pipeline_config(self):
        import ontology_build_app as app
        with patch.object(app, "run_ontology_pipeline", return_value={}) as run:
            app.run_extraction(self.root / "fixture.md", performance={"ontology_max_workers": 2,
                "rpm_limit": 60, "tpm_limit": 12000, "resume_from_checkpoint": False})
        config = run.call_args.args[1]
        self.assertEqual((config.ontology_max_workers, config.rpm_limit, config.tpm_limit), (2, 60, 12000))
        self.assertFalse(config.resume_from_checkpoint)

    def test_typing_uses_supplied_hints_and_one_batch_for_unique_missing_entities(self):
        from extract_triplets import extrct
        with patch.object(extrct, "ConfidenceScorer"):
            processor = extrct.OntologyProcessor(ontology=ONTOLOGY)
        def respond(**kwargs):
            entities = json.loads(kwargs["messages"][1]["content"])["entities"]
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"types": [
                {"entity": value, "class_id": "C", "confidence": 0.95} for value in entities]})))])
        with patch.object(extrct, "client") as client:
            client.chat.completions.create.side_effect = respond
            typed = {"head": "A", "tail": "B", "head_type_candidate": "C", "tail_type_candidate": "C"}
            processor._prepare_entity_types([typed], "A relates B.")
            self.assertEqual(processor._predict_triplet_entity_types(typed, "source")["head"]["class_id"], "C")
            self.assertEqual(client.chat.completions.create.call_count, 0)
            rows = [{"head": "X", "tail": "Y"}, {"head": "X", "tail": "Z"}]
            processor._prepare_entity_types(rows, "first source")
            self.assertEqual(client.chat.completions.create.call_count, 1)
            processor._prepare_entity_types(rows, "a different chapter")
            self.assertEqual(client.chat.completions.create.call_count, 1)
            self.assertNotEqual(processor._entity_key("p"), processor._entity_key("P"))

    def test_type_cache_single_flight_and_transient_failures_do_not_poison_reuse(self):
        from extract_triplets import extrct
        with patch.object(extrct, "ConfidenceScorer"):
            processor = extrct.OntologyProcessor(ontology=ONTOLOGY)
        def respond(**kwargs):
            time.sleep(0.02)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"types": [
                {"entity": "X", "class_id": "C", "confidence": 0.95}]})))])
        with patch.object(extrct, "client") as client:
            client.chat.completions.create.side_effect = respond
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: processor._classify_entities(["X"], "source"), range(2)))
            self.assertEqual(client.chat.completions.create.call_count, 1)
            self.assertTrue(all(row["X"]["class_id"] == "C" for row in results))
            processor.entity_type_cache.clear()
            client.chat.completions.create.side_effect = TimeoutError("timeout")
            self.assertEqual(processor._classify_entities(["X"], "source")["X"]["class_id"], "Unknown")
            client.chat.completions.create.side_effect = respond
            self.assertEqual(processor._classify_entities(["X"], "source")["X"]["class_id"], "C")

    def test_confidence_typing_is_local_to_each_parallel_triplet(self):
        from confidence.confidence_scorer import ConfidenceScorer
        scorer = ConfidenceScorer.__new__(ConfidenceScorer)
        scorer._type_local = threading.local()
        scorer.entity_to_type = {}
        barrier = threading.Barrier(2)
        def compute(triplet, _evidence):
            barrier.wait(timeout=5)
            return scorer._check_entity_type_match("same mention", [triplet["expected"]])
        scorer._compute_confidence = compute
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda kind: scorer.compute_confidence(
                {"expected": kind}, entity_types={"same mention": kind}), ["C1", "C2"]))
        self.assertEqual(results, [1.0, 1.0])
        self.assertEqual(scorer.entity_to_type, {})

    def test_same_pending_run_can_restart_after_interruption(self):
        import os
        from extract_triplets import extrct
        from extract_triplets.pipeline_v4 import run_v4_extraction
        from ontologyBuild.providers import LegacyOntologyProvider, OntologyImportRequest
        from ontologyBuild.release_service import publish_release
        source = self.root / "source.md"
        source.write_text("# One\nA relates B.\n# Two\nC relates D.", encoding="utf-8")
        schema = self.root / "ontology.json"
        schema.write_text(json.dumps(ONTOLOGY), encoding="utf-8")
        release = publish_release(LegacyOntologyProvider().build_or_import(OntologyImportRequest(schema)), self.root / "releases",
            approval={"status": "approved", "approved_by": "test", "reason": "fixture"})
        def interrupt(second):
            if second["section"] == "Two":
                raise KeyboardInterrupt()
            return {"triplets": [], "coverage_status": "complete_for_supplied_scope"}
        overrides = dict(project_root=str(self.root), ONTOLOGY_RELEASE=release, MARKDOWN_FILE_PATH=str(source),
            REVIEW_CONFIG={"extraction": {"max_workers": 1}}, REVIEW_DATABASE_PATH=str(self.root / "review.sqlite3"),
            OUTPUT_JSON_PATH=str(self.root / "accepted.json"), DISCARDED_TRIPLETS_PATH=str(self.root / "rejected.json"),
            EVIDENCE_MD_PATH=str(self.root / "evidence.md"), RUNS_V2_DIR=str(self.root / "v2"))
        with patch.multiple(extrct, **overrides), patch.dict(os.environ, {"KG_RUN_ID": "resume_fixture"}):
            with patch.object(extrct, "client", ConcurrentClient(interrupt)):
                with self.assertRaises(KeyboardInterrupt):
                    run_v4_extraction(SimpleNamespace(max_chunks=None), extrct)
            client = ConcurrentClient(lambda _: {"triplets": [], "coverage_status": "complete_for_supplied_scope"})
            with patch.object(extrct, "client", client):
                self.assertEqual(run_v4_extraction(SimpleNamespace(max_chunks=None), extrct), 0)
            self.assertEqual(len(client.calls), 1)

    def test_ontology_format_repair_is_immediate_and_400_is_not_retried(self):
        chunk = {"chunk_id": "fixture", "content": "source"}
        client = Mock()
        valid = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(ontology_candidate.empty_extraction_result())))])
        client.chat.completions.create.side_effect = [SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="bad JSON"))]), valid]
        with patch.object(ontology_candidate, "wait_before_retry") as delay:
            ontology_candidate.extract_candidates_from_chunk(chunk, llm_client=client, model="fixture")
        delay.assert_not_called()
        class BadRequest(Exception):
            status_code = 400
        client.chat.completions.create.reset_mock()
        client.chat.completions.create.side_effect = BadRequest("bad request")
        with self.assertRaises(ontology_candidate.ChunkExtractionError):
            ontology_candidate.extract_candidates_from_chunk(chunk, llm_client=client, model="fixture")
        self.assertEqual(client.chat.completions.create.call_count, 1)


if __name__ == "__main__":
    unittest.main()
