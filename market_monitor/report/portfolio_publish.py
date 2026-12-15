"""持仓报告的飞书文档创建、卡片构建与推送。

从 ProfessionalETFReportGenerator 拆出的 mixin，方法仍通过 self 协作。
"""
from market_monitor.report.feishu_doc_blocks import build_doc_blocks
from market_monitor.report.feishu_doc_blocks import build_simple_table
from market_monitor.report.feishu_doc_blocks import make_heading_block
from market_monitor.report.feishu_doc_blocks import make_rich_text_block
from market_monitor.report.feishu_doc_blocks import make_sep_block
from market_monitor.report.feishu_doc_blocks import make_text_block
from market_monitor.report.feishu_doc_blocks import parse_html_table
from market_monitor.report.feishu_doc_blocks import parse_inline_text
import json
import os
import subprocess


class PortfolioPublishMixin:
    def _get_feishu_token(self) -> str:
        """获取飞书 tenant_access_token"""
        import requests
        app_id = os.getenv('FEISHU_APP_ID', '')
        app_secret = os.getenv('FEISHU_APP_SECRET', '')
        # 调试：打印环境变量状态
        print(f"   [DEBUG] FEISHU_APP_ID 存在: {bool(app_id)}, 长度: {len(app_id) if app_id else 0}")
        print(f"   [DEBUG] FEISHU_APP_SECRET 存在: {bool(app_secret)}, 长度: {len(app_secret) if app_secret else 0}")
        if not app_id or not app_secret:
            print("   错误: FEISHU_APP_ID 或 FEISHU_APP_SECRET 未设置")
            return None
        resp = requests.post(
            'https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal',
            json={'app_id': app_id, 'app_secret': app_secret},
            timeout=10
        )
        data = resp.json()
        if data.get('code') == 0:
            return data.get('tenant_access_token')
        print(f"   获取 token 失败: {data}")
        return None

    def create_doc(self) -> tuple:
        """创建飞书文档 - 使用 lark-cli XML 格式（原生支持表格/标题/粗体）"""
        print(f"📄 正在创建飞书文档...")
        
        content_xml = self.generate(llm_text=getattr(self, '_llm_text', None))
        
        try:
            # 通过 stdin 传入 XML 内容（避免命令行参数长度限制）
            result = subprocess.run(
                ['lark-cli', 'docs', '+create', '--api-version', 'v2',
                 '--content', '-', '--doc-format', 'xml'],
                capture_output=True, text=True, timeout=30,
                input=content_xml,
                cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            )
            
            if result.returncode == 0:
                try:
                    data = json.loads(result.stdout.strip())
                    if data.get('ok'):
                        doc_info = data.get('data', {}).get('document', {})
                        doc_id = doc_info.get('document_id', '')
                        doc_url = doc_info.get('url', '') or f'https://my.feishu.cn/docx/{doc_id}'
                        print(f"   文档创建成功（表格模式）: {doc_url}")
                        return doc_id, doc_url
                except json.JSONDecodeError:
                    pass
            
            print(f"   lark-cli 返回异常: {result.stderr[:200] if result.stderr else result.stdout[:200]}")
            return self._create_doc_raw()
        
        except FileNotFoundError:
            print("   ⚠ lark-cli 不可用，回退到 REST API")
            return self._create_doc_raw()
        except Exception as e:
            print(f"   lark-cli 异常: {e}")
            return self._create_doc_raw()

    def _create_doc_raw(self) -> tuple:
        """回退方案：使用 REST API 创建纯文本文档（无表格）"""
        import requests
        token = self._get_feishu_token()
        if not token:
            return None, None
        
        headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}
        
        create_resp = requests.post(
            'https://open.feishu.cn/open-apis/docx/v1/documents',
            headers=headers,
            json={'title': f'ETF持仓分析报告 {self.report_date}'},
            timeout=10
        )
        create_data = create_resp.json()
        if create_data.get('code') != 0:
            print(f"   创建文档失败: {create_data}")
            return None, None
        
        doc_id = create_data.get('data', {}).get('document', {}).get('document_id', '')
        doc_url = f"https://my.feishu.cn/docx/{doc_id}"
        
        # 用结构化 blocks 写入
        content_xml = self.generate(llm_text=getattr(self, '_llm_text', None))
        blocks = self._build_doc_blocks(content_xml)
        
        batch_size = 50
        for i in range(0, len(blocks), batch_size):
            batch = blocks[i:i + batch_size]
            write_resp = requests.post(
                f'https://open.feishu.cn/open-apis/docx/v1/documents/{doc_id}/blocks/{doc_id}/children',
                headers=headers,
                json={'children': batch, 'index': -1},
                timeout=30
            )
            wd = write_resp.json()
            if wd.get('code') != 0:
                print(f"   写入第{i//batch_size + 1}批失败: {wd}")
                return doc_id, doc_url
        
        print(f"   文档创建成功（纯文本模式）: {doc_url}")
        return doc_id, doc_url

    @staticmethod
    def _make_text_block(content: str, bold: bool = False) -> dict:
        return make_text_block(content, bold)

    @staticmethod
    def _make_heading_block(level: int, content: str) -> dict:
        return make_heading_block(level, content)

    @staticmethod
    def _make_sep_block() -> dict:
        return make_sep_block()

    @staticmethod
    def _make_rich_text_block(parts: list) -> dict:
        return make_rich_text_block(parts)

    @staticmethod
    def _build_simple_table(headers: list, rows: list) -> list:
        return build_simple_table(headers, rows)

    @staticmethod
    def _build_doc_blocks(xml: str) -> list:
        return build_doc_blocks(xml)

    @staticmethod
    def _parse_html_table(html_text: str) -> tuple:
        return parse_html_table(html_text)

    @staticmethod
    def _parse_inline_text(text: str):
        return parse_inline_text(text)

    def _concentration(self):
        values = sorted((r.get("market_value", 0) for r in self.results), reverse=True)
        if not values or min(values) <= 0:
            return "市值数据不足，暂不计算集中度"
        return f"最大单项占已分析 ETF 市值 {values[0] / sum(values):.1%}"

    def build_feishu_card(self, doc_url: str = None) -> dict:
        """Show concentration and returns first. Technical details stay in the linked report."""
        ordered = sorted(self.results, key=lambda r: r.get("market_value", 0), reverse=True)
        total = sum(r.get("market_value", 0) for r in ordered)
        cost = sum(r.get("cost_value", 0) for r in ordered)
        complete = bool(ordered) and all(r.get("market_value", 0) > 0 for r in ordered)
        known_cost = all(r.get("cost_value", 0) > 0 for r in ordered)
        pnl = f"{total/cost-1:+.1%}" if complete and known_cost else "数据不足"
        lines = [f"**持仓 {len(ordered)} 只**　整体盈亏 {pnl}", self._concentration(), "",
                 "**持仓明细 · 市值占比与盈亏**"]
        for r in ordered:
            name = r.get("etf_name") or r.get("index_name", "")[:12]
            weight = f"{r['market_value']/total:.1%}" if complete else "待核对"
            profit = f"{r['profit_pct']:+.1f}%" if "profit_pct" in r else "待核对"
            lines.append(f"• **{name}**　{weight}　{profit}")
        if doc_url:
            lines.extend(["", "短期信号和仓位分析见完整报告。"])
        content = "\n".join(lines)

        # 构建卡片
        elements = [
            {'tag': 'hr'},
            {'tag': 'div', 'text': {'tag': 'lark_md', 'content': content}}
        ]
        
        # 添加文档链接按钮
        if doc_url:
            elements.append({
                'tag': 'action',
                'actions': [{
                    'tag': 'button',
                    'text': {'tag': 'plain_text', 'content': '📄 查看完整报告'},
                    'type': 'primary',
                    'url': doc_url
                }]
            })
        
        elements.append({
            'tag': 'note',
            'elements': [{'tag': 'plain_text', 'content': '⚠️ 本报告仅供参考，不构成投资建议'}]
        })
        
        return {
            'msg_type': 'interactive',
            'card': {
                'config': {'wide_screen_mode': True},
                'header': {
                    'title': {'tag': 'plain_text', 'content': '📊 ETF持仓分析报告'},
                    'subtitle': {'tag': 'plain_text', 'content': f'{self.report_date}'},
                    'template': 'blue'
                },
                'elements': elements
            }
        }

    def send_to_feishu(self, doc_url: str = None) -> bool:
        """发送飞书卡片消息"""
        try:
            from market_monitor.config import FEISHU_WEBHOOK
            import requests
            
            if not FEISHU_WEBHOOK:
                print("⚠ 飞书 Webhook 未配置")
                return False
            
            payload = self.build_feishu_card(doc_url)
            
            response = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={'Content-Type': 'application/json'},
                timeout=30
            )
            
            result = response.json()
            if result.get('code') == 0:
                print("✅ 飞书卡片消息已发送")
                return True
            else:
                print(f"⚠ 飞书发送失败: {result}")
                return False
                
        except Exception as e:
            print(f"⚠ 发送到飞书失败: {e}")
            return False

