"""Offline 20-chunk scheduling benchmark; never calls a model service."""
from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from document.hierarchy_index import build_document_index, split_markdown_text
from extract_triplets.pipeline_v4 import extract_candidates


class LatencyClient:
    def __init__(self, latency):
        self.chat = SimpleNamespace(completions=self)
        self.base_url = "offline://benchmark"
        self.latency = latency
        self.calls = self.active = self.peak = 0
        self.lock = threading.Lock()

    def create(self, **_request):
        with self.lock:
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.latency)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "triplets": [], "coverage_status": "complete_for_supplied_scope"})), finish_reason="stop")],
                model="offline", id="offline", usage=None)
        finally:
            with self.lock:
                self.active -= 1


def benchmark(*, chunks=20, workers=8, latency=0.05):
    if chunks < 1 or workers < 1 or latency < 0:
        raise ValueError("invalid benchmark parameters")
    text = "\n".join(f"# Chapter {n}\nA{n} relates B{n}." for n in range(chunks))
    index = build_document_index(split_markdown_text(text, "offline_benchmark", 600, 0))
    ontology = {"classes": {}, "object_properties": {}}
    # Use ordinary inherited directory permissions, also on Windows sandboxes.
    from uuid import uuid4
    directory = Path(tempfile.gettempdir()) / ("kg-performance-" + uuid4().hex)
    directory.mkdir()
    report = {"mode": "offline_simulated_latency", "chunks": len(index["chunks"]),
              "latency_seconds_per_request": latency, "results": []}
    try:
        for name, parallelism, checkpoint in (("serial", 1, False), ("parallel", workers, True), ("resume", workers, True)):
            client = LatencyClient(latency)
            started = time.perf_counter()
            result = extract_candidates(index, ontology, {}, llm_client=client, model="offline", run_id="offline",
                settings={"max_workers": parallelism, "max_model_calls": chunks,
                          **({"checkpoint_dir": str(directory)} if checkpoint else {})})
            report["results"].append({"name": name, "seconds": time.perf_counter()-started,
                "model_calls": result["model_calls"], "peak_in_flight": client.peak,
                "resumed_scopes": result["resumed_scopes"], "status": result["status"]})
    finally:
        # Only remove the exact unique directory created above.
        shutil.rmtree(directory)
    serial, parallel, _ = report["results"]
    report["parallel_speedup"] = serial["seconds"] / max(parallel["seconds"], 1e-9)
    report["quality_validation"] = "not_measured; real model and human-labelled samples required"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", type=int, default=20)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--latency", type=float, default=0.05)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = benchmark(chunks=args.chunks, workers=args.workers, latency=args.latency)
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output, encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
