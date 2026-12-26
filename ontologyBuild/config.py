"""Configuration and model-client creation for ontology extraction."""

from __future__ import annotations

import os
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from ontologyBuild.domain_context import normalize_module_rules
from llm_runtime import boolean


TRUE_VALUES = {"1", "true", "yes", "on"}
FALSE_VALUES = {"0", "false", "no", "off"}
VALID_ENGINES = {"llm", "mock"}
VALID_BASE_POLICIES = {"strict", "draft"}
VALID_CORPUS_ROLES = {"build", "train", "validation", "test"}

PRUNING_ENV = {
    "min_class_support_chunks": "ONTOLOGY_MIN_CLASS_SUPPORT_CHUNKS",
    "min_relation_support_chunks": "ONTOLOGY_MIN_RELATION_SUPPORT_CHUNKS",
    "max_published_classes": "ONTOLOGY_MAX_CLASSES",
    "max_published_relations": "ONTOLOGY_MAX_RELATIONS",
    "exclude_instance_like": "ONTOLOGY_EXCLUDE_INSTANCE_LIKE",
    "keep_concept_vocabulary": "ONTOLOGY_KEEP_VOCABULARY_POOL",
}


def _legacy_candidate_defaults() -> dict[str, str]:
    """Read legacy single-file extractor defaults without exposing credentials."""
    try:
        from ontologyBuild import ontology_candidate
    except Exception:
        return {}
    return {
        "api_key": getattr(ontology_candidate, "API_KEY", "") or "",
        "base_url": getattr(ontology_candidate, "BASE_URL", "") or "",
        "model": getattr(ontology_candidate, "MODEL", "") or "",
    }


@dataclass(frozen=True)
class OntologyPipelineConfig:
    extraction_engine: str = "llm"
    review_mode: str = "manual"
    auto_accept_new: bool = True
    corpus_role: str = "build"
    timeout_seconds: int = 180
    max_retries: int = 4
    context_max_chars: int = 8000
    chunk_size: int = 2400
    chunk_overlap: int = 150
    max_output_tokens: int = 8192
    stream_responses: bool = True
    thinking_mode: str = 'disabled'
    compact_output: bool = True
    adaptive_retry_chunk_size: int = 1000
    adaptive_retry_chunk_overlap: int = 80
    base_policy: str = "strict"
    enable_shacl: bool = False
    enable_owl: bool = False
    model: str = ""
    api_key: str = ""
    openai_base_url: str = ""
    qwen_base_url: str = ""
    max_chunks: Optional[int] = None
    project_root: Path = Path(__file__).resolve().parents[1]
    domain: str = ""
    ontology_name: str = ""
    module_rules: tuple = ()
    ontology_max_workers: int = 6
    rpm_limit: int = 0
    tpm_limit: int = 0
    resume_from_checkpoint: bool = True
    checkpoint_dir: str = ""
    skip_llm_ontology_review: bool = True
    skip_human_ontology_review: bool = True
    auto_publish_ontology: bool = True
    fail_fast_model_errors: bool = False
    tls_certificate_file: str = ''
    min_class_support_chunks: int = 2
    min_relation_support_chunks: int = 2
    max_published_classes: int = 400
    max_published_relations: int = 120
    exclude_instance_like: bool = True
    keep_concept_vocabulary: bool = True

    def pruning_options(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in PRUNING_ENV}

    @classmethod
    def from_env(cls, environ: Optional[dict[str, str]] = None, **overrides: Any) -> "OntologyPipelineConfig":
        env = os.environ if environ is None else environ
        legacy_defaults = _legacy_candidate_defaults()

        def bool_env(name: str, default: bool = False) -> bool:
            value = str(env.get(name, "")).strip().lower()
            if not value:
                return default
            return value in TRUE_VALUES

        def int_env(name: str, default: int) -> int:
            value = str(env.get(name, "")).strip()
            if not value:
                return default
            try:
                return int(value)
            except ValueError as exc:
                raise ValueError(f"{name} 必须是整数") from exc

        max_chunks_value = str(env.get("ONTOLOGY_MAX_CHUNKS", "")).strip()
        max_chunks = int(max_chunks_value) if max_chunks_value else None
        values = {
            "domain": env.get("ONTOLOGY_DOMAIN", "").strip(),
            "ontology_name": env.get("ONTOLOGY_NAME", "").strip(),
            "module_rules": json.loads(env.get("ONTOLOGY_MODULE_RULES") or "[]"),
            "extraction_engine": env.get("ONTOLOGY_EXTRACTION_ENGINE", "llm").strip().lower(),
            "review_mode": env.get("ONTOLOGY_REVIEW_MODE", "manual").strip().lower(),
            "auto_accept_new": bool_env("ONTOLOGY_AUTO_ACCEPT_NEW", True),
            "corpus_role": env.get("ONTOLOGY_CORPUS_ROLE", "build").strip().lower(),
            "timeout_seconds": int_env("ONTOLOGY_TIMEOUT_SECONDS", 180),
            "max_retries": int_env("ONTOLOGY_MAX_RETRIES", 4),
            "context_max_chars": int_env("ONTOLOGY_CONTEXT_MAX_CHARS", 8000),
            "chunk_size": int_env("ONTOLOGY_CHUNK_SIZE", cls.chunk_size),
            "chunk_overlap": int_env("ONTOLOGY_CHUNK_OVERLAP", cls.chunk_overlap),
            "max_output_tokens": int_env("ONTOLOGY_MAX_OUTPUT_TOKENS", 8192),
            "stream_responses": boolean(env.get('ONTOLOGY_STREAM_RESPONSES', 'true')),
            "thinking_mode": env.get('ONTOLOGY_THINKING_MODE', 'disabled').strip().lower(),
            "compact_output": boolean(env.get('ONTOLOGY_COMPACT_OUTPUT', 'true')),
            "adaptive_retry_chunk_size": int_env("ONTOLOGY_ADAPTIVE_RETRY_CHUNK_SIZE", cls.adaptive_retry_chunk_size),
            "adaptive_retry_chunk_overlap": int_env("ONTOLOGY_ADAPTIVE_RETRY_CHUNK_OVERLAP", cls.adaptive_retry_chunk_overlap),
            "base_policy": env.get("ONTOLOGY_BASE_POLICY", "strict").strip().lower(),
            "enable_shacl": bool_env("ONTOLOGY_ENABLE_SHACL", False),
            "enable_owl": bool_env("ONTOLOGY_ENABLE_OWL", False),
            "model": env.get("ONTOLOGY_MODEL")
            or env.get("OPENAI_MODEL")
            or env.get("QWEN_MODEL")
            or legacy_defaults.get("model", ""),
            "api_key": env.get("OPENAI_API_KEY") or env.get("QWEN_API_KEY") or legacy_defaults.get("api_key", ""),
            "openai_base_url": env.get("OPENAI_BASE_URL", ""),
            "qwen_base_url": env.get("QWEN_BASE_URL") or legacy_defaults.get("base_url", ""),
            "max_chunks": max_chunks,
            "ontology_max_workers": int_env("ONTOLOGY_MAX_WORKERS", 6),
            "rpm_limit": int_env("KG_LLM_RPM_LIMIT", 0),
            "tpm_limit": int_env("KG_LLM_TPM_LIMIT", 0),
            "resume_from_checkpoint": boolean(env.get("KG_RESUME_FROM_CHECKPOINT", "true")),
            "checkpoint_dir": env.get("ONTOLOGY_CHECKPOINT_DIR", ""),
            "skip_llm_ontology_review": boolean(env.get('ONTOLOGY_SKIP_LLM_REVIEW', 'true')),
            "skip_human_ontology_review": boolean(env.get('ONTOLOGY_SKIP_HUMAN_REVIEW', 'true')),
            "auto_publish_ontology": boolean(env.get('ONTOLOGY_AUTO_PUBLISH', 'true')),
        }
        for name, env_name in PRUNING_ENV.items():
            default = getattr(cls, name)
            values[name] = (boolean(env.get(env_name) or str(default))
                            if isinstance(default, bool) else int_env(env_name, default))
        values.update(overrides)
        values['module_rules']=normalize_module_rules(values['module_rules'])
        config = cls(**values)
        config.validate()
        return config

    def validate(self) -> None:
        for name, value in self.pruning_options().items():
            default = getattr(type(self), name)
            if type(default) is bool:
                if type(value) is not bool:
                    raise ValueError(f"{PRUNING_ENV[name]} 必须是布尔值")
            else:
                minimum = int(name.startswith("min_"))
                if type(value) is not int or value < minimum:
                    raise ValueError(f"{PRUNING_ENV[name]} 必须是大于等于 {minimum} 的整数")
        if self.thinking_mode not in {'enabled', 'disabled', 'unset'}:
            raise ValueError('ONTOLOGY_THINKING_MODE must be enabled, disabled or unset')
        for name in ('skip_llm_ontology_review', 'skip_human_ontology_review', 'auto_publish_ontology', 'auto_accept_new', 'stream_responses', 'compact_output'):
            if type(getattr(self, name)) is not bool:
                raise ValueError(name + ' must be a boolean')
        if self.ontology_max_workers < 1 or self.rpm_limit < 0 or self.tpm_limit < 0:
            raise ValueError("并发数必须大于 0，RPM/TPM 限制不能小于 0")
        if not isinstance(self.resume_from_checkpoint, bool):
            raise ValueError("resume_from_checkpoint 必须是布尔值")
        if not isinstance(self.domain,str) or not isinstance(self.ontology_name,str):raise ValueError('domain and ontology_name must be strings')
        normalize_module_rules(self.module_rules)
        if self.extraction_engine not in VALID_ENGINES:
            raise ValueError(f"ONTOLOGY_EXTRACTION_ENGINE 必须是 {sorted(VALID_ENGINES)} 之一")
        if self.base_policy not in VALID_BASE_POLICIES:
            raise ValueError(f"ONTOLOGY_BASE_POLICY 必须是 {sorted(VALID_BASE_POLICIES)} 之一")
        if self.corpus_role not in VALID_CORPUS_ROLES:
            raise ValueError(f"ONTOLOGY_CORPUS_ROLE 必须是 {sorted(VALID_CORPUS_ROLES)} 之一")
        if self.review_mode not in {"manual", "hybrid", "auto"}:
            raise ValueError("ONTOLOGY_REVIEW_MODE 必须是 manual/hybrid/auto")
        if self.timeout_seconds <= 0:
            raise ValueError("ONTOLOGY_TIMEOUT_SECONDS 必须大于 0")
        if self.max_retries < 0:
            raise ValueError("ONTOLOGY_MAX_RETRIES 不能小于 0")
        if self.context_max_chars < 1000:
            raise ValueError("ONTOLOGY_CONTEXT_MAX_CHARS 不能小于 1000")
        if self.chunk_size < 100:
            raise ValueError("ONTOLOGY_CHUNK_SIZE 不能小于 100")
        if self.chunk_overlap < 0 or self.chunk_overlap >= self.chunk_size:
            raise ValueError("ONTOLOGY_CHUNK_OVERLAP 必须大于等于 0 且小于 ONTOLOGY_CHUNK_SIZE")
        if self.max_output_tokens <= 0:
            raise ValueError("ONTOLOGY_MAX_OUTPUT_TOKENS 必须大于 0")
        if self.adaptive_retry_chunk_size < 100:
            raise ValueError("ONTOLOGY_ADAPTIVE_RETRY_CHUNK_SIZE 不能小于 100")
        if (
            self.adaptive_retry_chunk_overlap < 0
            or self.adaptive_retry_chunk_overlap >= self.adaptive_retry_chunk_size
        ):
            raise ValueError(
                "ONTOLOGY_ADAPTIVE_RETRY_CHUNK_OVERLAP 必须大于等于 0 且小于 "
                "ONTOLOGY_ADAPTIVE_RETRY_CHUNK_SIZE"
            )
        if self.max_chunks is not None and self.max_chunks <= 0:
            raise ValueError("ONTOLOGY_MAX_CHUNKS 必须大于 0")


def configured_api_key(environ: Optional[dict[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return env.get("OPENAI_API_KEY") or env.get("QWEN_API_KEY") or _legacy_candidate_defaults().get("api_key", "")


def configured_base_url(config: OntologyPipelineConfig) -> str:
    return config.openai_base_url or config.qwen_base_url


def llm_verify_ssl(environ: Optional[dict[str, str]] = None) -> bool:
    """Resolve TLS verification without silently weakening the default."""
    env = os.environ if environ is None else environ
    value = str(env.get("KG_LLM_VERIFY_SSL", "true")).strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ValueError("KG_LLM_VERIFY_SSL 必须是 true/false")


def create_llm_client(config: OntologyPipelineConfig, *, environ: Optional[dict[str, str]] = None):
    """Create the OpenAI-compatible client only when a live LLM run is requested."""
    api_key = config.api_key or configured_api_key(environ)
    base_url = configured_base_url(config)
    if not api_key:
        raise ValueError("缺少 OPENAI_API_KEY 或 QWEN_API_KEY，不能执行真实 LLM 本体抽取")
    if not base_url:
        raise ValueError("缺少 OPENAI_BASE_URL 或 QWEN_BASE_URL，不能执行真实 LLM 本体抽取")
    if not config.model:
        raise ValueError("缺少 ONTOLOGY_MODEL，不能执行真实 LLM 本体抽取")

    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("缺少 openai 依赖，请先安装 openai 包") from exc
    try:
        import httpx
    except ImportError:
        return OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=config.timeout_seconds,
            max_retries=0,
        )
    verify = llm_verify_ssl(environ)
    if config.tls_certificate_file:
        from extract_triplets.tls import pinned_tls_context
        verify = pinned_tls_context(base_url, config.tls_certificate_file)
    client = OpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=config.timeout_seconds,
        max_retries=0,
        http_client=httpx.Client(
            timeout=config.timeout_seconds,
            trust_env=False,
            verify=verify,
            limits=httpx.Limits(max_connections=max(16, config.ontology_max_workers * 2),
                                max_keepalive_connections=max(8, config.ontology_max_workers)),
        ),
    )
    # Each source request owns its connection pool. Closing one failed stream
    # must never close the shared pool underneath another extraction worker.
    client._ontology_client_factory = lambda: create_llm_client(config, environ=environ)
    return client


def public_config(config: OntologyPipelineConfig) -> dict[str, Any]:
    """Return run configuration without credentials."""
    return {
        **config.pruning_options(),
        "domain":config.domain,
        "ontology_name":config.ontology_name,
        "module_rules":[{'name':n,'keywords':list(k)} for n,k in normalize_module_rules(config.module_rules)],
        "extraction_engine": config.extraction_engine,
        "review_mode": config.review_mode,
        "auto_accept_new": config.auto_accept_new,
        "corpus_role": config.corpus_role,
        "timeout_seconds": config.timeout_seconds,
        "max_retries": config.max_retries,
        "context_max_chars": config.context_max_chars,
        "chunk_size": config.chunk_size,
        "chunk_overlap": config.chunk_overlap,
        "max_output_tokens": config.max_output_tokens,
        "stream_responses": config.stream_responses,
        "thinking_mode": config.thinking_mode,
        "compact_output": config.compact_output,
        "adaptive_retry_chunk_size": config.adaptive_retry_chunk_size,
        "adaptive_retry_chunk_overlap": config.adaptive_retry_chunk_overlap,
        "base_policy": config.base_policy,
        "enable_shacl": config.enable_shacl,
        "enable_owl": config.enable_owl,
        "model": config.model,
        "api_key_configured": bool(config.api_key or configured_api_key()),
        "base_url_configured": bool(configured_base_url(config)),
        "tls_verify": llm_verify_ssl(),
        "max_chunks": config.max_chunks,
        "ontology_max_workers": config.ontology_max_workers,
        "rpm_limit": config.rpm_limit,
        "tpm_limit": config.tpm_limit,
        "resume_from_checkpoint": config.resume_from_checkpoint,
        "checkpoint_dir": config.checkpoint_dir,
        "skip_llm_ontology_review": config.skip_llm_ontology_review,
        "skip_human_ontology_review": config.skip_human_ontology_review,
        "auto_publish_ontology": config.auto_publish_ontology,
    }
