"""飞书 Docx Block 构建与解析的回归测试（纯函数，从 portfolio_professional 拆出）。"""

import unittest

from market_monitor.report import feishu_doc_blocks as blocks


class BlockBuilderTest(unittest.TestCase):
    def test_text_block_bold_flag(self):
        plain = blocks.make_text_block("hi")
        bold = blocks.make_text_block("hi", True)
        self.assertEqual(2, plain["block_type"])
        self.assertEqual({}, plain["text"]["elements"][0]["text_run"]["text_element_style"])
        self.assertEqual({"bold": True}, bold["text"]["elements"][0]["text_run"]["text_element_style"])

    def test_heading_block_level_mapping(self):
        self.assertEqual(3, blocks.make_heading_block(1, "标题")["block_type"])
        self.assertEqual(4, blocks.make_heading_block(2, "标题")["block_type"])
        self.assertEqual(11, blocks.make_heading_block(9, "标题")["block_type"])
        # 超过 9 级降级为普通文本块
        self.assertEqual(2, blocks.make_heading_block(10, "标题")["block_type"])

    def test_separator_block(self):
        sep = blocks.make_sep_block()
        self.assertEqual(2, sep["block_type"])
        self.assertIn("━", sep["text"]["elements"][0]["text_run"]["content"])

    def test_rich_text_block_keeps_order(self):
        block = blocks.make_rich_text_block([("普通", False), ("粗体", True)])
        elements = block["text"]["elements"]
        self.assertEqual(["普通", "粗体"], [e["text_run"]["content"] for e in elements])
        self.assertEqual({"bold": True}, elements[1]["text_run"]["text_element_style"])

    def test_simple_table_block_count(self):
        result = blocks.build_simple_table(["列1", "列2"], [["a", "b"], ["c", "d"]])
        # 表头 + 分隔线 + 2 行数据
        self.assertEqual(4, len(result))
        self.assertEqual([], blocks.build_simple_table([], []))


class ParserTest(unittest.TestCase):
    def test_parse_html_table(self):
        html = "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
        headers, rows = blocks.parse_html_table(html)
        self.assertEqual(["A", "B"], headers)
        self.assertEqual([["1", "2"]], rows)

    def test_parse_inline_text_mixes_bold(self):
        block = blocks.parse_inline_text("<b>粗</b>普通")
        self.assertEqual(2, len(block["text"]["elements"]))
        self.assertEqual(
            {"bold": True}, block["text"]["elements"][0]["text_run"]["text_element_style"]
        )

    def test_parse_inline_text_plain(self):
        block = blocks.parse_inline_text("纯文本")
        self.assertEqual(2, block["block_type"])
        self.assertEqual("纯文本", block["text"]["elements"][0]["text_run"]["content"])

    def test_build_doc_blocks_handles_heading_paragraph_and_table(self):
        xml = "<h1>一、标题</h1>\n<p>正文</p>\n<table><tr><th>A</th></tr><tr><td>1</td></tr></table>"
        result = blocks.build_doc_blocks(xml)
        self.assertGreaterEqual(len(result), 3)
        types = [b["block_type"] for b in result]
        # 报告 XML 的 h1 在文档中降一级为 H2（block_type=4），且前置分隔块
        self.assertIn(4, types)
        self.assertIn(2, types)
        self.assertIn("━", result[0]["text"]["elements"][0]["text_run"]["content"])


if __name__ == "__main__":
    unittest.main()
