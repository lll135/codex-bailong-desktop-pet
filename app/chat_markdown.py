"""Zero-dependency Markdown parser and QTextDocument renderer for chat."""
import re
from urllib.parse import urlsplit
from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
    QTextLength,
    QTextTableFormat,
)
from theme_registry import color as theme_color
from typography import ui_font


PROP_BLOCK_KIND = int(QTextFormat.Property.UserProperty) + 1
PROP_INDENT = int(QTextFormat.Property.UserProperty) + 2
PROP_HEADING_LEVEL = int(QTextFormat.Property.UserProperty) + 3
PROP_MSG_INDEX = int(QTextFormat.Property.UserProperty) + 4
PROP_MSG_FIRST = int(QTextFormat.Property.UserProperty) + 5
PROP_MSG_LAST = int(QTextFormat.Property.UserProperty) + 6
PROP_INLINE_ROLE = int(QTextFormat.Property.UserProperty) + 7

CODE_FONT_FAMILIES = [
    'Cascadia Mono',
    'Consolas',
    'Courier New',
    'Noto Sans SC',
    'Microsoft YaHei UI',
    'monospace',
]
_HEADING_SIZES = {1: 15, 2: 14, 3: 13, 4: 12, 5: 12, 6: 12}
_LIST_BULLETS = ('• ', '◦ ', '▪ ')
_ALLOWED_SCHEMES = {'http', 'https', 'mailto', 'file'}

_HR_RE = re.compile(r'^\s{0,3}([-*_])(?:\s*\1){2,}\s*$')
_ATX_RE = re.compile(r'^\s{0,3}(#{1,6})(?:\s+(.*?))?\s*$')
_FENCE_OPEN_RE = re.compile(r'^\s{0,3}(`{3,}|~{3,})(.*)$')
_TABLE_SEP_RE = re.compile(
    r'^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$'
)
_QUOTE_RE = re.compile(r'^\s{0,3}> ?(.*)$')
_TASK_RE = re.compile(r'^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$')
_UL_RE = re.compile(r'^(\s*)[-*+]\s+(.*)$')
_OL_RE = re.compile(r'^(\s*)(\d{1,4})[.)]\s+(.*)$')
_ESCAPABLE = set(r'\`*_{}[]()#+-.!~|>')


def code_font(px=11):
    font = QFont()
    font.setFamilies(CODE_FONT_FAMILIES)
    font.setPixelSize(max(10, int(px)))
    font.setWeight(QFont.Weight.Normal)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias | QFont.StyleStrategy.ForceOutline)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    return font


def safe_href(url):
    if not isinstance(url, str):
        return ''
    candidate = url.strip()
    if not candidate or any(ord(ch) < 32 for ch in candidate):
        return ''
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ''
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return ''
    if scheme in ('http', 'https') and not parsed.netloc:
        return ''
    return candidate


def _span(text, *, bold=False, italic=False, strike=False, code=False, href=''):
    return {
        'text': text,
        'bold': bool(bold),
        'italic': bool(italic),
        'strike': bool(strike),
        'code': bool(code),
        'href': href or '',
    }


def _coalesce_spans(spans):
    merged = []
    for item in spans:
        if not item['text']:
            continue
        if merged and all(
            merged[-1][k] == item[k] for k in ('bold', 'italic', 'strike', 'code', 'href')
        ):
            merged[-1]['text'] += item['text']
        else:
            merged.append(dict(item))
    return merged


def _is_word_char(ch):
    return bool(ch) and (ch.isalnum() or ch == '_')


def _find_closing_delim(text, start, delim, word_boundary=False):
    pos = start
    size = len(delim)
    n = len(text)
    while pos <= n - size:
        if text[pos] == '\\' and pos + 1 < n:
            pos += 2
            continue
        if text[pos] == '`':
            tick_end = pos
            while tick_end < n and text[tick_end] == '`':
                tick_end += 1
            ticks = text[pos:tick_end]
            close_tick = text.find(ticks, tick_end)
            if close_tick != -1:
                pos = close_tick + len(ticks)
                continue
        if text.startswith(delim, pos):
            if pos > start:
                prev_ch = text[pos - 1]
                next_ch = text[pos + size] if pos + size < n else ''
                if not prev_ch.isspace():
                    if not word_boundary or not _is_word_char(next_ch):
                        return pos
        pos += 1
    return -1


def _parse_link(text, start):
    n = len(text)
    pos = start + 1
    bracket_depth = 1
    while pos < n and bracket_depth > 0:
        ch = text[pos]
        if ch == '\\' and pos + 1 < n:
            pos += 2
            continue
        if ch == '`':
            tick_end = pos
            while tick_end < n and text[tick_end] == '`':
                tick_end += 1
            close_tick = text.find(text[pos:tick_end], tick_end)
            if close_tick != -1:
                pos = close_tick + (tick_end - pos)
                continue
        if ch == '[':
            bracket_depth += 1
        elif ch == ']':
            bracket_depth -= 1
            if bracket_depth == 0:
                break
        pos += 1
    if pos >= n or bracket_depth != 0:
        return None
    label = text[start + 1 : pos]
    if pos + 1 >= n or text[pos + 1] != '(':
        return None
    dest_start = pos + 2
    cur = dest_start
    while cur < n and text[cur].isspace():
        cur += 1
    if cur < n and text[cur] == '<':
        close_angle = text.find('>', cur + 1)
        if close_angle == -1:
            return None
        raw_url = text[cur + 1 : close_angle]
        cur = close_angle + 1
        while cur < n and text[cur].isspace():
            cur += 1
        if cur < n and text[cur] in ('"', "'"):
            q = text[cur]
            end_q = text.find(q, cur + 1)
            if end_q == -1:
                return None
            cur = end_q + 1
            while cur < n and text[cur].isspace():
                cur += 1
        if cur >= n or text[cur] != ')':
            return None
        return label, raw_url, cur + 1
    paren_depth = 0
    url_chars = []
    while cur < n:
        ch = text[cur]
        if ch == '\\' and cur + 1 < n:
            url_chars.append(text[cur + 1])
            cur += 2
            continue
        if ch == '(':
            paren_depth += 1
            url_chars.append(ch)
            cur += 1
            continue
        if ch == ')':
            if paren_depth == 0:
                return label, ''.join(url_chars), cur + 1
            paren_depth -= 1
            url_chars.append(ch)
            cur += 1
            continue
        if ch.isspace():
            raw_url = ''.join(url_chars)
            while cur < n and text[cur].isspace():
                cur += 1
            if cur < n and text[cur] in ('"', "'"):
                q = text[cur]
                cur += 1
                while cur < n and text[cur] != q:
                    if text[cur] == '\\' and cur + 1 < n:
                        cur += 2
                    else:
                        cur += 1
                if cur >= n:
                    return None
                cur += 1
                while cur < n and text[cur].isspace():
                    cur += 1
            if cur < n and text[cur] == ')':
                return label, raw_url, cur + 1
            return None
        url_chars.append(ch)
        cur += 1
    return None


def parse_inline(text, depth=0):
    if not text:
        return []
    if depth >= 4:
        return [_span(text)]
    spans = []
    pos = 0
    n = len(text)
    buf = []

    def flush_buf():
        if buf:
            spans.append(_span(''.join(buf)))
            buf.clear()

    while pos < n:
        ch = text[pos]
        if ch == '\\' and pos + 1 < n and text[pos + 1] in _ESCAPABLE:
            buf.append(text[pos + 1])
            pos += 2
            continue

        if ch == '`':
            tick_end = pos
            while tick_end < n and text[tick_end] == '`':
                tick_end += 1
            ticks = text[pos:tick_end]
            close_tick = text.find(ticks, tick_end)
            while close_tick != -1:
                after = close_tick + len(ticks)
                if after < n and text[after] == '`':
                    while after < n and text[after] == '`':
                        after += 1
                    close_tick = text.find(ticks, after)
                    continue
                break
            if close_tick != -1:
                flush_buf()
                code_text = text[tick_end:close_tick]
                if (
                    len(code_text) >= 2
                    and code_text.startswith(' ')
                    and code_text.endswith(' ')
                    and code_text.strip()
                ):
                    code_text = code_text[1:-1]
                spans.append(_span(code_text, code=True))
                pos = close_tick + len(ticks)
                continue

        if ch == '[':
            parsed_link = _parse_link(text, pos)
            if parsed_link is not None:
                label, raw_url, end_pos = parsed_link
                href = safe_href(raw_url)
                if href:
                    flush_buf()
                    inner = parse_inline(label, depth + 1)
                    if not inner:
                        spans.append(_span(label or raw_url, href=href))
                    else:
                        for child in inner:
                            spans.append(dict(child, href=href))
                    pos = end_pos
                    continue
                flush_buf()
                spans.append(_span(text[pos:end_pos]))
                pos = end_pos
                continue

        matched_delim = None
        for delim, word_boundary in (
            ('***', False),
            ('___', True),
            ('**', False),
            ('__', True),
            ('~~', False),
            ('*', False),
            ('_', True),
        ):
            if text.startswith(delim, pos):
                size = len(delim)
                if pos + size < n and not text[pos + size].isspace():
                    if not word_boundary or pos == 0 or not _is_word_char(text[pos - 1]):
                        close_idx = _find_closing_delim(text, pos + size, delim, word_boundary)
                        if close_idx != -1:
                            matched_delim = (delim, close_idx)
                            break
        if matched_delim is not None:
            delim, close_idx = matched_delim
            inner_text = text[pos + len(delim) : close_idx]
            inner_spans = parse_inline(inner_text, depth + 1)
            flush_buf()
            b = delim in ('**', '__', '***', '___')
            it = delim in ('*', '_', '***', '___')
            st = delim == '~~'
            for child in inner_spans:
                spans.append(
                    _span(
                        child['text'],
                        bold=child['bold'] or b,
                        italic=child['italic'] or it,
                        strike=child['strike'] or st,
                        code=child['code'],
                        href=child['href'],
                    )
                )
            pos = close_idx + len(delim)
            continue

        buf.append(ch)
        pos += 1

    flush_buf()
    return _coalesce_spans(spans)


def _split_table_row(line):
    text = line.strip()
    if text.startswith('|'):
        text = text[1:]
    if text.endswith('|') and not text.endswith('\\|'):
        text = text[:-1]
    cells = []
    cur = []
    pos = 0
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch == '\\' and pos + 1 < n:
            if text[pos + 1] == '|':
                cur.append('|')
            else:
                cur.append(ch)
                cur.append(text[pos + 1])
            pos += 2
            continue
        if ch == '`':
            tick_end = pos
            while tick_end < n and text[tick_end] == '`':
                tick_end += 1
            ticks = text[pos:tick_end]
            close_tick = text.find(ticks, tick_end)
            if close_tick != -1:
                cur.append(text[pos : close_tick + len(ticks)])
                pos = close_tick + len(ticks)
                continue
        if ch == '|':
            cells.append(''.join(cur).strip())
            cur.clear()
            pos += 1
            continue
        cur.append(ch)
        pos += 1
    cells.append(''.join(cur).strip())
    return cells


def _parse_table_alignments(sep_line):
    if not _TABLE_SEP_RE.match(sep_line) or '|' not in sep_line:
        return None
    cells = _split_table_row(sep_line)
    if not cells:
        return None
    aligns = []
    for cell in cells:
        s = cell.strip()
        if not re.fullmatch(r':?-{3,}:?', s):
            return None
        left = s.startswith(':')
        right = s.endswith(':')
        if left and right:
            aligns.append('center')
        elif right:
            aligns.append('right')
        else:
            aligns.append('left')
    return aligns


def _list_match(line):
    m = _TASK_RE.match(line)
    if m:
        indent = len(m.group(1).replace('\t', '  ')) // 2
        marker = '☑ ' if m.group(2).lower() == 'x' else '☐ '
        return min(3, indent), marker, m.group(3)
    m = _UL_RE.match(line)
    if m:
        indent = len(m.group(1).replace('\t', '  ')) // 2
        level = min(3, indent)
        return level, _LIST_BULLETS[min(level, 2)], m.group(2)
    m = _OL_RE.match(line)
    if m:
        indent = len(m.group(1).replace('\t', '  ')) // 2
        return min(3, indent), f'{m.group(2)}. ', m.group(3)
    return None


def _is_block_starter(lines, idx):
    line = lines[idx]
    if not line.strip():
        return True
    if _FENCE_OPEN_RE.match(line) or _HR_RE.match(line) or _QUOTE_RE.match(line):
        return True
    if _list_match(line) is not None:
        return True
    m = _ATX_RE.match(line)
    if m and (m.group(2) is not None or not line.strip().rstrip('#')):
        return True
    if idx + 1 < len(lines) and '|' in line and _parse_table_alignments(lines[idx + 1]) is not None:
        return True
    return False


def parse_blocks(text):
    normalized = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    lines = normalized.split('\n')
    blocks = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            fence = fence_match.group(1)
            fence_char = fence[0]
            fence_len = len(fence)
            info = fence_match.group(2).strip()
            if fence_char == '`' and '`' in info:
                info = ''
            lang = info.split()[0] if info else ''
            i += 1
            code_lines = []
            close_re = re.compile(rf'^\s{{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$')
            while i < n and not close_re.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            blocks.append({'kind': 'code', 'lang': lang, 'lines': code_lines or ['']})
            continue

        if i + 1 < n and '|' in line:
            aligns = _parse_table_alignments(lines[i + 1])
            if aligns is not None:
                headers = _split_table_row(line)
                cols = max(len(headers), len(aligns))
                headers = headers + [''] * (cols - len(headers))
                aligns = aligns + ['left'] * (cols - len(aligns))
                i += 2
                rows = []
                while i < n and lines[i].strip() and '|' in lines[i]:
                    if _FENCE_OPEN_RE.match(lines[i]):
                        break
                    cells = _split_table_row(lines[i])
                    if len(cells) < cols:
                        cells = cells + [''] * (cols - len(cells))
                    elif len(cells) > cols:
                        cells = cells[:cols]
                    rows.append(cells)
                    i += 1
                blocks.append({'kind': 'table', 'headers': headers[:cols], 'aligns': aligns[:cols], 'rows': rows})
                continue

        if _HR_RE.match(line):
            blocks.append({'kind': 'hr'})
            i += 1
            continue

        atx = _ATX_RE.match(line)
        if atx:
            body = re.sub(r'\s+#+\s*$', '', (atx.group(2) or '').strip())
            if body or line.strip().rstrip('#') == '':
                blocks.append({'kind': 'heading', 'level': len(atx.group(1)), 'text': body})
                i += 1
                continue

        if _QUOTE_RE.match(line):
            quote_lines = []
            while i < n:
                qm = _QUOTE_RE.match(lines[i])
                if not qm:
                    break
                quote_lines.append(qm.group(1))
                i += 1
            blocks.append({'kind': 'quote', 'lines': quote_lines})
            continue

        if _list_match(line) is not None:
            items = []
            while i < n:
                lm = _list_match(lines[i])
                if lm is None:
                    break
                items.append(lm)
                i += 1
            blocks.append({'kind': 'list', 'items': items})
            continue

        para_lines = [line]
        i += 1
        while i < n and not _is_block_starter(lines, i):
            para_lines.append(lines[i])
            i += 1
        blocks.append({'kind': 'paragraph', 'lines': para_lines})

    return blocks


def _span_char_format(span, *, base_px=12, force_bold=False, role='normal'):
    fmt = QTextCharFormat()
    if span['code']:
        font = code_font(max(10, base_px - 1))
        font.setBold(force_bold or span['bold'])
        font.setItalic(span['italic'])
        fmt.setFont(font)
        fmt.setProperty(PROP_INLINE_ROLE, 'code')
        if span['href']:
            fmt.setAnchor(True)
            fmt.setAnchorHref(span['href'])
            fmt.setFontUnderline(True)
        return fmt

    font = ui_font(base_px)
    if base_px != 12:
        font.setPixelSize(base_px)
    if force_bold or span['bold']:
        font.setWeight(QFont.Weight.DemiBold if base_px >= 13 else QFont.Weight.Bold)
    font.setItalic(span['italic'])
    fmt.setFont(font)
    fmt.setFontStrikeOut(span['strike'])
    if span['href']:
        fmt.setAnchor(True)
        fmt.setAnchorHref(span['href'])
        fmt.setFontUnderline(True)
        fmt.setProperty(PROP_INLINE_ROLE, 'link')
    else:
        fmt.setProperty(PROP_INLINE_ROLE, role)
    return fmt


def _insert_inline(cursor, text, *, base_px=12, force_bold=False, role='normal'):
    spans = parse_inline(text)
    if not spans:
        return
    for span in spans:
        cursor.insertText(span['text'], _span_char_format(span, base_px=base_px, force_bold=force_bold, role=role))


def _make_block_format(
    kind,
    *,
    indent=0,
    heading_level=0,
    msg_index=0,
    first=False,
    last=False,
    align=None,
):
    fmt = QTextBlockFormat()
    fmt.setProperty(PROP_BLOCK_KIND, kind)
    fmt.setProperty(PROP_INDENT, indent)
    fmt.setProperty(PROP_HEADING_LEVEL, heading_level)
    fmt.setProperty(PROP_MSG_INDEX, msg_index)
    fmt.setProperty(PROP_MSG_FIRST, bool(first))
    fmt.setProperty(PROP_MSG_LAST, bool(last))
    if align == 'center':
        fmt.setAlignment(Qt.AlignmentFlag.AlignCenter)
    elif align == 'right':
        fmt.setAlignment(Qt.AlignmentFlag.AlignRight)
    elif align == 'left':
        fmt.setAlignment(Qt.AlignmentFlag.AlignLeft)
    return fmt


def render_transcript(doc, messages, busy, viewport_width):
    edit = QTextCursor(doc)
    edit.beginEditBlock()
    doc.clear()
    cursor = QTextCursor(doc)

    meta = {
        'user_ranges': [],
        'code_ranges': [],
        'quote_ranges': [],
        'hr_positions': [],
        'action_position': None,
        'has_messages': bool(messages),
    }

    reuse_current = True

    def start_block(kind, *, indent=0, heading_level=0, msg_index=0, first=False, last=False, align=None):
        nonlocal reuse_current
        fmt = _make_block_format(
            kind,
            indent=indent,
            heading_level=heading_level,
            msg_index=msg_index,
            first=first,
            last=last,
            align=align,
        )
        if reuse_current:
            reuse_current = False
            cursor.setBlockFormat(fmt)
        else:
            cursor.insertBlock(fmt)
        return cursor.block().position()

    total_msgs = len(messages)
    for msg_idx, message in enumerate(messages):
        if msg_idx > 0:
            start_block('separator', msg_index=msg_idx - 1)

        role = message.get('role', 'assistant')
        content = str(message.get('content', ''))

        if role == 'user':
            msg_start = cursor.block().position() if reuse_current else cursor.position() + 1
            lines = content.replace('\r\n', '\n').replace('\r', '\n').split('\n')
            plain_fmt = QTextCharFormat()
            plain_fmt.setFont(ui_font(12))
            plain_fmt.setProperty(PROP_INLINE_ROLE, 'normal')
            for idx_line, line_text in enumerate(lines):
                pos = start_block(
                    'user',
                    msg_index=msg_idx,
                    first=(idx_line == 0),
                    last=(idx_line == len(lines) - 1),
                )
                if idx_line == 0:
                    msg_start = pos
                if line_text:
                    cursor.insertText(line_text, plain_fmt)
            msg_end = cursor.position()
            meta['user_ranges'].append(
                {'start': msg_start, 'end': msg_end, 'role': 'user', 'text': content}
            )
            continue

        # Assistant message
        head_fmt = QTextCharFormat()
        hf = ui_font(12)
        hf.setPixelSize(10)
        head_fmt.setFont(hf)
        head_fmt.setProperty(PROP_INLINE_ROLE, 'muted')
        start_block('assistant_heading', msg_index=msg_idx, first=True, last=False)
        cursor.insertText('白龙', head_fmt)

        is_streaming_last = bool(busy) and msg_idx == total_msgs - 1
        if is_streaming_last:
            lines = content.replace('\r\n', '\n').replace('\r', '\n').split('\n')
            body_fmt = QTextCharFormat()
            body_fmt.setFont(ui_font(12))
            body_fmt.setProperty(PROP_INLINE_ROLE, 'normal')
            for idx_line, line_text in enumerate(lines):
                start_block(
                    'stream',
                    msg_index=msg_idx,
                    first=(idx_line == 0),
                    last=(idx_line == len(lines) - 1),
                )
                if line_text:
                    cursor.insertText(line_text, body_fmt)
            continue

        parsed = parse_blocks(content)
        if not parsed:
            start_block('paragraph', msg_index=msg_idx, first=True, last=True)
            continue

        num_blocks = len(parsed)
        for b_idx, blk in enumerate(parsed):
            is_first_body = b_idx == 0
            is_last_body = b_idx == num_blocks - 1
            bkind = blk['kind']

            if bkind == 'heading':
                lvl = blk['level']
                px = _HEADING_SIZES.get(lvl, 12)
                start_block(
                    'heading',
                    heading_level=lvl,
                    msg_index=msg_idx,
                    first=is_first_body,
                    last=is_last_body,
                )
                _insert_inline(cursor, blk['text'], base_px=px, force_bold=True, role='heading')

            elif bkind == 'paragraph':
                plines = blk['lines']
                for li, line_text in enumerate(plines):
                    start_block(
                        'paragraph',
                        indent=1 if li == 0 else 0,
                        msg_index=msg_idx,
                        first=(is_first_body and li == 0),
                        last=(is_last_body and li == len(plines) - 1),
                    )
                    _insert_inline(cursor, line_text, base_px=12, role='normal')

            elif bkind == 'list':
                items = blk['items']
                marker_fmt = QTextCharFormat()
                marker_fmt.setFont(ui_font(12))
                marker_fmt.setProperty(PROP_INLINE_ROLE, 'muted')
                for li, (level, marker, item_text) in enumerate(items):
                    start_block(
                        'list',
                        indent=level,
                        msg_index=msg_idx,
                        first=(is_first_body and li == 0),
                        last=(is_last_body and li == len(items) - 1),
                    )
                    cursor.insertText(marker, marker_fmt)
                    _insert_inline(cursor, item_text, base_px=12, role='normal')

            elif bkind == 'quote':
                qlines = blk['lines']
                q_start = None
                q_end = None
                for li, line_text in enumerate(qlines):
                    pos = start_block(
                        'quote',
                        msg_index=msg_idx,
                        first=(is_first_body and li == 0),
                        last=(is_last_body and li == len(qlines) - 1),
                    )
                    if q_start is None:
                        q_start = pos
                    q_end = pos
                    _insert_inline(cursor, line_text, base_px=12, role='quote')
                if q_start is not None:
                    meta['quote_ranges'].append({'start': q_start, 'end': q_end})

            elif bkind == 'code':
                clines = blk['lines']
                lang = blk['lang']
                c_start = None
                c_end = None
                if lang:
                    lang_fmt = QTextCharFormat()
                    lf = code_font(10)
                    lang_fmt.setFont(lf)
                    lang_fmt.setProperty(PROP_INLINE_ROLE, 'muted')
                    c_start = start_block(
                        'code_lang',
                        msg_index=msg_idx,
                        first=is_first_body,
                        last=False,
                    )
                    cursor.insertText(lang, lang_fmt)
                    c_end = c_start
                cfmt = QTextCharFormat()
                cfmt.setFont(code_font(11))
                cfmt.setProperty(PROP_INLINE_ROLE, 'code_block')
                for li, line_text in enumerate(clines):
                    pos = start_block(
                        'code',
                        msg_index=msg_idx,
                        first=(is_first_body and not lang and li == 0),
                        last=(is_last_body and li == len(clines) - 1),
                    )
                    if c_start is None:
                        c_start = pos
                    c_end = pos
                    if line_text:
                        cursor.insertText(line_text, cfmt)
                if c_start is not None:
                    meta['code_ranges'].append({'start': c_start, 'end': c_end})

            elif bkind == 'hr':
                pos = start_block(
                    'hr',
                    msg_index=msg_idx,
                    first=is_first_body,
                    last=is_last_body,
                )
                meta['hr_positions'].append(pos)

            elif bkind == 'table':
                headers = blk['headers']
                aligns = blk['aligns']
                rows = blk['rows']
                cols = len(headers)
                if not reuse_current:
                    cursor.insertBlock()
                table_fmt = QTextTableFormat()
                table_fmt.setBorder(1)
                table_fmt.setCellPadding(5)
                table_fmt.setCellSpacing(0)
                table_fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 96))
                table_fmt.setTopMargin(6)
                table_fmt.setBottomMargin(4)
                table = cursor.insertTable(1 + len(rows), cols, table_fmt)

                for c_idx in range(cols):
                    cell_cur = table.cellAt(0, c_idx).firstCursorPosition()
                    cell_cur.setBlockFormat(
                        _make_block_format(
                            'table_header',
                            msg_index=msg_idx,
                            align=aligns[c_idx],
                        )
                    )
                    _insert_inline(cell_cur, headers[c_idx], base_px=11, force_bold=True, role='heading')

                for r_idx, row_cells in enumerate(rows):
                    for c_idx in range(cols):
                        cell_cur = table.cellAt(1 + r_idx, c_idx).firstCursorPosition()
                        cell_cur.setBlockFormat(
                            _make_block_format(
                                'table_cell',
                                msg_index=msg_idx,
                                align=aligns[c_idx],
                            )
                        )
                        _insert_inline(cell_cur, row_cells[c_idx], base_px=11, role='normal')

                after_pos = table.lastCursorPosition().position() + 1
                cursor.setPosition(after_pos)
                cursor.setBlockFormat(
                    _make_block_format(
                        'after_table',
                        msg_index=msg_idx,
                        last=is_last_body,
                    )
                )
                reuse_current = True

    meta['action_position'] = doc.characterCount() - 1 if messages and not busy else None
    edit.endEditBlock()
    restyle_transcript(doc, meta, viewport_width, meta['action_position'] is not None)
    return meta


def restyle_transcript(doc, meta, viewport_width, has_actions):
    width = max(80, float(viewport_width or 334))
    metric = QFontMetricsF(ui_font(12))
    for item in meta.get('user_ranges', ()):
        measured = max((metric.horizontalAdvance(line) for line in item['text'].split('\n')), default=0)
        item['width'] = min(width * 0.88, max(24, measured + 22))
        item['x'] = width - item['width']

    user_items = list(meta.get('user_ranges', ()))
    user_idx = 0
    code_starts = {r['start'] for r in meta.get('code_ranges', ())}
    code_ends = {r['end'] for r in meta.get('code_ranges', ())}
    quote_starts = {r['start'] for r in meta.get('quote_ranges', ())}
    quote_ends = {r['end'] for r in meta.get('quote_ranges', ())}

    c_ink = QColor(theme_color('#393343'))
    c_muted = QColor(theme_color('#706879'))
    c_accent_text = QColor(theme_color('#75618d'))
    c_code_bg = QColor(theme_color('#f5f2f7'))
    c_border = QColor(theme_color('#ded2e7'))

    last_doc_block = doc.lastBlock()
    edit = QTextCursor(doc)
    edit.beginEditBlock()

    block = doc.begin()
    seen_tables = set()

    while block.isValid():
        bfmt = block.blockFormat()
        kind = bfmt.property(PROP_BLOCK_KIND) or 'stream'
        is_first = bool(bfmt.property(PROP_MSG_FIRST))
        is_last = bool(bfmt.property(PROP_MSG_LAST))
        indent = int(bfmt.property(PROP_INDENT) or 0)
        heading_lvl = int(bfmt.property(PROP_HEADING_LEVEL) or 0)
        is_final_doc_block = block == last_doc_block

        cur = QTextCursor(block)
        tbl = cur.currentTable()
        if tbl is not None:
            key = tbl.firstPosition()
            if key not in seen_tables:
                seen_tables.add(key)
                tfmt = tbl.format()
                tfmt.setBorderBrush(c_border)
                tbl.setFormat(tfmt)
                hdr_fmt = QTextCharFormat()
                hdr_fmt.setBackground(c_code_bg)
                for c_idx in range(tbl.columns()):
                    tbl.cellAt(0, c_idx).setFormat(hdr_fmt)
            new_bf = QTextBlockFormat()
            new_bf.setProperty(PROP_BLOCK_KIND, kind)
            new_bf.setProperty(PROP_INDENT, indent)
            new_bf.setProperty(PROP_MSG_INDEX, bfmt.property(PROP_MSG_INDEX))
            new_bf.setAlignment(bfmt.alignment())
            new_bf.setLeftMargin(2)
            new_bf.setRightMargin(2)
            new_bf.setTopMargin(0)
            new_bf.setBottomMargin(0)
            new_bf.setLineHeight(19.0, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
            cur.setBlockFormat(new_bf)
        else:
            new_bf = QTextBlockFormat()
            for prop in (
                PROP_BLOCK_KIND,
                PROP_INDENT,
                PROP_HEADING_LEVEL,
                PROP_MSG_INDEX,
                PROP_MSG_FIRST,
                PROP_MSG_LAST,
            ):
                val = bfmt.property(prop)
                if val is not None:
                    new_bf.setProperty(prop, val)

            right_margin = max(3.0, width * 0.04)
            left_margin = 3.0
            top_margin = 0.0
            bottom_margin = 0.0
            line_height = 22.2

            if kind == 'separator':
                line_height = 12.0
            elif kind == 'user':
                bpos = block.position()
                while user_idx + 1 < len(user_items) and bpos > user_items[user_idx]['end']:
                    user_idx += 1
                uitem = user_items[user_idx] if user_idx < len(user_items) else {'x': 0}
                left_margin = uitem.get('x', 0) + 11
                right_margin = 11.0
                top_margin = 8.0 if is_first else 0.0
                bottom_margin = 8.0 if is_last else 0.0
            elif kind == 'assistant_heading':
                line_height = 18.5
                bottom_margin = 3.0
            elif kind == 'heading':
                px = _HEADING_SIZES.get(heading_lvl, 12)
                line_height = max(21.0, px * 1.45)
                top_margin = 4.0 if is_first else 10.0
                bottom_margin = 3.0
            elif kind == 'paragraph':
                if indent and not is_first:
                    top_margin = 7.0
            elif kind == 'list':
                left_margin = 8.0 + indent * 14.0
                if is_first:
                    top_margin = 2.0
                if is_last:
                    bottom_margin = 2.0
            elif kind == 'quote':
                bpos = block.position()
                left_margin = 14.0
                line_height = 21.0
                if bpos in quote_starts:
                    top_margin = 4.0 if is_first else 8.0
                if bpos in quote_ends:
                    bottom_margin = 4.0
            elif kind == 'code_lang':
                left_margin = 12.0
                right_margin = max(12.0, right_margin)
                line_height = 16.0
                top_margin = 6.0 if is_first else 10.0
                bottom_margin = 1.0
            elif kind == 'code':
                bpos = block.position()
                left_margin = 12.0
                right_margin = max(12.0, right_margin)
                line_height = 18.5
                if bpos in code_starts:
                    top_margin = 6.0 if is_first else 10.0
                if bpos in code_ends:
                    bottom_margin = 6.0
            elif kind == 'hr':
                line_height = 12.0
                top_margin = 4.0 if not is_first else 0.0
                bottom_margin = 4.0
            elif kind == 'after_table':
                line_height = 6.0
                top_margin = 0.0
                bottom_margin = 2.0
            elif kind == 'stream':
                if not is_first:
                    top_margin = 7.0

            new_bf.setLeftMargin(left_margin)
            new_bf.setRightMargin(right_margin)
            new_bf.setTopMargin(top_margin)
            new_bf.setBottomMargin(bottom_margin)
            new_bf.setLineHeight(line_height, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
            cur.setBlockFormat(new_bf)

        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid() and frag.length() > 0:
                cf = frag.charFormat()
                role_prop = cf.property(PROP_INLINE_ROLE) or (
                    'muted' if kind in ('assistant_heading', 'code_lang') else
                    'code_block' if kind == 'code' else
                    'quote' if kind == 'quote' else
                    'normal'
                )
                patch = QTextCharFormat()
                if role_prop == 'link' or cf.anchorHref():
                    patch.setForeground(c_accent_text)
                    if role_prop == 'code':
                        patch.setBackground(c_code_bg)
                    patch.setFontUnderline(True)
                elif role_prop == 'code':
                    patch.setForeground(c_accent_text)
                    patch.setBackground(c_code_bg)
                elif role_prop in ('muted', 'quote'):
                    patch.setForeground(c_muted)
                else:
                    patch.setForeground(c_ink)
                fcur = QTextCursor(doc)
                fcur.setPosition(frag.position())
                fcur.setPosition(frag.position() + frag.length(), QTextCursor.MoveMode.KeepAnchor)
                fcur.mergeCharFormat(patch)
            it += 1

        block = block.next()

    edit.endEditBlock()
