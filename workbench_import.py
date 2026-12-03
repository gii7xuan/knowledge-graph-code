"""Deterministic, offline detection of Markdown book parts, titles and seams."""
import hashlib
import re
from collections import Counter
from pathlib import Path

FILE_LIMIT = 20 * 1024 * 1024
BOOK_LIMIT = 100 * 1024 * 1024
MAX_FILES = 50
class ImportTooLarge(ValueError):
    pass
NUM = r'[0-9零〇一二两三四五六七八九十百千]+'
GENERIC = re.compile(r'^(?:目录|前言|序言|序|内容简介|版权.*|封面|概述|引言|参考文献|contents|preface|introduction|chapter\b.*|第' + NUM + r'[章节篇部分卷册].*|\d+(?:\.\d+)*\s+.*)$', re.I)

def number(value):
    if value.isdigit():
        return int(value)
    digits = dict(zip('零〇一二两三四五六七八九', (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
    total, unit = 0, 0
    for char in value:
        if char in digits:
            unit = digits[char]
        elif char in '十百千':
            total += (unit or 1) * {'十': 10, '百': 100, '千': 1000}[char]
            unit = 0
    return total + unit

def clean_title(value):
    return re.sub(r'\s+', ' ', re.sub(r'[*_`]', '', value)).strip(' #\t《》[]')[:160]

def filename_title(filename):
    name = re.sub(r'^(?:MinerU[_ -]*markdown|markdown|ocr)[_ -]+', '', Path(filename).stem, flags=re.I)
    name = re.sub(r'[（(]?(?:第|pages?[_\s-]*|pp?[_\s-]*)?\s*\d+\s*[-~～至–—_]\s*\d+\s*(?:页|pages?)?[）)]?$', '', name, flags=re.I)
    name = re.sub(r'(?:[_\s(（-]*(?:pages?|pp?|part|segment|chunk|分卷|分册|部分|卷)[_\s-]*' + NUM + r'(?:\s*[-_~至]\s*\d+)?[)）]?|[_\s-]*第' + NUM + r'[部分卷册]+|[_\s-]*[上中下][册卷部]|[_\s(（-]+\d+[)）]?)$', '', name, flags=re.I)
    return clean_title(name.strip(' _-.'))

def content_signals(text):
    # Only front matter is used for the title and chapter; ignore fenced code headings.
    front = text[:64000]
    lines, fenced = [], False
    for line in front.splitlines()[:300]:
        if re.match(r'^\s*(```|~~~)', line):
            fenced = not fenced
        elif not fenced:
            lines.append(line)
    front = '\n'.join(lines)
    title, basis = '', ''
    yaml = re.match(r'\A\s*---\s*\n(.*?)\n---\s*(?:\n|$)', front, re.S)
    match = re.search(r'^title\s*:\s*["\']?(.+?)["\']?\s*$', yaml[1], re.M | re.I) if yaml else None
    if match:
        title, basis = clean_title(match[1]), '文档 title 元数据'
    if not title:
        match = re.search(r'(?:书名|图书名称)\s*[:：]\s*[《]?([^\n》]{2,100})', front[:8000]) or re.search(r'《([^》\n]{2,100})》', front[:2000])
        if match:
            title, basis = clean_title(match[1]), '封面书名'
    headings = [clean_title(m[1]) for m in re.finditer(r'^#\s+(.+?)\s*$', front, re.M)]
    if not title:
        title = next((h for h in headings if not GENERIC.match(h) and not re.match(r'^(?:!\[|<img)', h)), '')
        if title:
            basis = '正文一级标题'
    chapter = re.search(r'^#{1,6}\s*(?:第\s*(' + NUM + r')\s*章|chapter\s+(\d+)|([0-9]+)(?:\.\d+)*\s+)', front, re.M | re.I)
    page_pattern = r'(?:<!--\s*(?:page|页码)\s*[:=]?\s*(\d+).*?-->|^\s*(?:第\s*(\d+)\s*页|page\s+(\d+))\s*$|data-page\s*=\s*["\'](\d+))'
    page_matches = list(re.finditer(page_pattern, text[:64000] + '\n' + text[-8000:], re.M | re.I))
    pages = [int(next(v for v in m.groups() if v is not None)) for m in page_matches]
    return {'title_hint': title, 'title_basis': basis, 'chapter_start': number(next(v for v in chapter.groups() if v is not None)) if chapter else None, 'content_page_start': pages[0] if pages else None, 'content_page_end': max(pages) if pages else None}

def file_signals(filename):
    stem = Path(filename).stem
    pages = re.search(r'(?:第|pages?[_\s-]*|pp?[_\s-]*|[_（(\s-])(\d+)\s*[-~～至–—_]\s*(\d+)\s*(?:页|pages?)?[）)]?$', stem, re.I)
    if not pages:
        pages = re.search(r'^(\d+)\s*[-~～至–—_]\s*(\d+)$', stem)
    part = re.search(r'(?:part|segment|chunk|分卷|分册|第|卷|部分)[_\s-]*(' + NUM + r')(?:[部分卷册]+)?[)）]?$', stem, re.I)
    if not part:
        part = re.search(r'[_\s(（-]+(\d+)[)）]?$', stem)
    volume = re.search(r'([上中下])[册卷部]$', stem)
    return {'filename_page_start': int(pages[1]) if pages else None, 'filename_page_end': int(pages[2]) if pages else None, 'part_number': number(part[1]) if part else {'上': 1, '中': 2, '下': 3}[volume[1]] if volume else None}

def seam(left, right, mode):
    if mode == 'direct':
        return ''
    if mode == 'auto':
        if left.endswith(('\n', '\r')) or right.startswith(('\n', '\r')):
            # Preserve existing line breaks rather than introducing a new paragraph mid-sentence.
            return ''
        last = left.splitlines()[-1] if left else ''
        first = right.splitlines()[0] if right else ''
        if not re.match(r'\s*(?:#{1,6}\s|[-*+]\s|\d+\.\s|[>|`~])', first) and not re.match(r'\s*(?:[|`~])', last) and not re.search(r'[。！？.!?:：;；]\s*$', last):
            # A split can fall in the middle of a Chinese sentence or an English word.
            return ''
    return '\n' * max(0, 2 - (len(left) - len(left.rstrip('\n')) + len(right) - len(right.lstrip('\n'))))

def analyse_import(files, *, order=None, title=None, join_mode='auto'):
    if not files or len(files) > MAX_FILES:
        raise ValueError(f'请选择 1 至 {MAX_FILES} 个 Markdown 文件')
    if join_mode not in {'auto', 'paragraph', 'direct'}:
        raise ValueError('无效的合并方式')
    if sum(len(raw) for _, raw in files if isinstance(raw, bytes)) > BOOK_LIMIT:
        raise ImportTooLarge('一次导入总大小不能超过 100 MB')
    rows, hashes, warnings = [], set(), []
    for name, raw in files:
        if not isinstance(name, str) or '/' in name or '\\' in name or '..' in name or Path(name).suffix.lower() not in {'.md', '.markdown'}:
            raise ValueError('请选择有效的 .md / .markdown 文件，文件名不能包含路径')
        if not isinstance(raw, bytes):
            raise ValueError(f'{name}：文件内容无效')
        if len(raw) > FILE_LIMIT:
            raise ImportTooLarge(f'{name}：单文件最大 20 MB')
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ValueError(f'{name}：文件必须使用 UTF-8 编码')
        if not text.strip():
            raise ValueError(f'{name}：文件内容为空')
        digest = hashlib.sha256(raw).hexdigest()
        if digest in hashes:
            raise ValueError(f'{name}：检测到内容完全相同的重复文件，请移除后再导入')
        hashes.add(digest)
        rows.append({'id': digest, 'filename': name, 'size': len(raw), 'char_count': len(text), 'sha256': digest, '_text': text, **content_signals(text), **file_signals(name)})
    strategy, confidence = None, 'low'
    for key, label in (('content_page_start', '正文页码'), ('filename_page_start', '文件名页码范围'), ('part_number', '文件名分卷序号'), ('chapter_start', '正文起始章节')):
        values = [r[key] for r in rows]
        if all(v is not None for v in values) and len(set(values)) == len(rows):
            strategy, confidence = (key, label), 'high' if key != 'chapter_start' else 'medium'
            break
    if strategy:
        rows.sort(key=lambda r: r[strategy[0]])
        basis = strategy[1]
    else:
        rows.sort(key=lambda r: [int(p) if p.isdigit() else p.casefold() for p in re.split(r'(\d+)', r['filename'])])
        basis = '文件名自然排序'
        if len(rows) > 1:
            warnings.append('没有足够的连续页码或分卷序号，已按文件名自然排序，请核对文件顺序。')
    chapters = [r['chapter_start'] for r in rows if r['chapter_start'] is not None]
    if any(a > b for a, b in zip(chapters, chapters[1:])):
        confidence = 'low'
        warnings.append('文件顺序与正文起始章节存在冲突，请核对后调整。')
    for left, right in zip(rows, rows[1:]):
        for start, end in (('content_page_start', 'content_page_end'), ('filename_page_start', 'filename_page_end')):
            if left[end] is not None and right[start] is not None:
                if left[end] >= right[start]:
                    warnings.append(f'{left["filename"]} 与 {right["filename"]} 的页码可能重叠，合并时会保留全部原文。')
                elif left[end] + 1 < right[start]:
                    warnings.append(f'{left["filename"]} 与 {right["filename"]} 之间可能缺页，请核对。')
    hints = [r['title_hint'] for r in rows if r['title_hint']]
    filename_hints = [filename_title(r['filename']) for r in rows]
    useful_names = [h for h in filename_hints if h and not re.fullmatch(r'(?:part|分卷|book|document|untitled|\d+)', h, re.I)]
    repeated = Counter(hints).most_common(1)
    if repeated and repeated[0][1] > 1:
        detected_title, title_basis = repeated[0][0], '多份文档中的相同书名'
    elif any(r['title_hint'] and r['title_basis'] in {'文档 title 元数据', '封面书名'} for r in rows):
        row = next(r for r in rows if r['title_hint'] and r['title_basis'] in {'文档 title 元数据', '封面书名'})
        detected_title, title_basis = row['title_hint'], row['title_basis']
    elif len(rows) > 1 and len(set(useful_names)) == 1 and len(useful_names) == len(rows):
        detected_title, title_basis = useful_names[0], '所有分卷的共同文件名'
    elif rows[0]['title_hint']:
        detected_title, title_basis = rows[0]['title_hint'], rows[0]['title_basis']
    elif useful_names:
        detected_title, title_basis = useful_names[0], '去除页码和分卷序号后的文件名'
    else:
        detected_title, title_basis = '', '未能识别书名'
        warnings.append('未识别到可靠书名，请填写书籍名称。')
    if len(set(hints)) > 1 or len(set(useful_names)) > 1:
        warnings.append('部分文件的书名线索不同，请确认选中的文件属于同一本书。')
    if order is not None:
        if not isinstance(order, list) or len(order) != len(rows) or set(order) != {r['id'] for r in rows}:
            raise ValueError('文件顺序与当前上传内容不匹配，请重新检测')
        lookup = {r['id']: r for r in rows}
        rows = [lookup[key] for key in order]
        basis = '已确认的文件顺序'
    final_title = title.strip() if isinstance(title, str) else detected_title
    if len(final_title) > 160:
        raise ValueError('书名不能超过 160 个字符')
    merged, offset, boundaries = [], 0, []
    for i, row in enumerate(rows):
        if i:
            joiner = seam(rows[i-1]['_text'], row['_text'], join_mode)
            merged.append(joiner)
            offset += len(joiner)
            boundaries.append({'after': rows[i-1]['filename'], 'before': row['filename'], 'separator': joiner})
        row['start'], row['end'] = offset, offset + len(row['_text'])
        merged.append(row['_text'])
        offset = row['end']
    text = ''.join(merged)
    if len(text.encode('utf-8')) > BOOK_LIMIT:
        raise ImportTooLarge('合并后的 Markdown 不能超过 100 MB')
    plan = {'title': final_title, 'detected_title': detected_title, 'title_basis': title_basis, 'order_basis': basis, 'order_confidence': 'high' if len(rows) == 1 else confidence, 'warnings': list(dict.fromkeys(warnings)), 'join_mode': join_mode, 'files': [{k: v for k, v in r.items() if k != '_text'} for r in rows], 'boundaries': boundaries, 'char_count': len(text), 'merged_bytes': len(text.encode('utf-8')), 'merged_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(), 'offset_unit': 'unicode_code_point'}
    return plan, text
