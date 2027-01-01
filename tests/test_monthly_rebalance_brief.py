"""月末调仓体检单单元测试（纯离线夹具，不联网）。"""

import json
import unittest
from pathlib import Path

import pandas as pd

from scripts.monthly_rebalance_brief import (
    build_monthly_brief,
    compute_csi300_5y_valuation,
    compute_monthly_ma10_status,
    load_holdings_config,
    push_monthly_brief_feishu,
    render_brief_markdown,
    render_feishu_card,
)

ROOT = Path(__file__).resolve().parents[1]


class MonthlyRebalanceBriefTest(unittest.TestCase):
    def test_compute_monthly_ma10_status_no_lookahead(self):
        dates = pd.date_range("2025-01-01", periods=400, freq="D")
        vals = [1.0 + i * 0.001 for i in range(400)]
        df = pd.DataFrame({"date": dates, "value": vals})
        st = compute_monthly_ma10_status(df, as_of="2025-12-31")
        self.assertTrue(st["available"])
        self.assertEqual("2025-12-31", st["date"])
        self.assertTrue(st["above_ma10m"])
        self.assertIsNotNone(st["ma10m"])

    def test_compute_csi300_5y_valuation_zone(self):
        dates = pd.date_range("2021-01-31", periods=60, freq="ME")
        # 末期 PB 处于最低区、ERP 处于最高区 → 综合贵度 <= 25%
        df = pd.DataFrame(
            {
                "date": dates,
                "pe": [15.0 - i * 0.08 for i in range(60)],
                "pb": [1.80 - i * 0.01 for i in range(60)],
                "erp": [3.0 + i * 0.06 for i in range(60)],
            }
        )
        res = compute_csi300_5y_valuation(df, None, as_of="2025-12-31")
        self.assertTrue(res["available"])
        self.assertLessEqual(res["pb_erp_5y_expensiveness"], 25.0)
        self.assertIn("低估买区", res["signal_zone"])

    def test_build_brief_respects_observation_window_and_post_observation_caps(self):
        # 使用离线脱敏夹具，避免依赖 .gitignore 中的个人持仓 config/holdings.json
        holdings = {
            "updated": "2026-12-26",
            "holdings": [
                {"code": "562500", "name": "机器人ETF华夏", "weight_pct": 0.22, "diluted_cost": 1.00},
                {"code": "560860", "name": "工业有色ETF万家", "weight_pct": 0.22, "diluted_cost": 1.50},
                {"code": "513180", "name": "恒生科技ETF华夏", "weight_pct": 0.20, "diluted_cost": 0.70},
                {"code": "159217", "name": "港股通创新药ETF工银", "weight_pct": 0.14, "diluted_cost": 1.30},
                {"code": "513090", "name": "香港证券ETF易方达", "weight_pct": 0.09, "diluted_cost": 2.10},
                {"code": "159915", "name": "创业板ETF易方达", "weight_pct": 0.08, "diluted_cost": 2.25},
            ],
        }
        target = json.loads((ROOT / "config" / "target_portfolio.json").read_text(encoding="utf-8"))
        pos_cfg = json.loads((ROOT / "config" / "position_config.json").read_text(encoding="utf-8"))

        market = {
            "etf_trends": {
                "562500": {"available": True, "date": "2026-12-25", "price": 0.898, "ma10m": 0.966, "dist_ma10m_pct": -7.0, "above_ma10m": False},
                "560860": {"available": True, "date": "2026-12-25", "price": 1.150, "ma10m": 1.489, "dist_ma10m_pct": -22.8, "above_ma10m": False},
                "513180": {"available": True, "date": "2026-12-25", "price": 0.450, "ma10m": 0.552, "dist_ma10m_pct": -18.4, "above_ma10m": False},
                "159217": {"available": True, "date": "2026-12-25", "price": 1.092, "ma10m": 1.136, "dist_ma10m_pct": -3.9, "above_ma10m": False},
                "513090": {"available": True, "date": "2026-12-25", "price": 1.510, "ma10m": 1.719, "dist_ma10m_pct": -12.2, "above_ma10m": False},
                "159915": {"available": True, "date": "2026-12-25", "price": 2.206, "ma10m": 3.246, "dist_ma10m_pct": -32.0, "above_ma10m": False},
                "510300": {"available": True, "date": "2026-12-25", "price": 3.978},
                "512890": {"available": True, "date": "2026-12-25", "price": 1.250},
                "511360": {"available": True, "date": "2026-12-25", "price": 114.331},
            },
            "csi300_val": {"available": True, "pe": 13.10, "pb": 1.36, "erp_pct": 6.05, "pb_erp_5y_expensiveness": 37.5, "signal_zone": "中性观望带(25%~75%)"},
            "h20269_val": {"available": True, "date": "2026-12-25", "pe2": 7.59, "dy2": 4.96},
            "macro": {"dfii10": 2.86, "dfii10_date": "2026-12-22", "dxy": 106.12, "dxy_date": "2026-12-26"},
        }

        # 1. 观察期内：静默 0 交易
        b_obs = build_monthly_brief(holdings, target, pos_cfg, market, as_of="2026-12-31")
        self.assertTrue(b_obs["in_observation_window"])
        self.assertIn("观察期静默", b_obs["actions_max_2"][0])
        self.assertTrue(any("严禁对任何高弹性仓位" in x for x in b_obs["forbid_list"]))
        md = render_brief_markdown(b_obs)
        self.assertIn("月末调仓体检单", md)
        self.assertIn("PE2=`7.59`", md)

        # 2. 观察期结束后：最多给出 2 笔优先无痛切仓建议（清 159915 + 压 562500）
        b_post = build_monthly_brief(holdings, target, pos_cfg, market, as_of="2027-02-01")
        self.assertFalse(b_post["in_observation_window"])
        self.assertLessEqual(len(b_post["actions_max_2"]), 2)
        self.assertTrue(any("159915" in a for a in b_post["actions_max_2"]))

        # 3. 飞书卡片格式：原生 table 表格 + 浮亏自然文案 + 红利低波区间与门槛 + dry_run 零联网
        card = render_feishu_card(b_obs)
        self.assertEqual("interactive", card["msg_type"])
        self.assertEqual("orange", card["card"]["header"]["template"])
        elements = card["card"]["elements"]
        tables = [el for el in elements if el.get("tag") == "table"]
        self.assertEqual(3, len(tables))  # 三轨偏离表 + 持仓 10M 表 + 宽基买点表
        serialized = json.dumps(card, ensure_ascii=False)
        self.assertNotIn("|---|", serialized)
        self.assertNotIn("浮盈 -", serialized)
        self.assertIn("浮亏 10.2%", serialized)
        self.assertIn("PE2=7.59", serialized)
        self.assertIn("偏高观望带", serialized)
        self.assertIn("562500", serialized)
        self.assertIn("港股压制锚", serialized)
        push_res = push_monthly_brief_feishu(b_obs, dry_run=True)
        self.assertTrue(push_res["dry_run"])
        self.assertFalse(push_res["sent"])

    def test_holdings_fallback_and_cloud_workflow_schedule(self):
        # 无本地文件但提供 HOLDINGS_JSON Secret
        cfg, src = load_holdings_config(
            Path("/nonexistent/holdings.json"),
            env_json='{"updated":"2026-12-27","holdings":[{"code":"510300","weight_pct":0.3}]}',
        )
        self.assertEqual("env_secret", src)
        self.assertEqual(1, len(cfg["holdings"]))

        # 本地文件与 Secret 均缺失：优雅降级为云端脱敏模式
        cfg_empty, src_empty = load_holdings_config(Path("/nonexistent/holdings.json"), env_json="")
        self.assertEqual("unavailable", src_empty)
        self.assertEqual([], cfg_empty["holdings"])

        target = json.loads((ROOT / "config" / "target_portfolio.json").read_text(encoding="utf-8"))
        pos_cfg = json.loads((ROOT / "config" / "position_config.json").read_text(encoding="utf-8"))
        market = {
            "etf_trends": {"510300": {"price": 3.978}, "512890": {"price": 1.250}, "511360": {"price": 114.331}},
            "csi300_val": {"available": True, "pe": 13.1, "pb": 1.36, "erp_pct": 6.08, "pb_erp_5y_expensiveness": 37.5, "signal_zone": "中性观望带"},
            "h20269_val": {"available": True, "date": "2026-12-25", "pe2": 7.59, "dy2": 4.96},
            "macro": {"dfii10": 2.86, "dfii10_date": "2026-12-22", "dxy": 106.12, "dxy_date": "2026-12-26"},
        }
        b_cloud = build_monthly_brief(cfg_empty, target, pos_cfg, market, as_of="2026-12-28")
        self.assertFalse(b_cloud["holdings_available"])
        card_cloud = render_feishu_card(b_cloud)
        self.assertEqual("blue", card_cloud["card"]["header"]["template"])
        self.assertIn("HOLDINGS_JSON", json.dumps(card_cloud, ensure_ascii=False))

        # 校验每月 28 日云端定时工作流配置
        wf = (ROOT / ".github" / "workflows" / "monthly-rebalance-brief.yml").read_text(encoding="utf-8")
        self.assertIn("cron: '0 11 28 * *'", wf)
        self.assertIn("FEISHU_WEBHOOK: ${{ secrets.FEISHU_WEBHOOK }}", wf)
        self.assertIn("HOLDINGS_JSON: ${{ secrets.HOLDINGS_JSON }}", wf)
        self.assertIn("--push-feishu", wf)


if __name__ == "__main__":
    unittest.main()
