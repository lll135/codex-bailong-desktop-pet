"""Tests for zero-dependency Markdown parsing and safety rules."""
import unittest

from chat_markdown import parse_blocks, parse_inline, safe_href


class ChatMarkdownParserTests(unittest.TestCase):
    def test_inline_formatting_and_escaping(self):
        spans = parse_inline(r'***both*** **bold** *em* ~~gone~~ `**raw**` \*lit\* my_var_name')
        self.assertEqual(spans[0], {'text': 'both', 'bold': True, 'italic': True, 'strike': False, 'code': False, 'href': ''})
        self.assertEqual(spans[2], {'text': 'bold', 'bold': True, 'italic': False, 'strike': False, 'code': False, 'href': ''})
        self.assertEqual(spans[4], {'text': 'em', 'bold': False, 'italic': True, 'strike': False, 'code': False, 'href': ''})
        self.assertEqual(spans[6], {'text': 'gone', 'bold': False, 'italic': False, 'strike': True, 'code': False, 'href': ''})
        self.assertEqual(spans[8], {'text': '**raw**', 'bold': False, 'italic': False, 'strike': False, 'code': True, 'href': ''})
        self.assertIn('*lit* my_var_name', spans[9]['text'])
        self.assertFalse(any(s['italic'] and 'var' in s['text'] for s in spans))

    def test_links_validate_schemes_and_balanced_parens(self):
        good = parse_inline('see [docs **v1**](https://example.com/a_(b)?x=1) and [local](file:///C:/a.txt)')
        links = [s for s in good if s['href']]
        self.assertEqual(len(links), 3)
        self.assertEqual(links[0]['href'], 'https://example.com/a_(b)?x=1')
        self.assertFalse(links[0]['bold'])
        self.assertTrue(links[1]['bold'])
        self.assertEqual(links[2]['href'], 'file:///C:/a.txt')

        bad = parse_inline('nope [xss](javascript:alert(1)) or [cmd](cmd:calc)')
        self.assertFalse(any(s['href'] for s in bad))
        self.assertEqual(''.join(s['text'] for s in bad), 'nope [xss](javascript:alert(1)) or [cmd](cmd:calc)')
        self.assertEqual(safe_href('https://ok.example/path'), 'https://ok.example/path')
        self.assertEqual(safe_href('javascript:void(0)'), '')
        self.assertEqual(safe_href('http://'), '')

    def test_blocks_cover_headings_fences_lists_quotes_hr_and_tables(self):
        md = (
            '# Title One\n'
            '### Sub ###\n\n'
            'Line one\nLine two\n\n'
            '> Quote A\n'
            '> Quote B\n\n'
            '- Bullet 1\n'
            '  * Nested 2\n'
            '- [ ] Todo\n'
            '- [x] Done\n'
            '12. Ordered\n\n'
            '---\n\n'
            '```python\n'
            'def hi():\n'
            '    return "**not bold**"\n'
            '```\n\n'
            '| Col A | `Col` | Num |\n'
            '| :--- | :---: | ---: |\n'
            '| left | **mid** | 42 |\n'
        )
        blocks = parse_blocks(md)
        kinds = [b['kind'] for b in blocks]
        self.assertEqual(kinds, ['heading', 'heading', 'paragraph', 'quote', 'list', 'hr', 'code', 'table'])
        self.assertEqual(blocks[0], {'kind': 'heading', 'level': 1, 'text': 'Title One'})
        self.assertEqual(blocks[1], {'kind': 'heading', 'level': 3, 'text': 'Sub'})
        self.assertEqual(blocks[2]['lines'], ['Line one', 'Line two'])
        self.assertEqual(blocks[3]['lines'], ['Quote A', 'Quote B'])
        self.assertEqual(
            blocks[4]['items'],
            [
                (0, '• ', 'Bullet 1'),
                (1, '◦ ', 'Nested 2'),
                (0, '☐ ', 'Todo'),
                (0, '☑ ', 'Done'),
                (0, '12. ', 'Ordered'),
            ],
        )
        self.assertEqual(blocks[6], {'kind': 'code', 'lang': 'python', 'lines': ['def hi():', '    return "**not bold**"']})
        self.assertEqual(blocks[7]['aligns'], ['left', 'center', 'right'])
        self.assertEqual(blocks[7]['rows'], [['left', '**mid**', '42']])

    def test_unclosed_code_fence_stays_code_block(self):
        blocks = parse_blocks('~~~js\nconst x = 1;')
        self.assertEqual(blocks, [{'kind': 'code', 'lang': 'js', 'lines': ['const x = 1;']}])


if __name__ == '__main__':
    unittest.main()
