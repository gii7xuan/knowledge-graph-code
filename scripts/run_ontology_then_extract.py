"""Extract with an explicitly published release, or build legacy candidates for review."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ontologyBuild.config import OntologyPipelineConfig
from ontologyBuild.pipeline import run_ontology_pipeline
from ontologyBuild.release_catalog import ReleaseCatalog, select_release


ROOT = Path(__file__).resolve().parents[1]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, data: dict[str, Any]) -> None:
    from ontologyBuild.pipeline import write_json as write_pipeline_json
    write_pipeline_json(path, data)


def load_llm_config(path: Path) -> None:
    """Load the existing Qwen YAML without putting credentials on the command line."""
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    llm = payload.get("llm") or {}
    api_key = str(llm.get("api_key") or "").strip()
    base_url = str(llm.get("base_url") or "").strip()
    model = str(llm.get("model_name") or "Qwen").strip()
    if not api_key or not base_url:
        raise ValueError(f"Qwen 配置缺少 api_key 或 base_url: {path}")

    os.environ["OPENAI_API_KEY"] = api_key
    os.environ["OPENAI_BASE_URL"] = base_url
    os.environ["OPENAI_MODEL"] = model
    os.environ["ONTOLOGY_MODEL"] = model
    os.environ["TRIPLET_MODEL"] = model
    if llm.get("timeout"):
        timeout = str(llm["timeout"])
        os.environ.setdefault("ONTOLOGY_TIMEOUT_SECONDS", timeout)
        os.environ.setdefault("KG_LLM_TIMEOUT_SECONDS", timeout)
    # This YAML is shared with older, short-output tasks. Ontology extraction
    # has its own default; an explicit ontology environment setting still wins.
    os.environ.setdefault("ONTOLOGY_MAX_OUTPUT_TOKENS", str(llm.get('ontology_max_output_tokens') or 8192))
    os.environ.setdefault("ONTOLOGY_MAX_RETRIES", str(llm.get('ontology_max_retries', 4)))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="先运行本体候选流水线，成功后运行三元组抽取")
    parser.add_argument("--input", required=True, help="Markdown 输入文件")
    parser.add_argument("--output-stem", required=True, help="三元组输出文件名（不含扩展名）")
    parser.add_argument("--llm-config", required=True, help="包含 Qwen 连接信息的 YAML")
    parser.add_argument("--review-config", default="config/review_agent.json")
    parser.add_argument("--review-mode", default="shadow")
    parser.add_argument("--chain-id", required=True)
    parser.add_argument("--base-policy", choices=["strict", "draft"], default="draft")
    parser.add_argument("--ontology-release", help="已发布 release 目录或 release_manifest.json；提供时跳过候选构建")
    parser.add_argument("--rebuild-ontology", action="store_true", help="重新构建并发布本体，不跳过构建阶段")
    parser.add_argument("--ontology-only", action="store_true", help="只重新构建本体，完成后退出，不启动三元组抽取")
    parser.add_argument("--resume-ontology-successes", type=Path, help="经过来源、本体和载荷核对的成功片段复用回执")
    parser.add_argument("--retry-failed-ontology-run", type=Path, help="只重新请求指定本体运行的失败段，复用成功段")
    parser.add_argument("--model-config-id", help="config/workbench_models.json 中的模型连接 ID")
    parser.add_argument("--use-model-env", action="store_true", help="使用进程环境中的模型连接，不从配置文件覆盖凭据")
    parser.add_argument("--max-chunks", type=int, help="候选v4抽取的来源范围上限；未处理范围记录为不完整")
    args = parser.parse_args(argv)
    if args.use_model_env and args.model_config_id:
        parser.error('--use-model-env and --model-config-id are mutually exclusive')
    if args.retry_failed_ontology_run:
        args.ontology_only = True
    if args.ontology_only:
        args.rebuild_ontology = True
    if args.rebuild_ontology and args.ontology_release:
        parser.error('--rebuild-ontology and --ontology-release are mutually exclusive')
    if Path(args.chain_id).name != args.chain_id or args.chain_id in {'.', '..'}:
        parser.error('chain-id must be a single directory name')
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    input_path = (ROOT / args.input).resolve() if not Path(args.input).is_absolute() else Path(args.input)
    llm_config = (ROOT / args.llm_config).resolve() if not Path(args.llm_config).is_absolute() else Path(args.llm_config)
    review_config = (ROOT / args.review_config).resolve() if not Path(args.review_config).is_absolute() else Path(args.review_config)
    run_dir = ROOT / "runs" / "chains" / args.chain_id
    status_path = run_dir / "status.json"
    if status_path.exists():
        raise FileExistsError('chain already exists; choose a new chain-id')
    state: dict[str, Any] = {
        "chain_id": args.chain_id,
        "status": "starting",
        "stage": "ontology",
        "started_at": now_iso(),
        "finished_at": None,
        "input": str(input_path),
        "model": None,
        "ontology_run_id": None,
        "triplet_exit_code": None,
        "errors": [],
        "note": "仅使用显式发布的 release 抽取；本体候选生成成功不代表发布成功。",
        "rebuild_ontology": args.rebuild_ontology,
        "ontology_only": args.ontology_only,
        "triplet_extraction_enabled": not args.ontology_only,
        "worker_pid": os.getpid(),
    }
    write_json(status_path, state)

    try:
        if not input_path.is_file():
            raise FileNotFoundError(f"找不到输入文档: {input_path}")
        if not llm_config.is_file():
            raise FileNotFoundError(f"找不到 Qwen 配置: {llm_config}")
        if not review_config.is_file():
            raise FileNotFoundError(f"找不到审核配置: {review_config}")

        if args.use_model_env:
            if not all(os.environ.get(key) for key in ('OPENAI_API_KEY', 'OPENAI_BASE_URL', 'ONTOLOGY_MODEL')):
                raise ValueError('model connection environment is incomplete')
        elif args.model_config_id:
            models = json.loads((ROOT / 'config/workbench_models.json').read_text(encoding='utf-8'))['models']
            selected = next(m for m in models if m['id'] == args.model_config_id)
            if not all(selected.get(key) for key in ('api_key', 'base_url', 'model')):
                raise ValueError('selected model connection is incomplete')
            os.environ.update(OPENAI_API_KEY=selected['api_key'], OPENAI_BASE_URL=selected['base_url'],
                              OPENAI_MODEL=selected['model'], ONTOLOGY_MODEL=selected['model'])
        else:
            load_llm_config(llm_config)
        state["model"] = os.environ["ONTOLOGY_MODEL"]
        state["status"] = "running"
        write_json(status_path, state)

        release = None
        if args.ontology_release:
            release_path = Path(args.ontology_release)
            if str(release_path) != "current" and not release_path.is_absolute():
                release_path = ROOT / release_path
            release = select_release(release_path, root=ROOT / "runs" / "ontology_releases")
        elif not args.rebuild_ontology:
            release = ReleaseCatalog(ROOT / "runs" / "ontology_releases").current()
        if release is not None:
            state.update(release.binding())
            state["ontology_status"] = "published"
        else:
            ontology_config = OntologyPipelineConfig.from_env(
                base_policy=args.base_policy, review_mode="manual",
                max_chunks=args.max_chunks,
                checkpoint_dir=str(run_dir / 'checkpoints' / 'ontology'),
            )
            def ontology_progress(manifest):
                state.update(ontology_run_id=manifest.get('run_id'),
                    ontology_manifest=str(ROOT / 'runs' / 'ontology' / str(manifest.get('run_id')) / 'manifest.json'),
                    progress=manifest.get('progress'), stage_status=manifest.get('stage_status'), updated_at=now_iso())
                write_json(status_path, state)
            ontology_manifest = run_ontology_pipeline(input_path, ontology_config,
                write_compatibility=True, progress_callback=ontology_progress,
                resume_successes_path=args.resume_ontology_successes,
                retry_failed_run_path=args.retry_failed_ontology_run)
            state["ontology_run_id"] = ontology_manifest.get("run_id")
            state["ontology_status"] = ontology_manifest.get("status")
            state["ontology_manifest"] = str(
                ROOT / "runs" / "ontology" / str(ontology_manifest.get("run_id")) / "manifest.json"
            )
            if ontology_manifest.get('ontology_release_path'):
                release = select_release(ontology_manifest['ontology_release_path'])
                state.update(release.binding(), ontology_status='published')
            else:
                state['status'] = 'stopped'
                state['stage'] = 'awaiting_ontology_release'
                state['finished_at'] = now_iso()
                state['errors'].append({'type': 'OntologyReleaseRequired',
                    'message': '自动发布未启用或仍有待审候选；请发布本体后指定 --ontology-release'})
                write_json(status_path, state)
                return 2

        if args.ontology_only:
            build_status = ontology_manifest.get('status')
            succeeded = build_status in {'succeeded', 'succeeded_empty'}
            state.update(status='succeeded' if succeeded else build_status,
                stage='complete', finished_at=now_iso(), ontology_build_status=build_status)
            write_json(status_path, state)
            return 0 if succeeded else 2

        state["stage"] = "triplet_extraction"
        state["status"] = "running"
        state["triplet_started_at"] = now_iso()
        state.pop('progress', None)
        extraction_run_id = 'run_' + args.chain_id
        state['extraction_run_id'] = extraction_run_id
        extraction_state_path = ROOT / 'runs' / 'v3' / (extraction_run_id + '.pending') / 'status.json'
        state['extraction_status_path'] = str(extraction_state_path)
        write_json(status_path, state)

        command = [
            sys.executable,
            "-u",
            "-m",
            "extract_triplets.extrct",
            "--input",
            str(input_path),
            "--output-stem",
            args.output_stem,
            "--config",
            str(review_config),
            "--review-mode",
            args.review_mode,
            "--ontology-release",
            str(release.path),
        ]
        if args.max_chunks is not None:
            command.extend(["--max-chunks", str(args.max_chunks)])
        child_env = {**os.environ, 'KG_RUN_ID': extraction_run_id, 'PYTHONDONTWRITEBYTECODE': '1'}
        child = subprocess.Popen(command, cwd=ROOT, env=child_env)
        state['extraction_worker_pid'] = child.pid
        write_json(status_path, state)
        while True:
            try:
                returncode = child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                returncode = None
            if extraction_state_path.exists():
                try:
                    extraction_state = json.loads(extraction_state_path.read_text(encoding='utf-8'))
                    state.update(progress=extraction_state.get('progress'),
                        extraction_status=extraction_state.get('status'), updated_at=now_iso())
                    write_json(status_path, state)
                except (OSError, ValueError):
                    pass  # Next poll reads the producer's next atomic snapshot.
            if returncode is not None:
                break
        state["triplet_exit_code"] = returncode
        state["finished_at"] = now_iso()
        if returncode == 0:
            state["status"] = "succeeded"
            state["stage"] = "complete"
        else:
            state["status"] = "failed"
            state["errors"].append(
                {
                    "type": "TripletExtractionFailed",
                    "message": f"三元组抽取退出码为 {returncode}",
                }
            )
        write_json(status_path, state)
        return returncode
    except Exception as exc:
        state["status"] = "failed"
        state["finished_at"] = now_iso()
        state["errors"].append({"type": type(exc).__name__, "message": str(exc)})
        write_json(status_path, state)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
