"""QDII 可买清单筛选的离线单元测试。

只覆盖不依赖网络的纯逻辑：IOPV 估算、影子验证日志、场外额度过滤。
取数链路（东财/腾讯/新浪）由实测验证，不在单测里打网络。
"""

import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from data_access.market import qdii_screen as ds  # noqa: E402
from scripts.qdii_screen import build_offshore_frame, evaluate  # noqa: E402


class EstimateIopvTest(unittest.TestCase):
    def test_no_correction_returns_nav(self):
        self.assertAlmostEqual(ds.estimate_iopv(2.0, 0.0, 0.0), 2.0)

    def test_futures_up_lowers_premium(self):
        iopv = ds.estimate_iopv(2.0, 0.01, 0.0)
        self.assertAlmostEqual(iopv, 2.02)

    def test_fx_and_beta(self):
        # beta=0 时期货变动不传导，只剩汇率
        self.assertAlmostEqual(ds.estimate_iopv(1.0, 0.05, 0.01, beta=0.0), 1.01)
        self.assertAlmostEqual(ds.estimate_iopv(1.0, 0.02, 0.01, beta=0.5), 1.01 * 1.01)

    def test_cny_depreciation_raises_iopv(self):
        self.assertGreater(ds.estimate_iopv(1.0, 0.0, 0.005), 1.0)


class ShadowLogTest(unittest.TestCase):
    def _row(self, **override):
        row = {
            "run_date": "2026-12-11", "code": "513500", "index": "SPX",
            "price": 2.528, "nav_ref_date": "2026-12-10", "nav_ref": 2.2338,
            "fut_ret": 0.0048, "fx_ret": 0.0004, "iopv_est": 2.2455,
            "static_premium": 13.17, "iopv_premium": 12.58,
        }
        row.update(override)
        return row

    def test_append_and_dedupe(self):
        path = Path(tempfile.mkdtemp()) / "shadow.csv"
        ds.append_shadow_log(path, [self._row()])
        ds.append_shadow_log(path, [self._row(price=2.6)])
        frame = pd.read_csv(path)
        self.assertEqual(len(frame), 1)
        self.assertAlmostEqual(frame.iloc[0]["price"], 2.6)

    def test_reconcile_skips_same_nav_date(self):
        path = Path(tempfile.mkdtemp()) / "shadow.csv"
        ds.append_shadow_log(path, [self._row()])
        frame = ds.reconcile_shadow(
            path, {"513500": {"nav_date": "2026-12-10", "nav": 2.2338}}
        )
        self.assertTrue(pd.isna(frame.iloc[0]["actual_nav"]))

    def test_reconcile_fills_error_when_nav_newer(self):
        path = Path(tempfile.mkdtemp()) / "shadow.csv"
        ds.append_shadow_log(path, [self._row()])
        frame = ds.reconcile_shadow(
            path, {"513500": {"nav_date": "2026-12-11", "nav": 2.25}}
        )
        row = frame.iloc[0]
        self.assertAlmostEqual(row["actual_nav"], 2.25)
        self.assertAlmostEqual(row["iopv_error_pct"], round((2.2455 / 2.25 - 1) * 100, 4))

    def test_reconcile_picks_exact_next_nav_after_gap(self):
        """中间断跑多日后，历史序列必须精确回填紧邻 nav_ref_date 的下一交易日净值。"""
        path = Path(tempfile.mkdtemp()) / "shadow.csv"
        ds.append_shadow_log(
            path,
            [self._row(run_date="2026-12-15", nav_ref_date="2026-12-14", nav_ref=1.688, iopv_est=1.7026)],
        )
        history = {
            "513500": [
                {"nav_date": "2026-12-17", "nav": 1.7402},
                {"nav_date": "2026-12-16", "nav": 1.6858},
                {"nav_date": "2026-12-15", "nav": 1.6663},
                {"nav_date": "2026-12-14", "nav": 1.6880},
            ]
        }
        frame = ds.reconcile_shadow(path, history)
        row = frame.iloc[0]
        self.assertEqual(row["actual_nav_date"], "2026-12-15")
        self.assertAlmostEqual(row["actual_nav"], 1.6663)
        self.assertAlmostEqual(row["iopv_error_pct"], round((1.7026 / 1.6663 - 1) * 100, 4))
        self.assertAlmostEqual(row["static_error_pct"], round((1.688 / 1.6663 - 1) * 100, 4))

    def test_reconcile_handles_weekend_delayed_nav(self):
        """周六运行且周五净值延迟披露时，紧邻参考日 12-17 的下一净值应匹配 12-18。"""
        path = Path(tempfile.mkdtemp()) / "shadow.csv"
        ds.append_shadow_log(
            path,
            [self._row(run_date="2026-12-19", nav_ref_date="2026-12-17", nav_ref=1.7402, iopv_est=1.7666)],
        )
        history = {
            "513500": [
                {"nav_date": "2026-12-21", "nav": 1.7770},
                {"nav_date": "2026-12-18", "nav": 1.7649},
                {"nav_date": "2026-12-17", "nav": 1.7402},
            ]
        }
        frame = ds.reconcile_shadow(path, history)
        self.assertEqual(frame.iloc[0]["actual_nav_date"], "2026-12-18")
        self.assertAlmostEqual(frame.iloc[0]["actual_nav"], 1.7649)

    def test_reconcile_refuses_skip_day_without_history(self):
        """仅传入单笔最新净值且晚于 run_date 时，不得盲目跨日回填。"""
        path = Path(tempfile.mkdtemp()) / "shadow.csv"
        ds.append_shadow_log(
            path,
            [self._row(run_date="2026-12-15", nav_ref_date="2026-12-14")],
        )
        frame = ds.reconcile_shadow(
            path, {"513500": {"nav_date": "2026-12-17", "nav": 1.7402}}
        )
        self.assertTrue(pd.isna(frame.iloc[0]["actual_nav"]))

    def test_reconcile_refuses_unknown_gap_when_ref_outside_window(self):
        """参考净值日与运行日均不在历史窗口内时，不得拿窗口最早一天充数。"""
        path = Path(tempfile.mkdtemp()) / "shadow.csv"
        ds.append_shadow_log(
            path,
            [self._row(run_date="2026-12-15", nav_ref_date="2026-12-14")],
        )
        history = {
            "513500": [
                {"nav_date": "2026-12-18", "nav": 1.7649},
                {"nav_date": "2026-12-17", "nav": 1.7402},
            ]
        }
        frame = ds.reconcile_shadow(path, history)
        self.assertTrue(pd.isna(frame.iloc[0]["actual_nav"]))

    def test_reconcile_force_repairs_mismatched_row(self):
        """force_reconcile=True 时应修正历史跨日错配的回填记录。"""
        path = Path(tempfile.mkdtemp()) / "shadow.csv"
        ds.append_shadow_log(
            path,
            [
                self._row(
                    run_date="2026-12-15",
                    nav_ref_date="2026-12-14",
                    nav_ref=1.688,
                    iopv_est=1.7026,
                    actual_nav_date="2026-12-17",
                    actual_nav=1.7402,
                    iopv_error_pct=-2.1607,
                    static_error_pct=-2.9997,
                )
            ],
        )
        history = {
            "513500": [
                {"nav_date": "2026-12-17", "nav": 1.7402},
                {"nav_date": "2026-12-15", "nav": 1.6663},
                {"nav_date": "2026-12-14", "nav": 1.6880},
            ]
        }
        frame = ds.reconcile_shadow(path, history, force_reconcile=True)
        self.assertEqual(frame.iloc[0]["actual_nav_date"], "2026-12-15")
        self.assertAlmostEqual(frame.iloc[0]["actual_nav"], 1.6663)


class OffshoreFilterTest(unittest.TestCase):
    def setUp(self):
        self.config = {
            "thresholds": {"max_premium_pct": 5.0, "min_daily_limit_cny": 1000.0},
            "offshore": [
                {"code": "000001", "name": "开放且额度够", "index": "SPX"},
                {"code": "000002", "name": "开放但额度不够", "index": "SPX"},
                {"code": "000003", "name": "暂停但残留额度", "index": "NDX"},
                {"code": "000004", "name": "限大额够", "index": "NDX"},
            ],
        }
        self.status = pd.DataFrame(
            [
                {"code": "000001", "name": "a", "fund_type": "t", "apply_status": "开放申购",
                 "redeem_status": "开放赎回", "daily_limit": 1e10, "min_amount": 10.0,
                 "nav_report_date": "12-11"},
                {"code": "000002", "name": "b", "fund_type": "t", "apply_status": "开放申购",
                 "redeem_status": "开放赎回", "daily_limit": 100.0, "min_amount": 10.0,
                 "nav_report_date": "12-11"},
                {"code": "000003", "name": "c", "fund_type": "t", "apply_status": "暂停申购",
                 "redeem_status": "开放赎回", "daily_limit": 5000.0, "min_amount": 10.0,
                 "nav_report_date": "12-11"},
                {"code": "000004", "name": "d", "fund_type": "t", "apply_status": "限大额",
                 "redeem_status": "开放赎回", "daily_limit": 2000.0, "min_amount": 10.0,
                 "nav_report_date": "12-11"},
            ]
        )

    def test_suspended_limit_is_zeroed(self):
        frame = build_offshore_frame(self.config, self.status)
        suspended = frame.loc[frame["code"] == "000003"].iloc[0]
        self.assertEqual(suspended["effective_limit"], 0.0)

    def test_ranking_puts_suspended_last(self):
        frame = build_offshore_frame(self.config, self.status)
        self.assertEqual(frame.iloc[-1]["code"], "000003")

    def test_hit_requires_open_and_limit(self):
        frame = build_offshore_frame(self.config, self.status)
        result = evaluate(self.config, pd.DataFrame(), frame)
        hits = set(result["offshore_hit"]["code"])
        self.assertEqual(hits, {"000001"})
        # 限大额即使额度够也不算「开放申购」
        self.assertNotIn("000004", hits)


if __name__ == "__main__":
    unittest.main()
