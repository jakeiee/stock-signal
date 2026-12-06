"""飞书 Docx Block 构建与报告 XML/HTML 解析（纯函数，无业务状态）。

从 portfolio_professional.py 拆出。
"""

import re
from typing import Any, Dict, List, Tuple


def make_text_block(content: str, bold: bool = False) -> dict:
    """创建普通文本块。"""
    style = {'bold': bold} if bold else {}
    return {
        'block_type': 2,
        'text': {
            'elements': [{'text_run': {'content': content, 'text_element_style': style}}],
            'style': {}
        }
    }

def make_heading_block(level: int, content: str) -> dict:
    """创建标题块 (level 1-9)。block_type: 3=H1, 4=H2, ... 11=H9"""
    return {
        'block_type': min(2 + level, 11),
        f'heading{min(level, 9)}': {
            'elements': [{'text_run': {'content': content}}],
            'style': {}
        }
    } if level <= 9 else make_text_block(content)

def make_sep_block() -> dict:
    """创建分隔文本块（因 divider block_type=31 不支持作为 children）。"""
    return {'block_type': 2, 'text': {
        'elements': [{'text_run': {'content': '━━━━━━━━━━━━━━━━━━━━━━━━━━━━'}}],
        'style': {}
    }}

def make_rich_text_block(parts: list) -> dict:
    """创建富文本块（支持混合粗体/普通文本）。
    
    parts: [("普通文本", False), ("粗体文本", True), ...]
    """
    elements = []
    for text, bold in parts:
        elements.append({
            'text_run': {
                'content': text,
                'text_element_style': {'bold': bold} if bold else {}
            }
        })
    return {'block_type': 2, 'text': {'elements': elements, 'style': {}}}

def build_simple_table(headers: list, rows: list) -> list:
    """将表格转换为格式化文本块列表。
    
    headers: ["列1", "列2", ...]
    rows: [["r1c1", "r1c2"], ["r2c1", "r2c2"], ...]
    """
    if not headers or not rows:
        return []
    
    ncols = len(headers)
    
    # 计算每列宽度
    col_widths = [len(str(h)) for h in headers]
    for row in rows:
        for j, cell in enumerate(row[:ncols]):
            col_widths[j] = max(col_widths[j], min(len(str(cell)), 20))
    
    blocks = []
    
    # 表头块（加粗）
    header_parts = []
    for i, h in enumerate(headers):
        if i > 0:
            header_parts.append(('  ', False))
        header_parts.append((str(h), True))
    
    # 分隔线
    sep = '─' * (sum(col_widths) + (ncols - 1) * 2)
    
    blocks.append({
        'block_type': 2, 'text': {
            'elements': [{'text_run': {'content': txt, 'text_element_style': {'bold': bold}}} 
                       for txt, bold in header_parts],
            'style': {}
        }
    })
    blocks.append({'block_type': 2, 'text': {
        'elements': [{'text_run': {'content': sep}}], 'style': {}
    }})
    
    # 数据行（每5行一组）
    for row in rows:
        row_parts = []
        for j in range(ncols):
            if j > 0:
                row_parts.append('  ')
            c = str(row[j]) if j < len(row) else ''
            row_parts.append(c[:col_widths[j]*3].ljust(col_widths[j]))
        blocks.append({'block_type': 2, 'text': {
            'elements': [{'text_run': {'content': ''.join(row_parts)}}],
            'style': {}
        }})
    
    return blocks

def build_doc_blocks(xml: str) -> list:
    """将报告XML转换为飞书Docx Block列表。"""
    blocks = []
    lines = xml.split('\n')
    i = 0
    
    in_table = False
    table_lines = []
    
    while i < len(lines):
        line = lines[i].strip()
        
        # 处理表格
        if '<table>' in line:
            in_table = True
            table_lines = [line]
            i += 1
            continue
        
        if in_table:
            table_lines.append(line)
            if '</table>' in line:
                in_table = False
                table_text = ' '.join(table_lines)
                headers, rows = parse_html_table(table_text)
                if headers and rows:
                    blocks.extend(build_simple_table(headers, rows))
                table_lines = []
            i += 1
            continue
        
        # 处理标题（跳过，飞书文档已有独立标题，不重复添加 H1）
        title_match = re.match(r'<title>(.*)</title>', line)
        if title_match:
            i += 1
            continue
        
        h_match = re.match(r'<h1>(.*)</h1>', line)
        if h_match:
            blocks.append(make_sep_block())
            blocks.append(make_heading_block(2, h_match.group(1).strip()))
            i += 1
            continue
        
        h2_match = re.match(r'<h2>(.*)</h2>', line)
        if h2_match:
            blocks.append(make_heading_block(3, h2_match.group(1).strip()))
            i += 1
            continue
        
        # 处理列表
        li_match = re.match(r'<li>(.*)</li>', line)
        if li_match:
            text = re.sub(r'<[^>]+>', '', li_match.group(1))
            blocks.append({'block_type': 2, 'text': {
                'elements': [{'text_run': {'content': '• ' + text}}],
                'style': {}
            }})
            i += 1
            continue
        
        # 处理 callout
        if '<callout' in line:
            i += 1
            callout_text = ''
            while i < len(lines) and '</callout>' not in lines[i]:
                part = re.sub(r'<[^>]+>', '', lines[i]).strip()
                if part:
                    callout_text += part + '\n'
                i += 1
            if callout_text.strip():
                blocks.append(make_sep_block())
                blocks.append(make_text_block('⚠️ ' + callout_text.strip()))
            i += 1
            continue
        
        # 处理普通段落
        p_match = re.match(r'<p>(.*)</p>', line)
        if p_match:
            text = parse_inline_text(p_match.group(1))
            blocks.append(text)
            i += 1
            continue
        
        # 空行跳过
        if not line:
            i += 1
            continue
        
        # 其他：作为普通文本
        clean = re.sub(r'<[^>]+>', '', line).strip()
        if clean and not clean.startswith('<'):
            blocks.append(make_text_block(clean))
        
        i += 1
    
    # 末尾（XML 中已有免责声明+报告时间，不再重复添加）
    return blocks

def parse_html_table(html_text: str) -> tuple:
    """解析HTML表格，返回 (headers, rows)。"""
    # 提取表头
    headers = []
    th_match = re.findall(r'<th>(.*?)</th>', html_text, re.DOTALL)
    for h in th_match:
        headers.append(re.sub(r'<[^>]+>', '', h).strip())
    
    # 提取行
    rows = []
    tr_blocks = re.findall(r'<tr>(.*?)</tr>', html_text, re.DOTALL)
    for tr in tr_blocks:
        tds = re.findall(r'<td>(.*?)</td>', tr, re.DOTALL)
        if tds:
            row = [re.sub(r'<[^>]+>', '', td).strip() for td in tds]
            if any(row):  # 跳过全空行
                rows.append(row)
    
    return headers, rows

def parse_inline_text(text: str):
    """解析内联文本（支持 <b>粗体</b> 和 <em>斜体</em>），并解码 HTML 实体。"""
    # 解码 HTML 实体
    text = text.replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')
    
    # 提取所有内联标签
    parts = []
    last_end = 0
    for m in re.finditer(r'<(b|em|i)>(.*?)</\1>', text):
        if m.start() > last_end:
            parts.append((text[last_end:m.start()], False))
        parts.append((m.group(2), True))  # bold or italic → bold
        last_end = m.end()
    if last_end < len(text):
        parts.append((text[last_end:], False))
    
    if not parts:
        return make_text_block(text)
    
    return make_rich_text_block(parts)
