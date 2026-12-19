"""Single-process API and static host for the Vue review workbench."""

import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
from uuid import uuid4
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from email.parser import BytesParser
from email.policy import default as email_policy
from workbench_catalog import (BookCatalog, UploadTooLarge, UPLOAD_LIMIT, elapsed, text_metadata,
                               experiment_extractions, latest_extraction_job)
from workbench_experiments import book_experiment_tasks
from workbench_import import ImportTooLarge

import ontology_build_app as ontology
import review_triplets_app as triplets
from document.corpus_registry import active_corpus_path, ensure_model_source
from ontologyBuild.candidate_quality import approval_errors, describe_quality
from ontologyBuild.config import OntologyPipelineConfig, configured_base_url
from review_agent.repository import (
    ConflictError,
    NotFoundError,
    UnprocessableEntityError,
    ValidationError,
)
from review_agent.service import AuditModelsPaused, ServiceUnavailableError, get_default_service
from review_agent.monitor import ReviewMonitor, MonitorUnavailable
from scripts.freeze_ontology import freeze_ontology
from ontologyBuild.release_catalog import ReleaseCatalog, ReleaseConflictError, select_release
from ontologyBuild.providers import OntologyImportRequest
from ontologyBuild.import_service import create_draft, publish_draft


ROOT = Path(__file__).resolve().parent
FRONTEND_DIR = ROOT / "frontend" / "workbench" / "dist"
MDFILES_DIR = ROOT / "mdfiles"
WORKBENCH_RUN_DIR = ROOT / "runs" / "workbench"
MODEL_CONFIG_PATH = ROOT / "config" / "workbench_models.json"
HOST = "127.0.0.1"
PORT = int(os.environ.get("WORKBENCH_PORT", "8770"))
PROXY_ENV_NAMES = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)

triplet_lock = threading.Lock()
triplet_job = None
ontology_lock = threading.Lock()
ontology_job = {"exists": False, "running": False}
ontology_data_lock = threading.RLock()
model_config_lock = threading.RLock()
ontology_cache_key = None
ontology_cache_result = None


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_stamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def rel_path(path):
    return str(Path(path).resolve().relative_to(ROOT)).replace("\\", "/")


def local_markdown_path(value):
    if not value:
        raise ValueError("请选择 Markdown 文档")
    path = (ROOT / value).resolve()
    if MDFILES_DIR.resolve() not in path.parents or not path.is_file() or path.suffix.lower() not in {".md", ".markdown"}:
        raise ValueError("请选择 mdfiles 目录内存在的 Markdown 文档")
    return path


def safe_markdown_path(value, *, book_source=None):
    return ensure_model_source(local_markdown_path(value), ROOT, book_source=book_source)


def list_markdown_files():
    if not MDFILES_DIR.exists():
        return []
    active = active_corpus_path(ROOT)
    if active is not None:
        return [rel_path(active)]
    return sorted(rel_path(path) for path in MDFILES_DIR.rglob('*') if path.is_file() and path.suffix.lower() in {'.md', '.markdown'} and MDFILES_DIR.resolve() in path.resolve().parents)


def book_catalog():
    return BookCatalog(ROOT, MDFILES_DIR, get_default_service(), ontology_build_status(), triplet_status())


def health_status():
    model = sanitize_model_record(default_model_record())
    llm = {'status': 'ready' if model['ready'] else 'unconfigured', 'message': '默认模型配置完整' if model['ready'] else '请补齐默认模型、URL 和 Key'}
    try:
        with get_default_service().repository.connect() as connection:
            connection.execute('SAVEPOINT workbench_health')
            connection.execute('UPDATE runs SET mode=mode WHERE 0')
            connection.execute('ROLLBACK TO workbench_health')
            connection.execute('RELEASE workbench_health')
        sqlite = {'status': 'ready', 'message': 'SQLite 可读写'}
    except Exception:
        sqlite = {'status': 'error', 'message': 'SQLite 读写检查失败'}
    neo4j = {'status': 'unconfigured', 'message': 'Neo4j 未配置（图谱同步可稍后设置）'}
    if all(os.environ.get(k) for k in ('NEO4J_URI', 'NEO4J_USER', 'NEO4J_PASSWORD')):
        try:
            from neo4j import GraphDatabase
            with GraphDatabase.driver(os.environ['NEO4J_URI'], auth=(os.environ['NEO4J_USER'], os.environ['NEO4J_PASSWORD']), connection_timeout=2, connection_acquisition_timeout=2) as driver:
                driver.verify_connectivity()
            neo4j = {'status': 'ready', 'message': 'Neo4j 连接可用'}
        except Exception:
            neo4j = {'status': 'error', 'message': 'Neo4j 连接检查失败'}
    return {'ready': model['ready'] and sqlite['status'] == 'ready', 'llm': llm, 'sqlite': sqlite, 'neo4j': neo4j}


def bind_book_payload(payload):
    payload = dict(payload)
    if payload.get('book_id'):
        catalog = book_catalog()
        path = catalog.path_for(payload['book_id'])
        if payload.get('markdown_path') and local_markdown_path(payload['markdown_path']) != path.resolve():
            raise ValueError('书籍与 Markdown 路径不一致')
        payload['markdown_path'] = rel_path(path)
        payload['book_id'] = catalog.book_id(path)
    return payload


def workbench_runs(query, records=None):
    if records == []:
        return []
    catalog = book_catalog()
    runs = catalog.runs() if records is None else records
    books = [(p, catalog.metadata(p)) for p in catalog.paths()]
    result = []
    for run in runs:
        match = next(((p, meta) for p, meta in books if catalog.matches(run, p, meta)), None)
        if match:
            path, meta = match
            run = {**run, 'book_id': catalog.book_id(path), 'markdown_path': catalog.relative(path), 'book_title': meta['title']}
        if query.get('book_id') and run.get('book_id') != query['book_id'][0]:
            continue
        if query.get('markdown_path') and run.get('markdown_path') != query['markdown_path'][0]:
            continue
        if query.get('run_id') and run['run_id'] != query['run_id'][0]:
            continue
        result.append(run)
    return result


def workbench_items(query):
    service = get_default_service()
    runs = workbench_runs(query)
    if query.get('run_id') and not runs and not query.get('book_id') and not query.get('markdown_path'):
        service.repository.get_run(query['run_id'][0])  # Preserve unknown-run errors.
    page = max(1, int(query.get('page', ['1'])[0]))
    size = min(100, max(1, int(query.get('page_size', ['20'])[0])))
    filters = {key: query.get(key, [None])[0] for key in ('status', 'relation_id', 'workflow_state', 'decision_filter')}
    loader = service.queue_items if query.get('compact', ['0'])[0] == '1' else service.items
    counted = [(run, service.repository.count_candidates(run['run_id'], human_status=filters['status'], relation_id=filters['relation_id'], workflow_state=filters['workflow_state'], decision_filter=filters['decision_filter'])) for run in runs]
    skip, items = (page - 1) * size, []
    for run, count in counted:
        if skip >= count:
            skip -= count
            continue
        take = min(size - len(items), count - skip)
        first = skip // size + 1
        offset = skip % size
        rows = loader(run['run_id'], page=first, page_size=size, **filters)['items']
        if offset + take > len(rows):
            rows += loader(run['run_id'], page=first + 1, page_size=size, **filters)['items']
        for item in rows[offset:offset + take]:
            votes = (item.get('audit_summary') or {}).get('votes', [])
            items.append({**item, 'book_id': run.get('book_id'), 'book_title': run.get('book_title'), 'markdown_path': run.get('markdown_path'), 'vote_tally': item.get('vote_tally') or {'accept': sum(v.get('admission_recommendation') == 'accept' or v.get('verdict') == 'valid' for v in votes), 'total': len(votes)}})
        skip = 0
        if len(items) >= size:
            break
    return {'items': items, 'total': sum(count for _, count in counted), 'page': page, 'page_size': size}


def workbench_summary(query):
    counts = book_catalog().review_counts([run['run_id'] for run in workbench_runs(query)])
    return {'total': counts['total'], 'routes': {key: value for key, value in counts.items() if key != 'total'}}


def extraction_options(payload):
    from llm_runtime import boolean
    from extract_triplets.pipeline_v4 import DEFAULT_CHUNK_SIZE, DEFAULT_MAX_TOKENS, DEFAULT_SPLIT_DEPTH
    result = {}
    for key, default, low, high in (('chunk_size', DEFAULT_CHUNK_SIZE, 100, 50000),
                                   ('max_output_tokens', DEFAULT_MAX_TOKENS, 256, 131072),
                                   ('split_depth', DEFAULT_SPLIT_DEPTH, 0, 2)):
        value = int(payload.get(key, default))
        if not low <= value <= high:
            raise ValueError(f'{key} 必须在 {low} 至 {high} 之间')
        result[key] = value
    for key, default in (('stream', True), ('partial_keep', True), ('enable_thinking', False)):
        result[key] = boolean(payload.get(key, default))
    return result


def sanitize_stem(value):
    value = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", str(value or "").strip()).strip("._")
    return value or "triplets"


def default_stem(path):
    stem = Path(path).stem
    if stem.startswith("MinerU_markdown_"):
        stem = stem[len("MinerU_markdown_"):]
    return sanitize_stem(stem)


def json_count(path):
    if not path.exists():
        return 0
    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError):
        return 0
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        return sum(len(value) for value in data.values() if isinstance(value, list))
    return 0


def read_log_tail(path, limit=30000):
    if not path.exists():
        return ""
    with path.open("rb") as file:
        file.seek(0, os.SEEK_END)
        file.seek(max(0, file.tell() - limit))
        return file.read().decode("utf-8", errors="replace")


def write_json_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def read_model_store():
    if not MODEL_CONFIG_PATH.exists():
        return []
    try:
        with MODEL_CONFIG_PATH.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        data = data.get("models", [])
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def normalize_model_record(record):
    record_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(record.get("id") or "")).strip("._")
    return {
        "id": record_id or f"model_{uuid4().hex[:12]}",
        "name": str(record.get("name") or record.get("model") or "未命名模型").strip(),
        "base_url": str(record.get("base_url") or "").strip(),
        "api_key": str(record.get("api_key") or "").strip(),
        "model": str(record.get("model") or "").strip(),
        "created_at": str(record.get("created_at") or now_iso()),
    }


def default_model_record():
    config = OntologyPipelineConfig.from_env()
    return {
        "id": "default",
        "name": "当前默认配置",
        "base_url": configured_base_url(config),
        "api_key": config.api_key,
        "model": config.model,
        "created_at": "",
        "source": "default",
    }


def sanitize_model_record(record):
    ready = bool(record.get("api_key") and record.get("base_url") and record.get("model"))
    return {
        "id": record.get("id", ""),
        "name": record.get("name", ""),
        "base_url": record.get("base_url", ""),
        "model": record.get("model", ""),
        "source": record.get("source", "saved"),
        "created_at": record.get("created_at", ""),
        "has_api_key": bool(record.get("api_key")),
        "ready": ready,
    }


def list_model_configs():
    with model_config_lock:
        saved = [normalize_model_record(item) for item in read_model_store()]
    models = [sanitize_model_record(default_model_record())]
    models.extend(sanitize_model_record(item) for item in saved)
    return {"models": models}


def create_model_config(payload):
    name = str(payload.get("name") or payload.get("model") or "").strip()
    base_url = str(payload.get("base_url") or "").strip()
    api_key = str(payload.get("api_key") or "").strip()
    model = str(payload.get("model") or "").strip()
    missing = []
    if not base_url:
        missing.append("url")
    if not api_key:
        missing.append("key")
    if not model:
        missing.append("模型名称")
    if missing:
        raise ValueError("模型配置缺少：" + "、".join(missing))
    if not re.match(r"^https?://", base_url, flags=re.I):
        raise ValueError("模型 URL 必须以 http:// 或 https:// 开头")
    record = normalize_model_record({
        "id": f"model_{uuid4().hex[:12]}",
        "name": name or model,
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "created_at": now_iso(),
    })
    with model_config_lock:
        saved = [normalize_model_record(item) for item in read_model_store()]
        saved.append(record)
        write_json_atomic(MODEL_CONFIG_PATH, {"models": saved})
    return {"model": sanitize_model_record(record), "models": list_model_configs()["models"]}


def resolve_model_config(model_id):
    model_id = str(model_id or "default").strip() or "default"
    if model_id == "default":
        record = default_model_record()
    else:
        with model_config_lock:
            record = next(
                (item for item in (normalize_model_record(value) for value in read_model_store()) if item["id"] == model_id),
                None,
            )
        if record is None:
            raise ValueError("未找到选择的大模型配置")
    missing = []
    if not record.get("base_url"):
        missing.append("url")
    if not record.get("api_key"):
        missing.append("key")
    if not record.get("model"):
        missing.append("模型名称")
    if missing:
        raise ValueError("选择的大模型配置不完整：" + "、".join(missing))
    return record


def apply_model_env(env, model_config):
    for name in PROXY_ENV_NAMES:
        env.pop(name, None)
    env.update({
        "OPENAI_API_KEY": model_config["api_key"],
        "QWEN_API_KEY": model_config["api_key"],
        "OPENAI_BASE_URL": model_config["base_url"],
        "QWEN_BASE_URL": model_config["base_url"],
        "OPENAI_MODEL": model_config["model"],
        "QWEN_MODEL": model_config["model"],
        "ONTOLOGY_MODEL": model_config["model"],
        "TRIPLET_MODEL": model_config["model"],
    })


def triplet_status():
    with triplet_lock:
        job = triplet_job
    if job is None:
        return {"exists": False, "running": False, "status": "idle", "progress": {}, "counts": {"accepted": 0, "rejected": 0}}
    returncode = job["process"].poll()
    if returncode is not None and not job.get('finished_at'):
        with triplet_lock:
            job.setdefault('finished_at', now_iso())
    progress = {}
    state = {}
    if job.get("run_id"):
        try:
            state = json.loads((ROOT / "runs" / "v3" / (job["run_id"] + ".pending") / "status.json").read_text(encoding="utf-8"))
            progress = state.get("progress", {})
        except (OSError, ValueError):
            pass
    seconds = elapsed(job['started_at'], job.get('finished_at'))
    failure = None
    if job.get('stopped'):
        status = 'stopped'
    elif returncode is None:
        status = 'running' if progress else 'starting'
    elif returncode == 0:
        status = 'completed'
    elif state.get('status') == 'incomplete':
        status = 'incomplete'
    else:
        status = 'failed'
        failure = state.get('failure') or {
            'reason_code': 'EXTRACTION_PROCESS_FAILED',
            'message': '抽取进程已退出。请重试，或查看本次运行日志中的错误。',
        }
    done = progress.get('chunks_done', progress.get('completed_chunks', 0))
    total = progress.get('chunks_total', progress.get('total_chunks', 0))
    rate = done * 60 / seconds if seconds > 0 else 0
    progress = {**progress, 'chunks_done': done, 'chunks_total': total, 'percent': min(100, done * 100 / total) if total else 0, 'chunks_per_min': rate, 'avg_triplets_per_chunk': progress.get('candidate_count', 0) / done if done else 0, 'truncated_count': progress.get('truncated_count', 0), 'failed_count': progress.get('failed_count', progress.get('failed_scopes', 0)), 'retried_count': progress.get('retried_count', 0)}
    return {
        "exists": True,
        "running": returncode is None,
        "can_stop": returncode is None,
        "status": status,
        "failure": failure,
        "book_id": job.get('book_id'),
        "elapsed_sec": seconds,
        "eta_sec": max(0, total - done) * 60 / rate if rate else None,
        "pid": job["process"].pid,
        "returncode": returncode,
        "started_at": job["started_at"],
        "updated_at": job.get('finished_at') or job['started_at'],
        "markdown_path": rel_path(job["markdown_path"]),
        "output_stem": job["output_stem"],
        "run_id": job.get("run_id"),
        "performance": job.get("performance", {}),
        "progress": progress,
        "audit_stage": "candidate_persistence" if returncode is None else "manual_review",
        "outputs": {key: rel_path(path) for key, path in job["outputs"].items()},
        "model": job.get("model", {}),
        "ontology_release_id": job.get("ontology_release_id"),
        "ontology_version": job.get("ontology_version"),
        "profile_hash": job.get("profile_hash"),
        "counts": {
            "accepted": state.get('counts', {}).get('accepted', json_count(job["outputs"]["accepted"]) if returncode == 0 else 0),
            "rejected": state.get('counts', {}).get('rejected', progress.get('malformed_count', 0)),
        },
        "log_tail": read_log_tail(job["outputs"]["log"]),
    }


def triplet_monitor_status(book_id=None):
    local = triplet_status()
    external = next((job for job in experiment_extractions(ROOT) if not book_id or job['book_id'] == book_id), {})
    selected = latest_extraction_job(local if not book_id or local.get('book_id') == book_id else {}, external)
    return {**(selected or {'exists': False, 'running': False, 'status': 'idle', 'progress': {}}),
            'workbench_busy': local['running']}


def default_model_certificate_file(model_config):
    from extract_triplets.tls import CERTIFICATE_FILE_ENV, pinned_tls_context, provisioned_certificate_path

    if model_config.get('id') != 'default':
        return None
    certificate_file = os.environ.get(CERTIFICATE_FILE_ENV)
    if not certificate_file:
        provisioned = provisioned_certificate_path(model_config['base_url'], ROOT / 'config' / 'workbench_tls')
        if provisioned and provisioned.is_file():
            certificate_file = provisioned
    if certificate_file:
        pinned_tls_context(model_config['base_url'], certificate_file)
        return Path(certificate_file).resolve()
    return None


def start_triplet_extraction(payload):
    global triplet_job
    from extract_triplets.tls import CERTIFICATE_FILE_ENV

    payload = bind_book_payload(payload)
    book_source = local_markdown_path(payload['markdown_path']) if payload.get('book_id') else None
    markdown_path = safe_markdown_path(payload.get('markdown_path'), book_source=book_source)
    output_stem = sanitize_stem(payload.get("output_stem") or default_stem(markdown_path))
    model_config = resolve_model_config(payload.get("model_id"))
    certificate_file = default_model_certificate_file(model_config)
    from llm_runtime import performance_options
    performance = performance_options({'max_workers': 8, **payload})
    options = extraction_options(payload)
    release_value = payload.get("ontology_release") or "current"
    book_release_path = None
    from llm_runtime import boolean
    if payload.get('book_id') and not boolean(payload.get('force_global_ontology', False)):
        bound = book_catalog().ontology(payload['book_id'])
        if not bound['current_release_id']:
            raise ValueError('当前书籍尚未发布本体，请先构建并发布本体')
        if release_value == 'current':
            release_value = bound['current_release_id']
        elif re.fullmatch(r'release_[a-f0-9]+', str(release_value)):
            bound = book_catalog().ontology(payload['book_id'], release_value)
        else:
            raise ValueError('书籍抽取必须使用该书籍的发布版本 ID')
        book_release_path = bound.get('release_path')
    release_path = ((ROOT / 'runs' / 'ontology_releases' / release_value) if re.fullmatch(r'release_[a-f0-9]+', str(release_value)) else ontology.safe_root_path(release_value, ROOT)) if release_value != 'current' else 'current'
    if book_release_path:
        release_path = ontology.safe_root_path(book_release_path, ROOT)
    release = select_release(release_path, root=ROOT / "runs" / "ontology_releases")
    resume_id = str(payload.get('resume_from_run_id') or '')
    if resume_id:
        if not book_source or not performance['resume_from_checkpoint'] or not re.fullmatch(r'run_[a-zA-Z0-9_]+', resume_id):
            raise ValueError('请选择书籍及有效的断点任务编号')
        prior = ROOT / 'runs' / 'v3' / f'{resume_id}.pending'
        previous = json.loads((prior / 'status.json').read_text(encoding='utf-8-sig'))
        if (previous.get('status') not in {'stopped', 'incomplete'} or previous.get('book_id') != payload['book_id']
                or previous.get('ontology_release_id') != release.binding()['ontology_release_id']
                or not (prior / 'resume_plan.json').is_file()):
            raise ValueError('续跑必须使用同一本书和本体的已停止或未完成任务及已核验断点')
    run_id = "run_" + now_stamp() + "_" + uuid4().hex[:8]
    outputs = {
        "accepted": ROOT / "triplets" / f"{output_stem}.json",
        "rejected": ROOT / "rejected_triplets" / f"{output_stem}_rejected_triplets.json",
        "evidence": ROOT / "evidence" / f"{output_stem}_evidence.md",
        "log": WORKBENCH_RUN_DIR / f"triplet_extract_{output_stem}_{now_stamp()}.log",
    }
    with triplet_lock:
        if triplet_job and triplet_job["process"].poll() is None:
            raise ValueError("三元组抽取任务正在运行")
        for path in outputs.values():
            path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.pop(CERTIFICATE_FILE_ENV, None)
        if certificate_file:
            env[CERTIFICATE_FILE_ENV] = str(Path(certificate_file).resolve())
        env.update({
            'TRIPLET_CHUNK_SIZE': str(options['chunk_size']),
            'EXTRACTION_MAX_OUTPUT_TOKENS': str(options['max_output_tokens']),
            'EXTRACTION_SPLIT_DEPTH': str(options['split_depth']),
            'EXTRACTION_STREAM': str(options['stream']).lower(),
            'EXTRACTION_PARTIAL_KEEP': str(options['partial_keep']).lower(),
            'KG_ENABLE_THINKING': str(options['enable_thinking']).lower(),
            'KG_BOOK_ID': str(payload.get('book_id') or ''),
            'KG_WORKBENCH_FULL_BOOK_EXTRACTION': str(bool(book_source)).lower(),
            'KG_EXTRACTION_RESUME_RUN_ID': resume_id,
            "TRIPLET_MARKDOWN_FILE": str(markdown_path),
            "TRIPLET_OUTPUT_JSON": str(outputs["accepted"]),
            "TRIPLET_REJECTED_JSON": str(outputs["rejected"]),
            "TRIPLET_EVIDENCE_MD": str(outputs["evidence"]),
            "TRIPLET_BOOK_NAME": output_stem,
            "KG_RUN_ID": run_id,
            "KG_REVIEW_MODE": str(payload.get("review_mode") or "active"),
            "TRIPLET_ONTOLOGY_RELEASE": str(release.path),
            "EXTRACTION_MAX_WORKERS": str(performance["max_workers"]),
            "KG_LLM_RPM_LIMIT": str(performance["rpm_limit"]),
            "KG_LLM_TPM_LIMIT": str(performance["tpm_limit"]),
            "KG_RESUME_FROM_CHECKPOINT": str(performance["resume_from_checkpoint"]).lower(),
            'KG_EXTRACTION_FAIL_FAST_MODEL_ERRORS': 'true',
        })
        apply_model_env(env, model_config)
        with outputs["log"].open("w", encoding="utf-8", errors="replace") as log_file:
            process = subprocess.Popen(
                [sys.executable, "-u", "-m", "extract_triplets.extrct", "--ontology-release", str(release.path), "--review-mode",
                 str(payload.get("review_mode") or "active")],
                cwd=ROOT,
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        triplet_job = {
            "process": process,
            "book_id": payload.get('book_id'),
            "started_at": now_iso(),
            "markdown_path": markdown_path,
            "output_stem": output_stem,
            "run_id": run_id,
            "performance": performance,
            "model": sanitize_model_record(model_config),
            "outputs": outputs,
            **release.binding(),
        }
    return triplet_status()


def stop_triplet_extraction():
    with triplet_lock:
        job = triplet_job
        if job and job['process'].poll() is None:
            job['process'].terminate()
            try:
                job['process'].wait(timeout=5)
            except subprocess.TimeoutExpired:
                job['process'].kill()
                job['process'].wait(timeout=5)
            job.update(stopped=True, finished_at=now_iso())
    return triplet_status()


def ontology_releases():
    catalog = ReleaseCatalog(ROOT / "runs" / "ontology_releases")
    current = catalog.current()
    return {"current": ({**current.binding(), "application_profile": current.application_profile}
                        if current else None), "history": catalog.history()}


def inspect_ontology_import(payload):
    source = ontology.safe_root_path(payload.get("source_path"), ROOT / "ontology" / "ontology.json")
    def read(field, default):
        value = payload.get(field)
        if not value:
            return default
        return json.loads(ontology.safe_root_path(value, ROOT).read_text(encoding="utf-8-sig"))
    request = OntologyImportRequest(source=source, method_manifest=read("method_manifest_path", {}),
                                    validation_report=read("validation_report_path", {}),
                                    requirements=read("requirements_path", []),
                                    competency_questions=read("competency_questions_path", []))
    return create_draft(request, provider=payload.get("provider", "auto"),
                        quarantine=bool(payload.get("quarantine_invalid")),
                        draft_root=ROOT / "runs" / "ontology_imports", release_root=ROOT / "runs" / "ontology_releases")


def publish_ontology_import(payload):
    draft_root = (ROOT / "runs" / "ontology_imports").resolve()
    path = ontology.safe_root_path(payload.get("draft_path"), draft_root)
    if path.parent != draft_root:
        raise ValueError("only a frozen import draft can be published")
    release = publish_draft(
        path, expected_artifact_digest=payload.get("artifact_digest"),
        expected_base_release_id=payload.get("expected_base_release_id"),
        approved_by=payload.get("approved_by"), reason=payload.get("reason"),
        confirm_differences=bool(payload.get("confirm_profile_differences")),
        release_root=ROOT / "runs" / "ontology_releases")
    return {"status": "published", **release.binding(), "application_profile": release.application_profile}


def ontology_build_status(book_id=None):
    with ontology_lock:
        result = ontology_job.copy()
    if book_id is not None and result.get('book_id') != book_id:
        return {'exists': False, 'running': False}
    progress = result.get('progress') or {}
    seconds = elapsed(result.get('started_at'), result.get('finished_at'))
    done, total = progress.get('completed_chunks', 0), progress.get('total_chunks', 0)
    result.update(elapsed_sec=seconds, stage=progress.get('stage') or result.get('stage') or result.get('run_status') or 'preparing', progress={**progress, 'chunks_done': done, 'chunks_total': total, 'percent': done * 100 / total if total else 0, 'chunks_per_min': done * 60 / seconds if seconds else 0})
    return result


def run_ontology_build(markdown_path, review_mode, reviewer, base_policy, model_config, *, performance=None,
                       book_source=None, resume_successes_path=None):
    global ontology_job
    try:
        def progress(manifest):
            global ontology_job
            with ontology_lock:
                ontology_job = {**ontology_job, "run_id": manifest.get("run_id"),
                                "stage": 'failed' if manifest.get('status') == 'failed' else 'completed' if manifest.get('finished_at') else 'candidate_extraction',
                                "progress": manifest.get("progress", {})}
        manifest = ontology.run_extraction(
            markdown_path,
            review_mode=review_mode,
            base_policy=base_policy,
            model_config=model_config,
            performance=performance,
            progress_callback=progress,
            book_source=book_source,
            fail_fast_model_errors=True,
            tls_certificate_file=default_model_certificate_file(model_config),
            resume_successes_path=resume_successes_path,
        )
        with ontology_data_lock:
            result = ontology.review_result_for_build(manifest, review_mode, reviewer)
            result["run_id"] = manifest.get("run_id")
            result["run_status"] = manifest.get("status")
            result["run_dir"] = manifest.get("outputs", {}).get("run_dir")
            result["base_policy"] = manifest.get("config", {}).get("base_policy")
            result["model"] = sanitize_model_record(model_config)
            ontology.write_json(ontology.DEFAULT_REVIEW_RESULT_PATH, result)
            cache_ontology_result(result)
    except Exception as exc:
        with ontology_lock:
            ontology_job = {**ontology_job, "running": False, "stage": "failed", "run_status": "failed",
                            "error": str(exc), "failure": getattr(exc, 'failure', None), "finished_at": now_iso()}
    else:
        with ontology_lock:
            ontology_job = {
                **ontology_job,
                "running": False,
                "error": "",
                "finished_at": now_iso(),
                "run_id": manifest.get("run_id"),
                "run_status": manifest.get("status"),
                "run_dir": manifest.get("outputs", {}).get("run_dir"),
                "base_policy": manifest.get("config", {}).get("base_policy"),
                "model": sanitize_model_record(model_config),
                "ontology_release_id": manifest.get('ontology_release_id'),
                "auto_publish_summary": manifest.get('auto_publish_summary'),
            }


def start_ontology_build(payload):
    global ontology_job
    payload = bind_book_payload(payload)
    book_source = local_markdown_path(payload['markdown_path']) if payload.get('book_id') else None
    markdown_path = safe_markdown_path(payload.get('markdown_path'), book_source=book_source)
    review_mode = payload.get("review_mode", "manual")
    if review_mode not in {"manual", "hybrid", "auto"}:
        raise ValueError("review_mode 必须是 manual/hybrid/auto")
    base_policy = ontology.normalize_base_policy(payload.get("base_policy") or "draft")
    reviewer = str(payload.get("reviewer") or "human")
    model_config = resolve_model_config(payload.get("model_id"))
    resume_successes_path = None
    if resume_run_id := payload.get('resume_from_run_id'):
        if not re.fullmatch(r'\d{8}_\d{6}_[0-9a-f]{8}', str(resume_run_id)):
            raise ValueError('续跑的本体构建编号无效')
        old_dir = ROOT / 'runs' / 'ontology' / resume_run_id
        old_manifest = json.loads((old_dir / 'manifest.json').read_text(encoding='utf-8-sig'))
        if old_manifest.get('status') == 'running' or Path(old_manifest['markdown_path']).resolve() != markdown_path:
            raise ValueError('续跑必须使用已结束且属于同一本书的旧任务')
        resume_successes_path = old_dir / 'resume_successes.json'
        if not resume_successes_path.is_file():
            raise ValueError('旧任务缺少已核验的断点清单')
    from llm_runtime import performance_options
    performance = performance_options(payload if 'max_workers' in payload or 'ontology_max_workers' in payload else {'max_workers': 6, **payload}, prefix="ONTOLOGY")
    performance['max_output_tokens'] = extraction_options(payload)['max_output_tokens']
    for name in ('skip_llm_ontology_review', 'skip_human_ontology_review', 'auto_publish_ontology'):
        if name in payload:
            from llm_runtime import boolean
            performance[name] = boolean(payload[name])
    with ontology_lock:
        if ontology_job.get("running"):
            raise ValueError("本体抽取任务正在运行")
        ontology_job = {
            "exists": True,
            "book_id": payload.get('book_id'),
            "running": True,
            "error": "",
            "started_at": now_iso(),
            "markdown_path": rel_path(markdown_path),
            "review_mode": review_mode,
            "base_policy": base_policy,
            "model": sanitize_model_record(model_config),
            "performance": performance,
        }
        threading.Thread(
            target=run_ontology_build,
            args=(markdown_path, review_mode, reviewer, base_policy, model_config),
            kwargs={"performance": performance, "book_source": book_source,
                    "resume_successes_path": resume_successes_path},
            daemon=True,
            name="ontology-build",
        ).start()
        return ontology_job.copy()


def triplet_items_page(query):
    review_file = query.get("file", [""])[0]
    if review_file not in triplets.list_review_files():
        raise ValueError("非法或不存在的待审文件")
    relation = query.get("relation", [""])[0]
    min_confidence = triplets.parse_float_arg(query, "min_confidence")
    max_confidence = triplets.parse_float_arg(query, "max_confidence")
    include_done = query.get("include_done", ["0"])[0] == "1"
    page = max(1, int(query.get("page", ["1"])[0]))
    page_size = min(100, max(1, int(query.get("page_size", ["20"])[0])))
    filtered = []
    for item in triplets.load_review_items(review_file):
        if not isinstance(item, dict):
            continue
        if not include_done and triplets.review_status(item) in {"accepted", "rejected"}:
            continue
        confidence = triplets.confidence_value(item)
        if min_confidence is not None and confidence < min_confidence:
            continue
        if max_confidence is not None and confidence > max_confidence:
            continue
        if relation and triplets.item_relation(item) != relation:
            continue
        filtered.append(item)
    filtered.sort(key=lambda item: (triplets.item_relation(item), triplets.confidence_value(item)))
    start = (page - 1) * page_size
    return {
        "items": [triplets.item_for_response(review_file, item) for item in filtered[start:start + page_size]],
        "total": len(filtered),
        "page": page,
        "page_size": page_size,
    }


def cache_ontology_result(result):
    global ontology_cache_key, ontology_cache_result
    path = ontology.DEFAULT_REVIEW_RESULT_PATH
    stat = path.stat() if path.exists() else None
    ontology_cache_key = (stat.st_mtime_ns, stat.st_size) if stat else None
    ontology_cache_result = result


def cached_ontology_result():
    global ontology_cache_key, ontology_cache_result
    with ontology_data_lock:
        path = ontology.DEFAULT_REVIEW_RESULT_PATH
        stat = path.stat() if path.exists() else None
        key = (stat.st_mtime_ns, stat.st_size) if stat else None
        if ontology_cache_result is None or key != ontology_cache_key:
            ontology_cache_result = ontology.get_review_result()
            ontology_cache_key = key
        return ontology_cache_result


def ontology_overview(result=None):
    result = result if result is not None else cached_ontology_result()
    pending = result.get("pending_review_candidates", [])
    cleanup_count = sum(ontology_review_quality(item)["needs_cleanup"] for item in pending)
    summary = dict(result.get("summary", {}))
    summary["actionable_pending"] = len(pending) - cleanup_count
    summary["cleanup_pending"] = cleanup_count
    return {
        "summary": summary,
        "source_file": result.get("source_file", ""),
        "review_mode": result.get("review_mode", ""),
        "generated_at": result.get("generated_at", ""),
        "run_id": result.get("run_id", ""),
        "run_status": result.get("run_status", ""),
        "run_dir": result.get("run_dir", ""),
        "base_policy": result.get("base_policy", ""),
        "model": result.get("model", {}),
        "ontology_release_id": result.get('ontology_release_id'),
        "auto_publish_summary": result.get('auto_publish_summary'),
        "publication_status": result.get('publication_status'),
        "errors": result.get("errors", []),
    }


def ontology_items_page(query):
    status = query.get("status", ["pending_review_candidates"])[0]
    if status not in {
        "pending_review_candidates", "accepted_candidates",
        "rejected_candidates", "deferred_candidates", "cleanup_candidates",
    }:
        raise ValueError("无效的审核状态")
    keyword = query.get("keyword", [""])[0].strip().lower()
    page = max(1, int(query.get("page", ["1"])[0]))
    page_size = min(100, max(1, int(query.get("page_size", ["20"])[0])))
    result = cached_ontology_result()
    if status in {"pending_review_candidates", "cleanup_candidates"}:
        needs_cleanup = status == "cleanup_candidates"
        items = [
            item for item in result.get("pending_review_candidates", [])
            if ontology_review_quality(item)["needs_cleanup"] == needs_cleanup
        ]
    else:
        items = result.get(status, [])
    if keyword:
        items = [item for item in items if keyword in json.dumps(item, ensure_ascii=False).lower()]
    start = (page - 1) * page_size
    return {
        "items": [enrich_ontology_item(item) for item in items[start:start + page_size]],
        "total": len(items),
        "page": page,
        "page_size": page_size,
    }


def ontology_review_quality(item):
    quality = describe_quality(item)
    quality["approval_errors"] = approval_errors(item)
    quality["needs_cleanup"] = quality["needs_cleanup"] or bool(quality["approval_errors"])
    return quality


def enrich_ontology_item(item):
    enriched = ontology.enrich_candidate_for_response(item)
    enriched["review_quality"] = ontology_review_quality(item)
    return enriched


def run_ontology_review(payload):
    source_path = ontology.safe_root_path(payload.get("source_path"), ontology.DEFAULT_CANDIDATES_PATH)
    review_mode = payload.get("review_mode", "manual")
    if review_mode not in {"manual", "hybrid", "auto"}:
        raise ValueError("review_mode 必须是 manual/hybrid/auto")
    with ontology_data_lock:
        result = ontology.build_review_from_candidates(
            source_path, review_mode, payload.get("reviewer", "human")
        )
        cache_ontology_result(result)
        return ontology_overview(result)


def decide_ontology(payload):
    with ontology_data_lock:
        current = cached_ontology_result()
        candidate_id = payload.get("candidate_id", "")
        decision = payload.get("decision", "")
        if decision not in {"accept", "modify", "reject", "defer"}:
            raise ValueError("无效的审核决定")
        candidate = next(
            (item for key in (
                "pending_review_candidates", "accepted_candidates",
                "rejected_candidates", "deferred_candidates",
            ) for item in current.get(key, []) if item.get("candidate_id") == candidate_id),
            None,
        )
        if candidate is None:
            raise ValueError("未找到待审核候选项")
        if decision in {"accept", "modify"}:
            modifications = payload.get("modifications")
            if decision == "modify" and (not isinstance(modifications, dict) or not modifications):
                raise ValueError("修改后通过需要提交字段修改")
            effective = {**candidate, **(modifications or {})} if decision == "modify" else candidate
            errors = approval_errors(effective)
            if errors:
                raise ValueError("候选字段不完整：" + "；".join(errors))
        updated = ontology.apply_user_decision(
            current,
            candidate_id=candidate_id,
            user_decision=decision,
            reviewer=payload.get("reviewer", "human"),
            review_comment=payload.get("comment"),
            modifications=payload.get("modifications"),
        )
        if len(updated.get("errors", [])) > len(current.get("errors", [])):
            raise ValueError(updated["errors"][-1].get("message", "审核失败"))
        ontology.write_json(ontology.DEFAULT_REVIEW_RESULT_PATH, updated)
        ontology.write_json(ontology.DEFAULT_REVIEW_LOG_PATH, updated.get("review_log", []))
        cache_ontology_result(updated)
        return {"ok": True}


def frontend_file_for(request_path):
    if request_path in {"/", "/books", "/extract", "/review", "/graph", "/ontology", "/triplet-extract", "/triplet-review", "/review-monitor"} or re.fullmatch(r"/books/[^/]+/ontology", request_path):
        path = FRONTEND_DIR / "index.html"
    elif request_path.startswith("/assets/"):
        path = FRONTEND_DIR / unquote(request_path).lstrip("/")
    else:
        return None
    path = path.resolve()
    if FRONTEND_DIR.resolve() not in [path, *path.parents] or not path.is_file():
        return None
    return path


class WorkbenchHandler(triplets.ReviewHandler, ontology.OntologyBuildHandler):
    """Serve both existing business APIs under one origin."""

    def send_file(self, path):
        path = Path(path)
        body = path.read_bytes()
        content_type = {
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".woff": "font/woff",
            ".woff2": "font/woff2",
            ".ttf": "font/ttf",
        }.get(path.suffix.lower(), mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        query = parse_qs(urlparse(self.path).query)
        try:
            if path == '/api/health':
                self.send_json(health_status())
            elif path == '/api/books':
                self.send_json(book_catalog().list_books(active_corpus_path(ROOT)))
            elif path == '/api/book-experiments':
                self.send_json({'items': book_experiment_tasks(ROOT, query.get('book_id', [None])[0])})
            elif re.fullmatch(r'/api/books/[^/]+/ontology', path):
                self.send_json(book_catalog().ontology(unquote(path.split('/')[-2]), query.get('release_id', [None])[0]))
            elif path == '/api/triplets/audit-jobs/active':
                self.send_json(get_default_service().active_job(query.get('run_id', [None])[0]))
            elif path == '/api/triplets/audit-jobs/overview':
                self.send_json(get_default_service().audit_jobs_overview())
            elif path.startswith("/api/review-monitor/"):
                self.send_json(ReviewMonitor().get(path, query))
            elif path == "/api/triplets/runs":
                page, size = max(1, int(query.get('page', ['1'])[0])), min(100, max(1, int(query.get('page_size', ['20'])[0])))
                if query.get('book_id') or query.get('markdown_path'):
                    runs = workbench_runs(query)
                    self.send_json({'items': runs[(page-1)*size:page*size], 'total': len(runs), 'page': page, 'page_size': size})
                else:
                    result = get_default_service().runs(page, size)
                    self.send_json({**result, 'items': workbench_runs(query, result['items'])})
            elif path == "/api/triplets/config-status":
                self.send_json(get_default_service().config_status())
            elif path == '/api/triplets/items' and not query.get('file'):
                self.send_json(workbench_items(query))
            elif path == '/api/triplets/summary' and not query.get('file'):
                self.send_json(workbench_summary(query))
            elif re.fullmatch(r"/api/triplets/audit-jobs/[^/]+", path):
                self.send_json(get_default_service().job(path.rsplit("/", 1)[-1]))
            elif re.fullmatch(r"/api/triplets/candidates/[^/]+/audit", path):
                candidate_id = path.split("/")[-2]
                self.send_json(get_default_service().audit(candidate_id, query.get("audit_id", [None])[0]))
            elif re.fullmatch(r"/api/triplets/candidates/[^/]+/revision-history", path):
                from review_agent.revision_loop import history
                with get_default_service().repository.connect() as connection:self.send_json(history(connection,path.split('/')[-2]))
            elif re.fullmatch(r"/api/triplets/candidates/[^/]+/mapping-options", path):
                from review_agent.mapping_picker import options
                self.send_json(options(get_default_service().repository, unquote(path.split("/")[-2]),
                    revision=int(query.get("revision", ["0"])[0]), field=query.get("field", ["relation"])[0],
                    query=query.get("q", [""])[0], relation_id=query.get("relation_id", [None])[0],
                    selected_id=query.get("selected_id", [None])[0]))
            elif re.fullmatch(r"/api/triplets/splits/[^/]+", path):
                from review_agent.revision_service import RevisionService
                self.send_json(RevisionService(get_default_service().repository).split(path.rsplit('/',1)[-1]))
            elif re.fullmatch(r"/api/triplets/candidates/[^/]+", path):
                candidate_id = path.rsplit("/", 1)[-1]
                revision = query.get("revision", [None])[0]
                self.send_json(get_default_service().candidate(
                    candidate_id, int(revision) if revision is not None else None,
                    **({'include_review': True} if query.get('include_review', ['0'])[0] == '1' else {})
                ))
            elif re.fullmatch(r"/api/triplets/evidence/[^/]+/context", path):
                evidence_id = path.split("/")[-2]
                self.send_json(get_default_service().evidence_context(
                    evidence_id, before=int(query.get("before", ["1"])[0]),
                    after=int(query.get("after", ["1"])[0]),
                    audit_id=query.get("audit_id", [None])[0],
                    round_id=int(query["round_id"][0]) if query.get("round_id") else None,
                ))
            elif path == "/api/triplets/items":
                self.send_json(triplet_items_page(query))
            elif path == "/api/ontology/overview":
                self.send_json(ontology_overview())
            elif path == "/api/ontology/items":
                self.send_json(ontology_items_page(parse_qs(urlparse(self.path).query)))
            elif path == "/api/ontology/extensions":
                from ontology_review.service import OntologyReviewService
                self.send_json(OntologyReviewService(get_default_service()).list(query.get("status", [None])[0]))
            elif re.fullmatch(r"/api/ontology/extensions/[^/]+", path):
                from ontology_review.service import OntologyReviewService
                self.send_json(OntologyReviewService(get_default_service()).detail(path.rsplit("/", 1)[-1]))
            elif path == "/api/ontology/releases":
                self.send_json(ontology_releases())
            elif path.startswith("/api/triplets/"):
                self.dispatch_legacy(triplets.ReviewHandler.do_GET, "/api/triplets")
            elif path.startswith("/api/ontology/") and path != "/api/ontology/build-status":
                self.dispatch_legacy(ontology.OntologyBuildHandler.do_GET, "/api/ontology")
            elif path == "/api/init":
                self.send_json({"markdown_files": list_markdown_files(), "model_configs": list_model_configs()["models"]})
            elif path == "/api/models":
                self.send_json(list_model_configs())
            elif path == "/api/triplet/status":
                self.send_json(triplet_monitor_status(query.get('book_id', [None])[0]))
            elif path == "/api/ontology/build-status":
                self.send_json(ontology_build_status(query.get('book_id', [None])[0]))
            else:
                frontend_path = frontend_file_for(path)
                if frontend_path:
                    self.send_file(frontend_path)
                elif path == "/" and not FRONTEND_DIR.exists():
                    self.send_json({"error": "前端未构建，请在 frontend/workbench 中运行 npm install 和 npm run build"}, 503)
                else:
                    self.send_json({"error": "not found"}, 404)
        except NotFoundError as exc:
            self.send_json({"error": str(exc)}, 404)
        except (ConflictError, ReleaseConflictError) as exc:
            self.send_json({"error": str(exc), "reason_codes": ["VERSION_CONFLICT"]}, 409)
        except MonitorUnavailable as exc:
            self.send_json({"error": str(exc), "reason_codes": ["MONITOR_SOURCE_UNAVAILABLE"]}, 503)
        except ServiceUnavailableError as exc:
            self.send_json({"error": str(exc), "reason_codes": ["MODEL_MODE_UNAVAILABLE"]}, 503)
        except (ValueError, ValidationError, FileNotFoundError) as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == '/api/books/upload':
                self.send_json(self.upload_books(), 201)
            elif path == '/api/books/import-preview':
                self.send_json(self.upload_books(preview=True))
            elif path == '/api/triplet/stop':
                self.send_json(stop_triplet_extraction())
            elif path == "/api/triplets/audit-jobs":
                self.send_json(get_default_service().create_audit_job(self.read_payload()), 202)
            elif path == '/api/triplets/audit-models/check':
                self.read_payload()
                self.send_json(get_default_service().check_paused_audit_models())
            elif re.fullmatch(r'/api/triplets/audit-jobs/[^/]+/resume', path):
                self.read_payload()
                self.send_json(get_default_service().resume_audit_job(path.split('/')[-2]), 202)
            elif re.fullmatch(r"/api/triplets/audit-jobs/[^/]+/cancel", path):
                self.send_json(get_default_service().cancel_job(path.split("/")[-2]))
            elif re.fullmatch(r"/api/triplets/candidates/[^/]+/split-proposals", path):
                from review_agent.review_actions import propose_split
                self.send_json(propose_split(get_default_service(),path.split('/')[-2],self.read_payload()),201)
            elif path == '/api/triplets/bounded-review-jobs':
                from review_agent.review_actions import submit
                self.send_json(submit(get_default_service(),self.read_payload()),202)
            elif re.fullmatch(r"/api/triplets/splits/[^/]+/apply", path):
                from review_agent.revision_service import RevisionService
                self.send_json(RevisionService(get_default_service().repository).apply_split(path.split('/')[-2]))
            elif re.fullmatch(r"/api/triplets/candidates/[^/]+/reaudit", path):
                payload = self.read_payload()
                self.send_json(get_default_service().create_reaudit_job(
                    path.split("/")[-2], payload
                ), 202)
            elif re.fullmatch(r"/api/triplets/candidates/[^/]+/human-bundles", path):
                from review_agent.human_evidence import create_human_bundle
                payload = self.read_payload()
                payload["candidate_id"] = path.split("/")[-2]
                payload["reviewer"] = get_default_service().config.get("local_operator", "local_operator")
                from review_agent.admission import relation_review_policy
                service = get_default_service()
                self.send_json(create_human_bundle(service.repository, payload,
                    admission_policy=relation_review_policy(service.config)), 201)
            elif path == '/api/triplets/annotations':
                self.send_json(get_default_service().import_annotation(self.read_payload()),201)
            elif path == "/api/triplets/decision":
                payload = self.read_payload()
                if payload.get("file"):
                    original_path = self.path
                    try:
                        self.path = "/api/decision"
                        self.handle_decision(payload)
                    finally:
                        self.path = original_path
                else:
                    self.send_json(get_default_service().decide(payload))
            elif path.startswith("/api/triplets/"):
                self.dispatch_legacy(triplets.ReviewHandler.do_POST, "/api/triplets")
            elif re.fullmatch(r"/api/ontology/extensions/[^/]+/(review|publish|rebase|decision)", path):
                from ontology_review.service import OntologyReviewService
                service = OntologyReviewService(get_default_service())
                extension_id, action = path.split("/")[-2:]
                payload = self.read_payload()
                if action == "review": self.send_json(service.create_job(extension_id, payload), 202)
                elif action == "publish": self.send_json(service.publish(extension_id, payload), 201)
                elif action == "rebase": self.send_json(service.publisher.rebase(extension_id, payload.get("expected_row_version"), payload.get("expected_base_release_id")))
                else: self.send_json(service.decide(extension_id, payload))
            elif path == "/api/ontology/review-run":
                self.send_json(run_ontology_review(self.read_payload()))
            elif path == "/api/ontology/import":
                self.send_json(inspect_ontology_import(self.read_payload()), 201)
            elif path == "/api/ontology/releases":
                self.send_json(publish_ontology_import(self.read_payload()), 201)
            elif path == '/api/ontology/rollback':
                from ontologyBuild.release_service import rollback_release
                payload = self.read_payload()
                if not payload.get('expected_base_release_id'):
                    raise ValueError('rollback requires the current release ID')
                release = rollback_release(str(payload.get('release_id') or ''), ROOT / 'runs' / 'ontology_releases',
                    formal_path=ROOT / 'ontology' / 'ontology.json',
                    expected_base_release_id=payload['expected_base_release_id'])
                self.send_json({**release.binding(), 'status': 'rolled_back'})
            elif path == "/api/ontology/freeze":
                payload = self.read_payload()
                ontology_path = ontology.safe_root_path(
                    payload.get("ontology_path"), ROOT / "ontology" / "ontology.json"
                )
                result = freeze_ontology(
                    ontology_path, ontology.safe_root_path(payload.get("output_root"), ROOT / "runs" / "ontology_releases"),
                    approved_event_id=payload.get("approved_event_id"),
                )
                self.send_json(result, 201 if result.get("ok") else 422)
            elif path == "/api/ontology/review-decision":
                self.send_json(decide_ontology(self.read_payload()))
            elif path.startswith("/api/ontology/") and path != "/api/ontology/build-run":
                self.dispatch_legacy(ontology.OntologyBuildHandler.do_POST, "/api/ontology")
            elif path == "/api/triplet/start":
                self.send_json(start_triplet_extraction(self.read_payload()))
            elif path == "/api/ontology/build-run":
                self.send_json(start_ontology_build(self.read_payload()), 202)
            elif path == "/api/models":
                self.send_json(create_model_config(self.read_payload()), 201)
            else:
                self.send_json({"error": "not found"}, 404)
        except (UploadTooLarge, ImportTooLarge) as exc:
            self.send_json({'error': str(exc)}, 413)
        except NotFoundError as exc:
            self.send_json({"error": str(exc)}, 404)
        except (ConflictError, ReleaseConflictError) as exc:
            self.send_json({"error": str(exc), "reason_codes": ["VERSION_CONFLICT"]}, 409)
        except AuditModelsPaused as exc:
            self.send_json({'error': str(exc), 'reason_codes': ['AUDIT_MODELS_PAUSED'], 'paused_models': exc.models}, 503)
        except ServiceUnavailableError as exc:
            self.send_json({"error": str(exc), "reason_codes": ["MODEL_MODE_UNAVAILABLE"]}, 503)
        except UnprocessableEntityError as exc:
            self.send_json({"error": str(exc), "reason_codes": ["INVALID_FEEDBACK"]}, 422)
        except (ValueError, ValidationError, FileNotFoundError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": str(exc)}, 500)

    def upload_books(self, preview=False):
        length = int(self.headers.get('Content-Length', '0'))
        # Multipart may contain several bounded files; bound the whole request as well.
        if length <= 0:
            raise ValueError('上传内容不能为空')
        if length > UPLOAD_LIMIT * 5 + 65536:
            raise UploadTooLarge('一次上传总大小不能超过 100 MB')
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError('上传内容不完整')
        content_type = self.headers.get('Content-Type', '')
        catalog = book_catalog()
        if content_type.split(';')[0].strip().lower() == 'application/json':
            if preview:
                raise ValueError('请使用 multipart/form-data 上传分卷文件')
            payload = json.loads(raw.decode('utf-8'))
            if not isinstance(payload.get('content'), str):
                raise ValueError('content 必须是 UTF-8 文本')
            book = catalog.upload(payload.get('filename'), payload['content'])
            return {'book': book, 'books': [book]}
        if not content_type.lower().startswith('multipart/form-data'):
            raise ValueError('上传需要 JSON 或 multipart/form-data')
        message = BytesParser(policy=email_policy).parsebytes(b'Content-Type: ' + content_type.encode('ascii') + b'\r\nMIME-Version: 1.0\r\n\r\n' + raw)
        if not message.is_multipart():
            raise ValueError('无效的 multipart 上传')
        files = [(part.get_filename(), part.get_payload(decode=True)) for part in message.iter_parts() if part.get_param('name', header='content-disposition') == 'file' and part.get_filename()]
        if not files:
            raise ValueError('请选择至少一个 Markdown 文件')
        fields = {part.get_param('name', header='content-disposition'): part.get_payload(decode=True).decode('utf-8') for part in message.iter_parts() if not part.get_filename() and part.get_param('name', header='content-disposition') in {'merge', 'title', 'order', 'join_mode'}}
        if preview or fields.get('merge') == '1':
            from workbench_import import analyse_import
            options = {'title': fields.get('title'), 'order': json.loads(fields['order']) if fields.get('order') else None, 'join_mode': fields.get('join_mode', 'auto')}
            if preview:
                plan, _ = analyse_import(files, **options)
                return plan
            book, plan = catalog.import_book(files, **options)
            return {'book': book, 'books': [book], 'import': plan}
        books = [catalog.upload(name, content) for name, content in files]
        return {'book': books[0], 'books': books}

    def dispatch_legacy(self, handler, prefix):
        original_path = self.path
        try:
            self.path = "/api" + original_path[len(prefix):]
            handler(self)
        finally:
            self.path = original_path


def main():
    server = ThreadingHTTPServer((HOST, PORT), WorkbenchHandler)
    server.daemon_threads = True
    print(f"知识图谱审核工作台: http://{HOST}:{PORT}")
    print("按 Ctrl+C 停止服务")
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
