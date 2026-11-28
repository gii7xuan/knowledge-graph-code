"""Explicit, provenance-preserving corpus exclusions for every model-facing stage."""
import re

from .index_builder import parse_structure


def exclusion_ranges(text, policy):
    """Return source-coordinate ranges; ambiguous explicit boundaries fail closed."""
    sections, _ = parse_structure(text, 'content_filter')
    headings = [s for s in sections if s['header_level']]
    result = []
    for rule in policy.get('heading_blocks', []):
        pattern = re.compile(rule['pattern'], re.I)
        matches = [s for s in headings if pattern.fullmatch(s['title'])]
        if 'expected_count' in rule and len(matches) != rule['expected_count']:
            raise ValueError('Unexpected number of excluded headings: ' + rule['pattern'])
        for section in matches:
            if rule.get('end_heading'):
                ends = [s['start'] for s in headings if s['start'] > section['start'] and s['title'] == rule['end_heading']]
                if len(ends) != 1:
                    raise ValueError('Excluded block requires a unique end heading')
                end = ends[0]
            else:
                end = section['end']
            result.append({'start': section['start'], 'end': end, 'reason': rule['reason'], 'label': section['title']})
    for rule in policy.get('inline_blocks', []):
        # Match whole line starts; incidental mentions of an example are not a new block.
        matches = list(re.finditer(rule['start_pattern'], text, re.M))
        if 'expected_count' in rule and len(matches) != rule['expected_count']:
            raise ValueError('Unexpected number of inline blocks')
        overrides = rule.get('end_before_by_label', {})
        observed = set()
        for match in matches:
            label = match.group(0).strip()
            observed.add(label)
            next_heading = next((s['start'] for s in headings if s['start'] > match.start()), len(text))
            end = next_heading
            if label in overrides:
                marker = overrides[label]
                positions = [m.start() + match.end() for m in re.finditer(re.escape(marker), text[match.end():next_heading])]
                if len(positions) != 1:
                    raise ValueError('Inline block requires a unique explicit end marker: ' + label)
                end = positions[0]
            if end <= match.start():
                raise ValueError('Invalid inline exclusion range')
            result.append({'start': match.start(), 'end': end, 'reason': rule['reason'], 'label': label})
        if set(overrides) - observed:
            raise ValueError('Unused explicit example boundary override')
    return sorted(result, key=lambda r: (r['start'], r['end']))


def merge_ranges(ranges, length):
    merged = []
    for item in sorted(ranges, key=lambda r: (r['start'], r['end'])):
        left, right = item['start'], item['end']
        if type(left) is not int or type(right) is not int or not 0 <= left < right <= length:
            raise ValueError('Excluded range outside source')
        if merged and left <= merged[-1]['end']:
            merged[-1]['end'] = max(merged[-1]['end'], right)
        else:
            merged.append({'start': left, 'end': right})
    return merged


def mask_excluded(text, ranges):
    """Keep Unicode character and line offsets; no excluded words enter the active source."""
    pieces, cursor = [], 0
    for item in merge_ranges(ranges, len(text)):
        left, right = item['start'], item['end']
        pieces.extend([text[cursor:left], ''.join(c if c in '\r\n' else ' ' for c in text[left:right])])
        cursor = right
    pieces.append(text[cursor:])
    return ''.join(pieces)


def allowed_ranges(length, exclusions):
    result, cursor = [], 0
    for item in merge_ranges(exclusions, length):
        if cursor < item['start']:
            result.append({'start': cursor, 'end': item['start']})
        cursor = item['end']
    if cursor < length:
        result.append({'start': cursor, 'end': length})
    return result
