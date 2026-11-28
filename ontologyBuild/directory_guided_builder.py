import hashlib
import json
import os
import re
import sys
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from document.hierarchy_index import (  # noqa: E402
    normalize_document_id,
    split_markdown_text as split_markdown_with_hierarchy,
)
from ontologyBuild.candidate_quality import is_fragment_name  # noqa: E402
from ontologyBuild.domain_context import ontology_name_of, normalize_module_rules  # noqa: E402


MARKDOWN_FILE_PATH = os.environ.get(
    "ONTOLOGY_MARKDOWN_FILE",
    str(PROJECT_ROOT / "mdfiles" / "input.md"),
)
OUTPUT_JSON_PATH = PROJECT_ROOT / "ontologyBuild" / "ontology_candidates.json"
MODULES_JSON_PATH = PROJECT_ROOT / "ontologyBuild" / "ontology_modules.json"

RESULT_FIELDS = (
    "candidate_classes",
    "candidate_object_properties",
    "candidate_datatype_properties",
    "candidate_constraints",
    "ontology_mapping",
    "uncertain_candidates",
)

MODULE_RULES = ()

GENERIC_TITLES = {
    "绪论",
    "概述",
    "总论",
    "基本概念",
    "基本知识",
    "本章小结",
    "习题",
    "参考文献",
}

CLASS_SUFFIXES = ()

QUANTITY_SUFFIXES = ("数", "量", "值", "率", "度", "大小", "长度", "次数", "时间", "距离")

RELATION_PATTERNS = (
    ("影响", re.compile(r"影响")),
    ("决定", re.compile(r"决定")),
    ("导致", re.compile(r"导致")),
    ("产生", re.compile(r"产生")),
    ("作用于", re.compile(r"作用于")),
    ("用于", re.compile(r"用于")),
)

GENERIC_TERMS = {
    "方法", "模型", "理论", "系统", "过程", "方程", "算法", "装置", "机构",
    "部件", "现象", "效应", "参数", "质量", "速度", "时间", "距离", "坐标", "系数",
}

TERM_BAD_PREFIXES = ('本书', '本章', '本节', '为了', '因此', '所以', '但是', '式中', '如图所示')

TERM_CLAUSE_MARKERS = ('提供了', '存在着', '要经过', '只需要', '如图', '所示', '归结为', '简化为')

ENDPOINT_FORBIDDEN = ('本书', '本章', '本节', '为了', '如果', '虽然', '因为', '使得', '从而', '进而', '称为', '归结为', '简化为', '作用在', '可以使用', '能够通过')

ENDPOINT_SUFFIXES = ()

NON_OBJECT_GROUP_SUFFIXES = ("参数", "特性", "变量", "数量", "数值", "属性")


def read_markdown(markdown_path):
    path = Path(markdown_path)
    if not path.exists():
        raise FileNotFoundError(f"找不到 Markdown 文件: {path}")
    from document.snapshot import read_snapshot
    return read_snapshot(path)['canonical_text']


def stable_id(prefix, *parts):
    digest = hashlib.sha1("\n".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def split_path(breadcrumb_path):
    return [part.strip() for part in str(breadcrumb_path or "").split(">") if part.strip()]


def clean_term(value):
    value = str(value or "").strip()
    value = re.sub(r"^\s{0,3}#{1,6}\s*", "", value)
    value = re.sub(r"^\s*第[\d一二三四五六七八九十百]+[章节篇部]\s*", "", value)
    value = re.sub(r"^\s*\d+(?:[.．]\d+){1,5}\s+", "", value)
    value = re.sub(r"^\s*(?:[-*+]\s+|[（(]?\d+[）)、]\s*|\d+\.\s+)", "", value)
    # Bare trailing numbers can be standard/version identifiers. Strip only
    # explicitly marked TOC page fields, never a guessed numeric suffix.
    value = re.sub(r"\s*[·⋯…]{2,}\s*\d{1,4}$|\s+\.{2,}\s*\d{1,4}$|\s+(?:页码|page)\s*[:：]?\s*\d{1,4}$", "", value,flags=re.I).strip()
    value = value.strip(" *`")
    for left,right in (("《","》"),("“","”"),('"','"'),("'","'"),("【","】")):
        if value.startswith(left) and value.endswith(right):value=value[len(left):-len(right)].strip()
    value = re.sub(r"[，。；：、,.!?！？;:]+$", "", value).strip()
    value = re.sub(r"\s+", " ", value)
    if len(value) < 2 or len(value) > 120:
        return ""
    if value in GENERIC_TITLES:
        return ""
    return value


def is_domain_term(value, suffixes):
    # A generic word may be an explicitly owned attribute even when it would
    # be too vague as a standalone class candidate.
    return bool(value and value.endswith(suffixes) and (value in GENERIC_TERMS or not is_fragment_name(value)))


def is_quality_class_term(value, from_body=False):
    value = clean_term(value)
    if not value or value in GENERIC_TERMS or is_fragment_name(value, from_body):
        return False
    if from_body and len(value) > 120:
        return False
    if from_body and any(value.startswith(prefix) for prefix in TERM_BAD_PREFIXES):
        return False
    if from_body and any(marker in value for marker in TERM_CLAUSE_MARKERS):
        return False
    if re.search(r"[$\\={}]|(?:^|[^A-Za-z])(图|表|式)\d", value):
        return False
    # Semantic cues/real headings supply the hypothesis; a subject-specific
    # suffix vocabulary cannot decide whether an unfamiliar term is a class.
    return True


def clean_endpoint(value):
    value = clean_term(value)
    if not value:
        return ""
    value = re.sub(r"^(?:了|着|该|其|此|上述|这些|那些|它们|因此|所以|但|而|并|则|故|即|如)+", "", value)
    value = re.sub(r"(?:直接|主要|显著|较大|很大|会|将|也|又|既|不|所|就)+$", "", value)
    value = clean_term(value)
    if (
        not value
        or len(value) > 120
        or any(word in value for word in ENDPOINT_FORBIDDEN)
    ):
        return ""
    if re.search(r"[$\\={}]", value) or is_fragment_name(value, from_body=True):
        return ""
    if value.startswith('在') and value.endswith(('程度上','情况下','条件下','方面')):
        return ""
    return value


def infer_definition(name, text):
    match = re.search(rf"{re.escape(name)}(?:是指|是|指|称为|定义为)([^。；！？]{{4,120}})", text or "")
    return match.group(0).strip() if match else None


def infer_module_name(breadcrumb_path, module_rules=()):
    text = breadcrumb_path or ""
    for module_name, keywords in normalize_module_rules(module_rules):
        if any(keyword.casefold() in text.casefold() for keyword in keywords):
            return module_name
    parts = split_path(text)
    if len(parts) > 1:
        title = clean_term(parts[1])
        if title:
            return f"{title}子本体"
    title=clean_term(parts[0]) if parts else ''
    return f"{title}子本体" if title and title not in GENERIC_TITLES else "正文知识子本体"


def first_evidence(item):
    evidence = item.get("evidence") or []
    if not evidence:
        return None
    return evidence[0].get("chunk_id")


def module_ref(module, chunk):
    return {
        "ontology_name": module['ontology_name'],
        "module_id": module["module_id"],
        "module_name": module["name"],
        "directory_role": "module_partition",
        "note": "目录树仅用于划分子本体模块，不自动生成 subClassOf 关系。",
        "breadcrumb_path": chunk.get("breadcrumb_path"),
        "section_id": chunk.get("section_id"),
        "parent_section_id": chunk.get("parent_section_id"),
    }


def build_module_index(chunks, *, ontology_name=None, module_rules=()):
    name=ontology_name_of(ontology_name)
    rules=normalize_module_rules(module_rules)
    modules = {}
    chunk_modules = {}
    for chunk in chunks:
        breadcrumb_path = chunk.get("breadcrumb_path") or "正文"
        module_name = infer_module_name(breadcrumb_path,rules)
        module_id = stable_id("module",chunk.get('document_id',''),module_name)
        module = modules.setdefault(
            module_id,
            {
                "module_id": module_id,
                "name": module_name,
                "ontology_name": name,
                "keywords": list(next((k for n,k in rules if n==module_name),())),
                "directory_role": "module_partition",
                "source_paths": [],
                "section_ids": [],
                "chunk_ids": [],
            },
        )
        if breadcrumb_path not in module["source_paths"]:
            module["source_paths"].append(breadcrumb_path)
        if chunk.get("section_id") not in module["section_ids"]:
            module["section_ids"].append(chunk.get("section_id"))
        module["chunk_ids"].append(chunk["chunk_id"])
        chunk_modules[chunk["chunk_id"]] = module_ref(module, chunk)

    return {
        "ontology_name": name,
        "principle": "目录树用于划分子本体模块；标题父子关系不是本体类继承关系。",
        "modules": sorted(modules.values(), key=lambda item: item["name"]),
        "chunks": chunk_modules,
    }


def evidence(chunk, text):
    text = str(text or "").strip()
    if text and text not in chunk["content"]:
        text = chunk["content"][:180].strip()
    return [{"chunk_id": chunk["chunk_id"], "text": text or chunk["content"][:180].strip()}]


def candidate_base(chunk, module_index, text):
    return {
        "evidence": evidence(chunk, text),
        "source_module": module_index["chunks"].get(chunk["chunk_id"]),
    }


def add_class(result, seen, name, chunk, module_index, reason, confidence=0.72, parent=None, evidence_text=None):
    name = clean_term(name)
    from_body = reason == "正文中出现稳定领域概念。"
    from_relation = reason.startswith("关系句中的")
    if from_relation:
        name = clean_endpoint(name)
    if not name or (not from_relation and not is_quality_class_term(name, from_body=from_body)):
        return
    key = name
    if key in seen:
        return
    seen.add(key)
    item = {
        "name": name,
        "normalized_name": name,
        "parent_candidate": clean_term(parent) or None,
        "definition_candidate": infer_definition(name, evidence_text),
        "status": "new_candidate",
        "matched_existing_class": None,
        "confidence": confidence,
        "reason": reason,
    }
    item.update(candidate_base(chunk, module_index, evidence_text or name))
    result["candidate_classes"].append(item)


def add_datatype_property(result, seen, name, domain, chunk, module_index, evidence_text):
    name = clean_term(name)
    domain = clean_endpoint(domain)
    if (
        not name
        or not domain
        or len(domain) > 120
        or any(word in domain for word in ("提高", "得到", "求出", "缩短", "相对", "作用时期"))
    ):
        return
    key = (name, domain)
    if key in seen:
        return
    seen.add(key)
    datatype,value=property_literal(evidence_text,name)
    item = {
        "name": name,
        "normalized_name": name,
        "definition_candidate": infer_definition(name, evidence_text),
        "status": "new_candidate",
        "matched_existing_property": None,
        "domain_candidate": domain,
        "range_datatype": datatype,
        "unit": infer_unit(value or ''),
        "example_value": value,
        "confidence": 0.7,
        "reason": "原文明确提供属性归属；数据类型和值仅按原文确定，缺少依据时保留未知。",
    }
    item.update(candidate_base(chunk, module_index, evidence_text))
    result["candidate_datatype_properties"].append(item)


def add_object_property(result, seen, prop, domain, range_value, chunk, module_index, evidence_text):
    domain = clean_term(domain)
    range_value = clean_term(range_value)
    if not prop or not domain or not range_value or is_fragment_name(domain) or is_fragment_name(range_value):
        return
    key = (prop, domain, range_value)
    if key in seen:
        return
    seen.add(key)
    item = {
        "name": prop,
        "normalized_name": prop,
        "definition_candidate": infer_definition(prop, evidence_text),
        "status": "new_candidate",
        "matched_existing_property": None,
        "domain_candidate": domain,
        "range_candidate": range_value,
        "confidence": 0.68,
        "reason": "正文中出现稳定的概念间语义关系。",
    }
    item.update(candidate_base(chunk, module_index, evidence_text))
    result["candidate_object_properties"].append(item)


def infer_unit(text):
    match=re.fullmatch(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?[ \t]+([A-Za-zµμ%°℃][A-Za-z0-9µμ/·^%°℃+-]{0,15})",str(text or '').strip())
    return match.group(1) if match else None


def property_literal(text,name):
    prefix=re.escape(name)+r"\s*(?:为|是|=|:|：|\bis\b)\s*"
    match=re.search(prefix+r'''(?P<v>"[^"\n]*"|'[^'\n]*'|true\b|false\b|真|假|\d{4}-\d{2}-\d{2}(?!\d)|[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)''',str(text or ''),re.I)
    if not match:return None,None
    value=match.group('v').strip()
    if value[:1] in {'"',"'"}:return 'string',value
    if value.casefold() in {'true','false','真','假'}:return 'boolean',value
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}',value):return 'date',value
    return ('float' if re.match(r'[-+]?\d+\.\d+|[-+]?\d+[eE]',value) else 'integer'),value


def infer_example_value(text):
    match = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", text or "")
    return match.group(0).strip() if match else None


def sentence_texts(chunk):
    sentences = [item.get("text", "") for item in chunk.get("sentences", []) if item.get("text")]
    if sentences:
        return [sentence for sentence in sentences if not re.match(r"^\s*#{1,6}\s+", sentence)]
    return [
        part.strip() for part in re.split(r"(?<=[。！？；;])", chunk["content"])
        if part.strip() and not re.match(r"^\s*#{1,6}\s+", part)
    ]


def title_candidates(chunk):
    parts = split_path(chunk.get("breadcrumb_path"))
    for part in parts:
        title = clean_term(part)
        if not title:
            continue
        if is_quality_class_term(title):
            yield title, "目录标题中出现稳定领域概念，但目录父子关系不会直接作为本体继承关系。"


def phrase_candidates(text):
    text = str(text or "").strip()
    values = []

    for match in re.finditer(r"(?:^|[，；;])(?P<term>[^，；;。]{2,24}?)(?:是指|是|指|定义为)", text):
        values.append(match.group("term"))
    for match in re.finditer(r"(?:称为|叫作|叫做|定义为|就是)(?P<term>[^，；;。]{2,20})", text):
        values.append(match.group("term"))
    for match in re.finditer(r"[“\"](?P<term>[^”\"]{2,20})[”\"]", text):
        values.append(match.group("term"))

    for marker in ("主要有", "包括", "包含", "分为", "可分为"):
        if marker not in text:
            continue
        tail = text.split(marker, 1)[1]
        tail = re.split(r"[。；;]|等(?:内容|方法|类型|部分|参数|因素|载荷)?", tail, maxsplit=1)[0]
        values.extend(re.split(r"[、，,]|以及|和|及", tail))

    seen = set()
    for value in values:
        term = clean_term(value)
        if term in seen:
            continue
        if is_quality_class_term(term, from_body=True):
            seen.add(term)
            yield term


def quantity_candidates(text):
    seen=set()
    for match in re.finditer(r"(?P<owner>[^，。；;\n]{2,80}?)的(?P<name>[^，。；;\n的]{2,40}?)(?:为|是|=|：|:)",str(text or '')):
        owner,name=clean_endpoint(match.group('owner')),clean_term(match.group('name'))
        if owner and name and property_literal(text,name)[0]:
            seen.add((name,owner));yield name,owner
    for segment in re.split(
        r"[，。；：、,;:\n]|包括|包含|以及|和|是|为|达到|等于|影响|决定|导致|产生|作用于|用于",
        text or "",
    ):
        term = clean_term(segment)
        if not term:
            continue
        domain = None
        if "的" in term:
            possible_domain, quantity = term.rsplit("的", 1)
            if is_domain_term(quantity, QUANTITY_SUFFIXES):
                term = quantity
                domain = clean_endpoint(possible_domain)
        if domain and is_domain_term(term, QUANTITY_SUFFIXES) and (term,domain) not in seen:
            yield term, domain


def relation_candidates(text):
    clauses = [part.strip() for part in re.split(r"[。！？；;\n]", text or "") if part.strip()]
    for clause in clauses:
        composition = re.search(r"(?P<head>[^，,:：]{2,30})由(?P<tail>[^，。；;]{2,80})组成", clause)
        if composition:
            domain = clean_endpoint(composition.group("head"))
            for raw_range in re.split(r"[、，和及与]", composition.group("tail")):
                range_value = clean_endpoint(raw_range)
                if domain and range_value:
                    yield "由...组成", domain, range_value

        inclusion = re.search(r"(?P<head>[^，,:：]{2,30})(?:包括|包含)(?P<tail>[^。；;]{2,80})", clause)
        if inclusion:
            domain = clean_endpoint(inclusion.group("head"))
            tail = re.split(r"等(?:内容|方法|类型|部分|参数|因素|载荷)?", inclusion.group("tail"), maxsplit=1)[0]
            for raw_range in re.split(r"[、，和及与]", tail):
                range_value = clean_endpoint(raw_range)
                if domain and range_value and not domain.endswith(NON_OBJECT_GROUP_SUFFIXES):
                    yield "包括", domain, range_value

        for prop, pattern in RELATION_PATTERNS:
            for match in pattern.finditer(clause):
                before = re.split(r"[，,:：]", clause[:match.start()])[-1]
                after = re.split(r"[，,:：]", clause[match.end():])[0]
                domain = clean_endpoint(before)
                range_value = clean_endpoint(after)
                if domain and range_value:
                    yield prop, domain, range_value


def nearest_domain(chunk):
    parts = [clean_term(part) for part in split_path(chunk.get("breadcrumb_path"))]
    parts = [part for part in parts if part and part not in GENERIC_TITLES]
    return parts[-1] if parts else None


def content_chunks(chunks):
    """Exclude book front matter, table of contents, references, and index."""
    excluded=re.compile(r'^(?:目录|参考文献|索引|封面|版权|table of contents|references|bibliography|index)$',re.I)
    return [c for c in chunks if not any(excluded.fullmatch(p.strip()) for p in split_path(c.get('breadcrumb_path')))]


def generate_candidates(chunks, module_index):
    result = {field: [] for field in RESULT_FIELDS}
    seen_classes = set()
    seen_datatype = set()
    seen_object = set()

    for chunk in content_chunks(chunks):
        for title, reason in title_candidates(chunk):
            add_class(result, seen_classes, title, chunk, module_index, reason, confidence=0.74, parent=None, evidence_text=title)

        for sentence in sentence_texts(chunk):
            for phrase in phrase_candidates(sentence):
                add_class(
                    result,
                    seen_classes,
                    phrase,
                    chunk,
                    module_index,
                    "正文中出现稳定领域概念。",
                    confidence=0.7,
                    parent=None,
                    evidence_text=sentence,
                )

            for quantity, domain in quantity_candidates(sentence):
                add_datatype_property(result, seen_datatype, quantity, domain, chunk, module_index, sentence)

            for prop, head, tail in relation_candidates(sentence):
                add_class(result, seen_classes, head, chunk, module_index, "关系句中的 domain 候选。", 0.64, evidence_text=sentence)
                add_class(result, seen_classes, tail, chunk, module_index, "关系句中的 range 候选。", 0.64, evidence_text=sentence)
                add_object_property(result, seen_object, prop, head, tail, chunk, module_index, sentence)

    return result


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def main(argv=None):
    import argparse
    from ontologyBuild.config import OntologyPipelineConfig
    parser=argparse.ArgumentParser(description='依据输入文档目录生成候选，不预置领域词表')
    parser.add_argument('--input',default=MARKDOWN_FILE_PATH)
    args=parser.parse_args(argv)
    if not args.input:parser.error('请提供 --input 或 ONTOLOGY_MARKDOWN_FILE')
    config=OntologyPipelineConfig.from_env()
    markdown_path = Path(args.input)
    text = read_markdown(markdown_path)
    document_id = normalize_document_id(markdown_path.name)
    chunks = split_markdown_with_hierarchy(text, document_id=document_id)
    module_index = build_module_index(chunks,ontology_name=config.ontology_name,module_rules=config.module_rules)
    candidates = generate_candidates(chunks, module_index)
    write_json(MODULES_JSON_PATH, module_index)
    write_json(OUTPUT_JSON_PATH, candidates)
    candidate_count = sum(len(candidates[field]) for field in RESULT_FIELDS)
    print(f"目录引导候选生成完成：{len(module_index['modules'])} 个子本体模块，{candidate_count} 个候选项。")
    print(f"模块索引: {MODULES_JSON_PATH}")
    print(f"候选结果: {OUTPUT_JSON_PATH}")


if __name__ == "__main__":
    main()
