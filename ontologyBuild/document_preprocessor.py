"""Ontology-specific Markdown preprocessing and chunk filtering."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from document.snapshot import read_snapshot
from document.index_integrity import portable_index
from ontologyBuild.config import OntologyPipelineConfig

try:
    from document.hierarchy_index import (
        build_document_index,
        normalize_document_id,
        split_markdown_text,
    )
    from ontologyBuild.directory_guided_builder import build_module_index, clean_term
except ImportError:
    from document.hierarchy_index import build_document_index, normalize_document_id, split_markdown_text
    from directory_guided_builder import build_module_index, clean_term


SPLITTER_VERSION = "ontology_preprocess_v3"
FILTER_VERSION = "ontology_chunk_filter_v3"
EXERCISE_TITLE = re.compile(
    r"(?:本章)?(?:习题|思考题|练习题|课后习题|复习题|自测题|实验题|上机题|编程题|思考与练习|复习思考题|exercises?|problems?)", re.I)
REFERENCE_TITLE = re.compile(
    r"(?:本章)?(?:参考文献|参考书目|延伸阅读|推荐阅读|进一步阅读|索引|附录|致谢|references?|bibliography|further\s+reading|index|appendix)", re.I)
CODE_TITLE = re.compile(r"代码清单|程序清单|示例代码|实现代码|完整代码|源码|伪代码|code\s+listing", re.I)
CODE_LINE = re.compile(
    r"^\s*(?:#include\b|import\s+|from\s+\S+\s+import\b|(?:def|class|void|int|char|struct|public|private|static|const|var|let|function)\s+"
    r"|return\b|(?:if|for|while|switch)\s*\(|//|/\*|\*/|[{};])")
FENCE = re.compile(r"^ {0,3}(?P<fence>(?P<mark>[`~])(?P=mark){2,})[^\n]*\n.*?^ {0,3}(?P=fence)(?P=mark)*[ \t]*$", re.M | re.S)
DISPLAY_MATH = re.compile(
    r"^[ \t]*(?:\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]|"
    r"\\begin\{(?P<environment>equation\*?|align\*?|aligned|gather\*?|multline\*?)\}"
    r"[\s\S]*?\\end\{(?P=environment)\})[ \t]*$", re.M)
INLINE_MATH = re.compile(r"\$[^$\n]+\$|\\\([^\n]*?\\\)")
MATH_COMMAND = re.compile(r"\\[A-Za-z]+")
SYMBOL_OPERATOR = re.compile(r"[=<>+*/^_≤≥≈≠∑∏∫√×÷−]|\\[A-Za-z]+")
DEFINITION = re.compile(r"定义为|称为|是指|指的是|定义[:：]|基本概念|基本原理|\bis defined as\b|\bis called\b|\brefers to\b", re.I)
MATH_PROSE_CUE = re.compile(r"用于|属于")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_markdown(path: str | Path) -> str:
    return read_snapshot(path)["canonical_text"]


def normalize_heading_number(title: str) -> str:
    """Remove only complete heading numbering patterns and keep lexical text intact."""
    value = re.sub(r"^\s{0,3}#{1,6}\s*", "", str(title or "").strip())
    value = re.sub(r"^\s*第[\d一二三四五六七八九十百]+[章节篇部]\s*", "", value)
    value = re.sub(r"^\s*\d+(?:[.．]\d+){0,5}\s+", "", value)
    value = re.sub(r"^\s*[（(]?\d+[）).．、]\s*", "", value)
    return value.strip().rstrip(":：").rstrip()


def _breadcrumb_parts(chunk: dict[str, Any]) -> list[str]:
    return [part.strip() for part in str(chunk.get("breadcrumb_path") or "").split(">") if part.strip()]


def _compact_size(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _prose_size(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]|[A-Za-z]{3,}", text))


def _body_filter_reason(content: str, headings: list[str]) -> str | None:
    body = re.sub(r"(?m)^ {0,3}#{1,6}[ \t]+[^\n]*", "", content)
    fenced_size = sum(_compact_size(match[0]) for match in FENCE.finditer(body))
    unfenced = FENCE.sub("\n", body)
    lines = [line.strip() for line in unfenced.splitlines() if line.strip()]
    prose_lines = [line for line in lines if not (CODE_LINE.match(line) or line.endswith((";", "{", "}")))]
    code_count = len(lines) - len(prose_lines)
    prose = "\n".join(prose_lines)
    named_code = any(CODE_TITLE.fullmatch(part) for part in headings)
    if (_prose_size(prose) <= 35 and not DEFINITION.search(prose)
            and (fenced_size * 100 >= 55 * max(1, _compact_size(body))
                 or (len(lines) >= (1 if named_code else 6) and code_count * 100 >= 60 * len(lines)))):
        return "code_listing"
    math_size = sum(_compact_size(match[0]) for match in DISPLAY_MATH.finditer(unfenced))
    remaining = DISPLAY_MATH.sub("\n", unfenced)
    prose = []
    for line in remaining.splitlines():
        stripped = line.strip()
        if (SYMBOL_OPERATOR.search(stripped)
                and not _prose_size(MATH_COMMAND.sub("", stripped))):
            math_size += _compact_size(stripped)
        else:
            prose.append(INLINE_MATH.sub("", line))
    prose = "\n".join([*headings, *prose])
    if (math_size * 100 > 55 * _compact_size(unfenced)
            and not DEFINITION.search(prose) and not MATH_PROSE_CUE.search(prose)):
        return "math_derivation"
    return None


def classify_chunk(chunk: dict[str, Any]) -> tuple[str, str]:
    parts = [normalize_heading_number(part) for part in _breadcrumb_parts(chunk)]
    root = parts[0] if parts else ""
    content = str(chunk.get("content") or "").strip()
    compact = re.sub(r"\s+", "", content)

    if not compact:
        return "exclude", "empty"
    if re.fullmatch(r"[\d\-—_·.．…\s]+", compact):
        return "exclude", "page_or_separator"
    if re.search(r"^(封面|版权|出版|CIP|作者简介|总序|前言|序言)$", root):
        return "exclude", "front_matter"
    if any(re.fullmatch(r"目\s*录", part) for part in parts):
        return "exclude", "table_of_contents"
    if any(REFERENCE_TITLE.fullmatch(part) for part in parts):
        return "exclude", "reference_or_index"
    if any(EXERCISE_TITLE.fullmatch(part) for part in parts):
        return "exclude", "exercise_section"
    if reason := _body_filter_reason(content, parts):
        return "exclude", reason
    if re.fullmatch(r"(?:[#*\s\dA-Za-z.．,，;；:：()（）+\-*/=<>_^{}\\$]+)", compact) and not re.search(r"[A-Za-z]{3,}", compact):
        return "exclude", "formula_or_symbol_only"
    return "include", "body"


def preprocess_markdown(
    markdown_path: str | Path,
    *,
    max_chunks: int | None = None,
    chunk_size: int = OntologyPipelineConfig.chunk_size,
    chunk_overlap: int = OntologyPipelineConfig.chunk_overlap,
    ontology_name: str | None = None,
    module_rules=(),
    frozen_filter_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    path = Path(markdown_path)
    if not path.exists():
        raise FileNotFoundError(f"找不到 Markdown 文件: {path}")
    snapshot = read_snapshot(path)
    text = snapshot["canonical_text"]
    document_id = normalize_document_id(path.name)
    splitter_version = f"{SPLITTER_VERSION}_chunk{chunk_size}_overlap{chunk_overlap}"
    chunks = split_markdown_text(
        text,
        document_id=document_id,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        splitter_version=splitter_version,
        snapshot=snapshot,
    )

    if frozen_filter_report is not None:
        frozen_items = frozen_filter_report["items"]
        if (frozen_filter_report["splitter_version"] != splitter_version
                or [item["chunk_id"] for item in frozen_items] != [chunk["chunk_id"] for chunk in chunks]
                or any(item["decision"] not in {"include", "review", "exclude"} for item in frozen_items)):
            raise ValueError("frozen ontology filter report does not match the source scopes")
        decisions = [(item["decision"], item["reason"]) for item in frozen_items]
    else:
        decisions = [classify_chunk(chunk) for chunk in chunks]
    source_sha256 = sha256_text(text)
    chunk_report = []
    included = []
    for chunk, (decision, reason) in zip(chunks, decisions):
        record = {
            "chunk_id": chunk.get("chunk_id"),
            "section_id": chunk.get("section_id"),
            "breadcrumb_path": chunk.get("breadcrumb_path"),
            "decision": decision,
            "reason": reason,
        }
        chunk_report.append(record)
        if decision == "include":
            enriched = dict(chunk)
            enriched["source_document_sha256"] = source_sha256
            included.append(enriched)

    if max_chunks is not None:
        included = included[:max_chunks]

    module_index = build_module_index(included or chunks,ontology_name=ontology_name,module_rules=module_rules)
    document_index = build_document_index(chunks)
    return {
        "document_id": document_id,
        "source_path": str(path),
        "source_sha256": source_sha256,
        "generated_at": now_iso(),
        "all_chunks": chunks,
        "included_chunks": included,
        "module_index": module_index,
        "document_index": portable_index(document_index),
        "source_snapshot": snapshot,
        "chunk_filter_report": {
            "generated_at": now_iso(),
            "splitter_version": splitter_version,
            "filter_version": (frozen_filter_report.get("filter_version", "legacy")
                               if frozen_filter_report is not None else FILTER_VERSION),
            "total_chunks": len(chunks),
            "included_chunks": len(included),
            "excluded_chunks": sum(1 for item in chunk_report if item["decision"] == "exclude"),
            "review_chunks": sum(1 for item in chunk_report if item["decision"] == "review"),
            "items": chunk_report,
        },
    }


def write_preprocess_artifacts(data: dict[str, Any], run_dir: str | Path) -> None:
    run_path = Path(run_dir)
    run_path.mkdir(parents=True, exist_ok=True)
    for name, value in (
        ("document_index.json", data["document_index"]),
        ("chunk_filter_report.json", data["chunk_filter_report"]),
        ("ontology_modules.json", data["module_index"]),
    ):
        (run_path / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
