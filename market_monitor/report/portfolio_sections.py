"""持仓报告的选股、历史、持仓分析与追踪统计章节生成。

从 ProfessionalETFReportGenerator 拆出的 mixin，方法仍通过 self 协作。
"""
from market_monitor.analysis.zhixing import compute_all_indicators as _compute_indicators


class PortfolioSectionsMixin:
    def _generate_selection_section(self) -> str:
        """
        选股推荐模块 v2 — 三阶段筛选。
        
        Phase 1: 东方财富API初筛（KDJ<0, 规模>5000万）→ 取前30只
        Phase 2: xalpha指标过滤（排除深度空头/放量下跌）→ 缩小候选
        Phase 3: 知行评分排序 → 分批推荐（买入/关注/观察）
        """
        if not self.enable_selection:
            return ""
        
        if self._selection_cache is not None:
            return self._selection_cache
        
        print("\n  🔍 [选股模块] 运行ETF筛选流水线...")
        section_parts = []
        skipped_no_map = 0
        skipped_no_data = 0
        skipped_filtered = 0
        
        try:
            from data_access.market.etf_selector import get_selection_etfs
            from market_monitor.analysis.zhixing import fetch_index_history_xalpha, get_trend_status, comprehensive_score
            from market_monitor.etf_index_mapping import lookup_by_index_name
            
            # ── Phase 1: 东方财富API初筛 ──────────────────────────────────
            result1 = get_selection_etfs(scale_min=5000)
            total_count = result1.get("total", 0)
            etfs = result1.get("etfs", [])
            
            held_codes = {r.get('etf_code', '') for r in self.results}
            new_etfs = [e for e in etfs if e['code'] not in held_codes]
            
            # ── Phase 2: xalpha 指标过滤（取前30只，排除不合格的）───────
            analyses = []
            for etf in new_etfs[:30]:
                track = etf.get('track_target', '')
                xa_code = lookup_by_index_name(track)
                
                # LLM 辅助补全缺失的 xalpha 映射
                if not xa_code:
                    xa_code = self._llm_find_xa_code(track)
                if not xa_code:
                    skipped_no_map += 1
                    continue
                
                df = fetch_index_history_xalpha(xa_code)
                if df is None or df.empty or len(df) < 20:
                    skipped_no_data += 1
                    continue
                
                # 计算指标
                df = _compute_indicators(df)
                if df is None or len(df) < 60:
                    skipped_no_data += 1
                    continue
                
                a = get_trend_status(df)
                if 'error' in a:
                    skipped_no_data += 1
                    continue
                
                latest = df.iloc[-1]
                
                # Phase 2 过滤条件：
                # - trend_diff > -8%  (排除深度空头)
                # - vol_ratio < 1.5   (排除放量异常)
                trend_diff = latest.get('trend_diff_pct', -99)
                vol_ratio = latest.get('vol_ratio', 1)
                
                if trend_diff < -8:
                    skipped_filtered += 1
                    continue
                if vol_ratio > 1.5 and latest.get('price_change', 0) < 0:
                    skipped_filtered += 1
                    continue
                
                score = comprehensive_score(df)
                a.update(score)
                a['code'] = etf['code']
                a['name'] = etf['name']
                a['etf_type'] = etf.get('type', '')
                a['price'] = etf.get('price', 0)
                a['premium'] = etf.get('premium', 0)
                a['scale'] = etf.get('scale', 0)
                a['kdj_j'] = a.get('kdj_j', etf.get('kdj_value', 0))
                a['trend_diff_pct'] = trend_diff
                a['track_target'] = track
                analyses.append(a)
            
            # ── Phase 3: 分级推荐 ─────────────────────────────────────────
            # 推荐级：BUY或HOLD_BULL 且 reversal_score ≥ 10
            buy_candidates = [a for a in analyses if a.get('signal') in ('BUY', 'HOLD_BULL') 
                            and a.get('reversal_score', 0) >= 10]
            buy_candidates.sort(key=lambda x: x.get('total_score', 0), reverse=True)
            
            # 关注级：HOLD_NEUTRAL 且 reversal_score ≥ 8
            watch_candidates = [a for a in analyses if a.get('signal') in ('HOLD_NEUTRAL', 'HOLD_BULL')
                              and a.get('reversal_score', 0) >= 8]
            watch_candidates.sort(key=lambda x: x.get('reversal_score', 0), reverse=True)
            
            # 观察级：HOLD_BEAR 但有反转信号（reversal_score ≥ 15)
            observe_candidates = [a for a in analyses if a.get('signal') == 'HOLD_BEAR'
                                and a.get('reversal_score', 0) >= 15]
            observe_candidates.sort(key=lambda x: x.get('reversal_score', 0), reverse=True)
            
            # ── 统计 ──────────────────────────────────────────────────────
            signal_count = {}
            for a in analyses:
                s = a.get('signal', '?')
                signal_count[s] = signal_count.get(s, 0) + 1
            
            # ── 构建XML ───────────────────────────────────────────────────
            section_parts.append(f'<h1>四、选股推荐</h1>')
            section_parts.append(f'<p>筛选条件：KDJ&lt;0, 规模&gt;5000万, trend_diff&gt;-8%, 排除放量下跌</p>')
            stats_text = f'<p>初筛：<b>{total_count}</b> 只 → 新建仓候选：<b>{len(new_etfs)}</b> 只 → 指标过滤后：<b>{len(analyses)}</b> 只'
            if skipped_no_map:
                stats_text += f'（{skipped_no_map}只无xalpha映射'
                stats_text += f', {skipped_no_data}只数据不足'
                stats_text += f', {skipped_filtered}只被过滤）'
            stats_text += '</p>'
            section_parts.append(stats_text)
            
            # 信号分布
            section_parts.append('<h2>信号分布（过滤后）</h2>')
            section_parts.append('<table><thead><tr><th>信号</th><th>数量</th></tr></thead><tbody>')
            for s, label in [('BUY','🟢金叉买入'), ('HOLD_BULL','🟡多头持有'), 
                            ('HOLD_NEUTRAL','⚪中性'), ('HOLD_BEAR','🔴空头')]:
                cnt = signal_count.get(s, 0)
                if cnt > 0:
                    section_parts.append(f'<tr><td>{label}</td><td>{cnt} 只</td></tr>')
            section_parts.append('</tbody></table>')
            
            # 买入推荐
            if buy_candidates:
                section_parts.append('<h2>🟢 推荐关注（买入/多头 + 反转信号强）</h2>')
                section_parts.append('<table><thead><tr><th>代码</th><th>名称</th><th>类型</th><th>信号</th><th>反转</th><th>评估</th></tr></thead><tbody>')
                for b in buy_candidates[:5]:
                    section_parts.append(
                        f'<tr><td>{b["code"]}</td><td>{self._escape(b["name"])}</td>'
                        f'<td>{b.get("etf_type","")}</td><td>{b.get("signal","")}</td>'
                        f'<td>{b.get("reversal_score",0):.0f}</td><td>{self._escape(b.get("summary","")[:30])}</td></tr>')
                section_parts.append('</tbody></table>')
            
            if watch_candidates:
                section_parts.append('<h2>🟡 观察列表（中性/偏多 + 有反转迹象）</h2>')
                section_parts.append('<table><thead><tr><th>代码</th><th>名称</th><th>类型</th><th>信号</th><th>反转</th><th>评估</th></tr></thead><tbody>')
                for w in watch_candidates[:5]:
                    section_parts.append(
                        f'<tr><td>{w["code"]}</td><td>{self._escape(w["name"])}</td>'
                        f'<td>{w.get("etf_type","")}</td><td>{w.get("signal","")}</td>'
                        f'<td>{w.get("reversal_score",0):.0f}</td><td>{self._escape(w.get("summary","")[:30])}</td></tr>')
                section_parts.append('</tbody></table>')
            
            if observe_candidates:
                section_parts.append('<h2>🔴 底部关注（空头但有强反转信号）</h2>')
                section_parts.append('<table><thead><tr><th>代码</th><th>名称</th><th>类型</th><th>反转</th><th>评估</th></tr></thead><tbody>')
                for o in observe_candidates[:5]:
                    section_parts.append(
                        f'<tr><td>{o["code"]}</td><td>{self._escape(o["name"])}</td>'
                        f'<td>{o.get("etf_type","")}</td><td>{o.get("reversal_score",0):.0f}</td>'
                        f'<td>{self._escape(o.get("summary","")[:35])}</td></tr>')
                section_parts.append('</tbody></table>')
            
            # 全部过滤后明细（简要）
            if analyses:
                section_parts.append('<h2>📊 全部候选明细（过滤后）</h2>')
                section_parts.append('<table><thead><tr><th>代码</th><th>名称</th><th>类型</th><th>信号</th><th>趋势</th><th>反转</th><th>评估</th></tr></thead><tbody>')
                sorted_analyses = sorted(analyses, key=lambda x: x.get('total_score', 0), reverse=True)
                for a in sorted_analyses:
                    sig = a.get('signal', '')
                    sig_emoji = {'BUY': '🟢', 'HOLD_BULL': '🟡', 'HOLD_NEUTRAL': '⚪', 'HOLD_BEAR': '🔴'}.get(sig, '⚪')
                    section_parts.append(
                        f'<tr><td>{a["code"]}</td><td>{self._escape(a["name"])}</td>'
                        f'<td>{a.get("etf_type","")}</td><td>{sig_emoji} {sig}</td>'
                        f'<td>{a.get("trend_diff_pct",0):+.1f}%</td><td>{a.get("reversal_score",0):.0f}</td>'
                        f'<td>{self._escape(a.get("summary","")[:30])}</td></tr>')
                section_parts.append('</tbody></table>')
            
            # 无推荐时的提示
            if not buy_candidates and not watch_candidates and not observe_candidates:
                section_parts.append('<p>⚠️ 当前全市场空头，暂无符合条件的推荐标的。建议等待趋势反转信号。</p>')
            
            result = "\n".join(section_parts)
            print(f"  ✅ 选股分析完成: {len(analyses)} 只候选")
            
        except Exception as e:
            print(f"  ⚠ 选股模块运行失败: {e}")
            result = f'<p>⚠ 选股模块运行异常: {self._escape(str(e))}</p>'
        
        self._selection_cache = result
        return result

    def _generate_history_section(self) -> str:
        """生成历史对比章节（本周vs上周信号变化）。"""
        try:
            from market_monitor.portfolio_db import get_db
            db = get_db()
            changes = db.get_signal_changes(self.report_date)
            
            if not changes:
                return ""
            
            lines = ["", "<h1>三.2、信号变化（vs上期）</h1>", "",
                     "<table>", "<thead><tr><th>ETF</th><th>上期信号</th><th>本期信号</th><th>评分变化</th></tr></thead>",
                     "<tbody>"]
            
            for c in changes:
                prev = c['prev_signal']
                curr = c['curr_signal']
                direction = "📈" if c['score_change'] > 0 else "📉" if c['score_change'] < 0 else "➖"
                lines.append(
                    f"<tr><td>{self._escape(c['etf_name'])}</td>"
                    f"<td>{prev}</td><td><b>{curr}</b></td>"
                    f"<td>{direction} {c['score_change']:+.0f}</td></tr>"
                )
            
            lines.append("</tbody></table>")
            return "\n".join(lines)
        except Exception:
            return ""

    def _generate_portfolio_analysis_section(self) -> str:
        """生成组合分析章节（板块集中度+权重分布）。"""
        try:
            from market_monitor.analysis.portfolio_analyzer import PortfolioAnalyzer
            analyzer = PortfolioAnalyzer(self.results)
            summary = analyzer.summary()
            
            lines = ["", "<h1>三.3、组合分析</h1>"]
            
            # 板块集中度
            sector = summary.get("sector_concentration", {})
            if sector:
                lines.append("<h2>板块集中度</h2>")
                lines.append("<table><thead><tr><th>板块</th><th>数量</th><th>权重</th></tr></thead><tbody>")
                for name, info in sector.items():
                    lines.append(f"<tr><td>{name}</td><td>{info['count']}只</td><td>{info['weight']:.1f}%</td></tr>")
                lines.append("</tbody></table>")
            
            # 市场权重分布
            wd = summary.get("weight_distribution", {})
            if wd:
                lines.append("<h2>市场权重分布</h2>")
                lines.append("<table><thead><tr><th>市场</th><th>占比</th></tr></thead><tbody>")
                for market, pct in wd.items():
                    lines.append(f"<tr><td>{market}</td><td>{pct}%</td></tr>")
                lines.append("</tbody></table>")
            
            return "\n".join(lines)
        except Exception:
            return ""

    def _generate_tracking_section(self) -> str:
        """生成选股追踪统计章节。"""
        try:
            from market_monitor.report.selection_tracker import SelectionTracker
            tracker = SelectionTracker()
            stats = tracker.get_tracking_stats()
            
            if stats.get("total_checked", 0) == 0:
                return ""
            
            lines = ["", "<h1>七、选股追踪统计</h1>", "",
                     "<table><thead><tr><th>指标</th><th>数值</th></tr></thead><tbody>",
                     f"<tr><td>累计检查</td><td>{stats['total_checked']} 条</td></tr>",
                     f"<tr><td>命中率</td><td>{stats['hit_rate']:.0f}% ({stats['hits']}/{stats['total_checked']})</td></tr>",
                     f"<tr><td>平均7日收益</td><td>{stats['avg_return_7d']:+.2f}%</td></tr>",
                     "</tbody></table>"]
            return "\n".join(lines)
        except Exception:
            return ""

