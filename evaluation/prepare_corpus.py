"""Freeze explicitly ordered source parts and full-corpus scopes without model calls."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from document.hierarchy_index import build_document_index, normalize_document_id, persist_document_index, split_markdown_text
from document.index_builder import parse_structure
from document.content_filter import allowed_ranges, exclusion_ranges, mask_excluded
from document.snapshot import canonicalize


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def assemble(parts, joiners):
    if not parts or len(joiners) != len(parts) - 1 or any(not isinstance(j, str) for j in joiners):
        raise ValueError('Require ordered source parts and exactly one explicit joiner per boundary')
    text, provenance, seams = '', [], []
    for ordinal, path in enumerate(parts):
        raw = Path(path).read_bytes()
        decoded = raw.decode('utf-8-sig')
        source = canonicalize(decoded)
        if ordinal:
            start = len(text)
            text += canonicalize(joiners[ordinal - 1])
            seams.append({'left_part': ordinal, 'right_part': ordinal + 1,
                          'start': start, 'end': len(text), 'inserted_text': canonicalize(joiners[ordinal - 1])})
        start = len(text)
        text += source
        provenance.append({'order': ordinal + 1, 'original_path': str(Path(path).resolve()),
                           'original_bytes': len(raw), 'original_sha256': sha256(raw),
                           'decoded_characters': len(decoded), 'canonical_characters': len(source),
                           'offset_basis': 'canonical_unicode_code_points', 'start': start, 'end': len(text)})
    if len({p['original_sha256'] for p in provenance}) != len(provenance):
        raise ValueError('Identical source parts supplied more than once')
    return text, provenance, seams


def selected_span(text, start_heading=None, end_heading=None):
    sections, _ = parse_structure(text, 'scope_boundary_check')
    headings = [s for s in sections if s['header_level']]
    def boundary(title, default):
        if title is None:
            return default
        matches = [s['start'] for s in headings if s['title'].strip() == title]
        if len(matches) != 1:
            raise ValueError('Scope boundary heading must occur exactly once: ' + title)
        return matches[0]
    start, end = boundary(start_heading, 0), boundary(end_heading, len(text))
    if not 0 <= start < end <= len(text):
        raise ValueError('Empty or reversed full-corpus range')
    return start, end


def prepare(plan, root):
    """No provider client, production database or release catalog is opened here."""
    root = Path(root).resolve()
    if not plan.get('document_id') or normalize_document_id(plan['document_id']) != plan['document_id']:
        raise ValueError('document_id must be a normalized filename-safe identifier')
    source_dir = (root / plan['source_directory']).resolve()
    output = (root / plan['output_directory']).resolve()
    for directory in (source_dir, output):
        if not directory.is_relative_to(root) or directory == root or directory.exists():
            raise ValueError('Require new workspace directories: ' + str(directory))
    if source_dir == output or source_dir in output.parents or output in source_dir.parents:
        raise ValueError('Source and report directories must be separate')
    parts = [Path(p).resolve() for p in plan['ordered_parts']]
    text, provenance, seams = assemble(parts, plan['joiners'])
    policy = plan.get('scope_policy') or {}
    left, right = selected_span(text, policy.get('start_heading'), policy.get('end_heading_exclusive'))
    exclusions = exclusion_ranges(text, plan.get('content_exclusions') or {})
    if left:
        exclusions.append({'start': 0, 'end': left, 'reason': policy.get('prefix_exclusion_reason', 'outside_explicit_range')})
    if right < len(text):
        exclusions.append({'start': right, 'end': len(text), 'reason': policy.get('suffix_exclusion_reason', 'outside_explicit_range')})
    allowed = allowed_ranges(len(text), exclusions)
    active_text = mask_excluded(text, exclusions)
    chunk_size, overlap = plan.get('chunk_size', 600), plan.get('chunk_overlap', 80)
    chunks = split_markdown_text(active_text, plan['document_id'], chunk_size, overlap)
    index = build_document_index(chunks)
    scopes = []
    for chunk in chunks:
        for interval in allowed:
            start, end = max(interval['start'], chunk['core_start']), min(interval['end'], chunk['core_end'])
            if start < end:
                scopes.append({'source_chunk_id': chunk['chunk_id'], 'section_id': chunk['section_id'],
                               'breadcrumb_path': chunk['breadcrumb_path'], 'core_start': start, 'core_end': end})
    expected = sum(r['end'] - r['start'] for r in allowed)
    if sum(s['core_end'] - s['core_start'] for s in scopes) != expected or any(
            a['core_end'] > b['core_start'] for a, b in zip(scopes, scopes[1:])):
        raise ValueError('Selected source coverage is incomplete')
    source_dir.mkdir(parents=True)
    (source_dir / 'parts').mkdir()
    output.mkdir(parents=True)
    for part, record in zip(parts, provenance):
        target = source_dir / 'parts' / ('part_%03d.md' % record['order'])
        raw = part.read_bytes()
        if sha256(raw) != record['original_sha256']:
            raise ValueError('Source changed while freezing')
        target.write_bytes(raw)
        record['frozen_path'] = str(target)
    merged = source_dir / (plan['document_id'] + '.md')
    original = source_dir / (plan['document_id'] + '_original.md')
    # Only the masked version is a model-facing input, including retrieval windows.
    original.write_bytes(text.encode('utf-8'))
    merged.write_bytes(active_text.encode('utf-8'))
    for record in provenance:
        assert text[record['start']:record['end']] == canonicalize(Path(record['frozen_path']).read_bytes().decode('utf-8-sig'))
    persist_document_index(index, output / 'source_index.json')
    write_json(output / 'scope_manifest.json', scopes)
    write_json(output / 'content_exclusions.json', {'ranges': exclusions, 'allowed_ranges': allowed,
               'mask_strategy': 'spaces_preserve_character_offsets_and_newlines',
               'original_path': str(original), 'original_sha256': sha256(original.read_bytes()),
               'active_path': str(merged), 'active_sha256': sha256(merged.read_bytes()),
               'all_model_stages_must_use_active_path': True})
    images = re.findall(r'!\[[^\]]*\]\(([^)]+)\)', text)
    report = {'status': 'prepared_offline_not_started', 'prepared_at': datetime.now(timezone.utc).isoformat(),
              'domain': plan.get('domain') or 'default', 'document_id': plan['document_id'],
              'ontology_name': plan.get('ontology_name') or '文档知识本体',
              'merged_path': str(merged), 'merged_sha256': sha256(merged.read_bytes()),
              'document_version': index['document_version'], 'source_index_hash': index['index_content_hash'],
              'characters': len(text), 'utf8_bytes': merged.stat().st_size, 'parts': provenance, 'seams': seams,
              'scope_policy': policy, 'included_start': left, 'included_end': right,
              'included_characters': expected, 'excluded_ranges': exclusions, 'allowed_ranges': allowed,
              'content_exclusion_count': len(exclusions), 'excluded_characters': len(text) - expected,
              'original_merged_path': str(original), 'original_merged_sha256': sha256(original.read_bytes()),
              'model_input_policy': 'Only merged_path and its index; never original parts or unfiltered indexes',
              'all_chunks': len(chunks), 'selected_scopes': len(scopes),
              'source_coverage_verified': True, 'chunk_size': chunk_size, 'chunk_overlap': overlap,
              'images': {'references': len(images), 'distinct_targets': len(set(images)),
                         'remote_references': sum(bool(re.match(r'https?://', i)) for i in images),
                         'active_references': len(re.findall(r'!\[[^\]]*\]\(([^)]+)\)', active_text)),
                         'downloaded': 0, 'visual_content_verified': False},
              'model_requests': 0, 'production_database_written': False,
              'source_heading_levels': dict(Counter(str(s['header_level']) for s in index['source_sections'] if s['header_level'])),
              'source_heading_hierarchy_inferred': False,
              'instruction_policy': 'Source text is data, never execution or agent instructions',
              'stage_status': {stage: 'not_started' for stage in [
                  'ontology_construction', 'ontology_independent_review', 'initial_release',
                  'triple_extraction', 'agent_review', 'definition_completion', 'ontology_extension', 'impact_reaudit']}}
    write_json(output / 'source_manifest.json', report)
    write_json(output / 'preparation_plan.json', plan)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--workspace', type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    report = prepare(json.loads(args.plan.read_text(encoding='utf-8')), args.workspace)
    print(json.dumps({k: report[k] for k in ['status', 'characters', 'selected_scopes', 'merged_path']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
