"""Ordering/title inference is deterministic and preserves every supplied source span."""
import unittest
from workbench_import import analyse_import, filename_title

def parts(*rows):
    return [(name, text.encode('utf-8')) for name, text in rows]

class BookImportTests(unittest.TestCase):
    def test_numeric_parts_sort_naturally_and_chapter_is_not_a_book_title(self):
        plan, text = analyse_import(parts(('计算机网络_part10.md', '# 第十章 路由\n尾卷。'), ('计算机网络_part2.md', '# 第二章 物理层\n中卷。'), ('计算机网络_part1.md', '# 计算机网络\n# 第一章 概述\n首卷。')))
        self.assertEqual([r['part_number'] for r in plan['files']], [1, 2, 10])
        self.assertEqual(plan['title'], '计算机网络')
        self.assertLess(text.index('首卷'), text.index('中卷'))
        self.assertLess(text.index('中卷'), text.index('尾卷'))

    def test_filename_page_ranges_sort_and_preserve_edition_in_title(self):
        plan, _ = analyse_import(parts(('计算机网络第8版_p201-400.md', '# 第三章\nB'), ('计算机网络第8版_p1-200.md', '# 第一章\nA')))
        self.assertEqual(plan['title'], '计算机网络第8版')
        self.assertEqual(plan['order_basis'], '文件名页码范围')
        self.assertEqual(plan['files'][0]['filename_page_start'], 1)
        self.assertEqual(filename_title('操作系统（第1-200页）.md'), '操作系统')

    def test_content_page_markers_take_precedence_over_misleading_names(self):
        plan, _ = analyse_import(parts(('part1.md', '<!-- page: 201 -->\n# 第三章\nB'), ('part2.md', '<!-- page: 1 -->\n# 第一章\nA')), title='操作系统')
        self.assertEqual(plan['files'][0]['filename'], 'part2.md')
        self.assertEqual(plan['order_basis'], '正文页码')

    def test_content_chapters_can_order_anonymous_filenames(self):
        plan, _ = analyse_import(parts(('scan_b.md', '# 第十章\n第二部分'), ('scan_a.md', '# 第二章\n第一部分')))
        self.assertEqual([r['chapter_start'] for r in plan['files']], [2, 10])
        self.assertEqual(plan['order_confidence'], 'medium')

    def test_yaml_and_explicit_book_name_detection(self):
        plan, _ = analyse_import(parts(('part1.md', '---\ntitle: "操作系统原理"\n---\n# 第一章\n正文')))
        self.assertEqual(plan['title'], '操作系统原理')
        plan, _ = analyse_import(parts(('part1.md', '书名：《操作系统》\n# 第一章\n正文')))
        self.assertEqual(plan['title'], '操作系统')

    def test_chinese_volumes_and_uncertain_order(self):
        plan, _ = analyse_import(parts(('教材下册.md', '尾部分'), ('教材上册.md', '首部分')))
        self.assertEqual(plan['files'][0]['filename'], '教材上册.md')
        self.assertEqual(plan['title'], '教材')
        plan, _ = analyse_import(parts(('z.md', '末段'), ('a.md', '首段')))
        self.assertEqual(plan['order_confidence'], 'low')
        self.assertTrue(any('核对文件顺序' in warning for warning in plan['warnings']))

    def test_conflicting_chapters_and_page_overlap_are_not_hidden(self):
        plan, text = analyse_import(parts(('book_p1-200.md', '# 第三章\n保留A。'), ('book_p190-400.md', '# 第一章\n保留B。')))
        self.assertEqual(plan['order_confidence'], 'low')
        self.assertTrue(any('冲突' in w for w in plan['warnings']))
        self.assertTrue(any('重叠' in w for w in plan['warnings']))
        self.assertIn('保留A', text)
        self.assertIn('保留B', text)

    def test_manual_order_must_be_a_complete_permutation_of_the_original_files(self):
        files = parts(('book_part1.md', '首部分'), ('book_part2.md', '尾部分'))
        preview, _ = analyse_import(files)
        ids = [r['id'] for r in preview['files']]
        plan, text = analyse_import(files, order=ids[::-1], title='人工书名')
        self.assertEqual(plan['title'], '人工书名')
        self.assertTrue(text.startswith('尾部分'))
        with self.assertRaises(ValueError):
            analyse_import(files, order=[ids[0], ids[0]])
        with self.assertRaises(ValueError):
            analyse_import(files, order=['foreign'])

    def test_mid_sentence_and_codepoint_offsets_preserve_source(self):
        files = parts(('书_part1.md', '# 书\n可以采'), ('书_part2.md', '用这种方法。'))
        plan, text = analyse_import(files)
        self.assertIn('可以采用这种方法。', text)
        for row, (_, raw) in zip(plan['files'], files):
            self.assertEqual(text[row['start']:row['end']], raw.decode())
        _, paragraph = analyse_import(files, join_mode='paragraph')
        self.assertIn('可以采\n\n用', paragraph)

    def test_duplicate_empty_invalid_utf8_and_traversal_fail_before_import(self):
        for files in ([('a.md', b'x'), ('b.md', b'x')], [('a.md', b' ')], [('a.md', b'\xff')], [('../x.md', b'x')], [('x.pdf', b'x')]):
            with self.subTest(files=[r[0] for r in files]), self.assertRaises(ValueError):
                analyse_import(files)

    def test_fenced_code_is_not_used_as_a_title(self):
        plan, _ = analyse_import(parts(('操作系统_part1.md', '```md\n# 错误书名\n```\n# 第一章\n正文')))
        self.assertEqual(plan['title'], '操作系统')

if __name__ == '__main__':
    unittest.main()
