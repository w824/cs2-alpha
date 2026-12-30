"""V2.0 M2 测试：自适应结构止损分化、双净盈亏比与轻量 BinSeg 结构变点检测。"""

from __future__ import annotations

import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from cs2_alpha.data.db import BASE_DIR, Database
from cs2_alpha.data.steamdt_client import SteamDTClient
from cs2_alpha.strategy import signal_engine
from cs2_alpha.strategy.changepoints import detect_market_changepoints

SEED_DB_PATH = BASE_DIR / "data" / "cs2_alpha.db"


def _make_points(
    closes: List[float],
    *,
    start_ts: int = 1790000000,
    spread_ratio: float = 0.015,
) -> List[Dict[str, Any]]:
    pts: List[Dict[str, Any]] = []
    for idx, c in enumerate(closes):
        o = closes[idx - 1] if idx > 0 else c
        hi = round(max(o, c) * (1.0 + spread_ratio), 4)
        lo = round(min(o, c) * (1.0 - spread_ratio), 4)
        pts.append(
            {
                "timestamp": start_ts + idx * 86400,
                "open": round(o, 4),
                "close": round(c, 4),
                "high": hi,
                "low": lo,
            }
        )
    return pts


def _make_platforms(price: float) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "1001",
            "sellPrice": round(price, 2),
            "sellCount": 260,
            "biddingPrice": round(price * 0.98, 2),
            "biddingCount": 48,
            "updateTime": 1798478000,
        },
        {
            "platform": "BUFF",
            "platformItemId": "1002",
            "sellPrice": round(price * 1.01, 2),
            "sellCount": 140,
            "biddingPrice": round(price * 0.97, 2),
            "biddingCount": 22,
            "updateTime": 1798478000,
        },
        {
            "platform": "C5",
            "platformItemId": "1003",
            "sellPrice": round(price * 1.02, 2),
            "sellCount": 80,
            "biddingPrice": round(price * 1.20, 2),
            "biddingCount": 10,
            "updateTime": 1798478000,
        },
    ]


class TestV2Strategy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.env_patch = mock.patch.dict(os.environ, {"STEAMDT_API_KEY": ""}, clear=False)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmp.cleanup()

    def _seed_broad(self, db: Database, closes: List[float]) -> None:
        pts = _make_points(closes, start_ts=1795000000, spread_ratio=0.006)
        now_val = closes[-1]
        prev_val = closes[-2] if len(closes) >= 2 else now_val
        last_ts = pts[-1]["timestamp"]
        db.save_broad(
            "index",
            {
                "broadMarketIndex": round(now_val, 2),
                "updateTime": last_ts,
                "diffYesterday": round(now_val - prev_val, 2),
                "diffYesterdayRatio": round((now_val - prev_val) / prev_val * 100.0, 2),
                "historyMarketIndexList": [
                    [last_ts - 7200, round(now_val * 0.997, 2)],
                    [last_ts - 3600, round(now_val * 0.995, 2)],
                    [last_ts, round(now_val, 2)],
                ],
            },
        )
        db.save_broad("kline_day", {"granularity": "day", "points": pts, "summary": {}})

    def test_seed_db_11_items_differentiated_stop_loss(self) -> None:
        db = Database(self.tmp_dir / "seed_1228.db")
        try:
            SteamDTClient(db, env_path=self.tmp_dir / ".env").seed_local_bundles()
            res = signal_engine.analyze_market_snapshot(db, horizon="swing", fee_rate=0.02, now_ts=1798485200)
            watchlist = res["watchlist"]
            self.assertEqual(len(watchlist), 11)

            sl_nets: List[float] = []
            for item in watchlist:
                self.assertFalse(item["data_insufficient"], f"{item['market_hash_name']} 不应数据不足")
                lv = item["levels"]
                self.assertIsNotNone(lv["buy_low"])
                self.assertIsNotNone(lv["stop_loss"])
                self.assertLess(lv["stop_loss"], lv["buy_low"], f"{item['label_cn']} 止损应严格低于低吸下轨")
                self.assertIsNotNone(lv["net_rr_ratio"])
                self.assertIsNotNone(lv["spot_net_rr_ratio"])
                self.assertIn("changepoints", item)
                sl_nets.append(float(lv["stop_loss_net_pct"]))

            # 验证不再一刀切 -13.3%，11 款种子饰品止损率呈现显著合理分化
            distinct_sl = {round(x, 1) for x in sl_nets}
            self.assertGreaterEqual(len(distinct_sl), 4, f"止损净跌幅分化不足: {sl_nets}")
            self.assertGreater(max(sl_nets) - min(sl_nets), 1.0, f"止损区间宽度过窄: {sl_nets}")
        finally:
            db.close()

    def test_low_vs_high_volatility_stop_loss_and_horizon_monotonicity(self) -> None:
        db = Database(self.tmp_dir / "vol_diff.db")
        try:
            self._seed_broad(db, [700.0 + i * 1.2 for i in range(25)])

            # 低波动稳步序列（日内振幅极小、日涨跌平稳）
            low_vol_closes = [100.0 + (i % 4) * 0.4 for i in range(75)]
            low_vol_pts = _make_points(low_vol_closes, spread_ratio=0.008)

            # 高波动宽幅震荡序列（日内与日间剧烈波动）
            high_vol_closes = [
                100.0 + (8.5 if i % 2 == 0 else -7.5) + (i % 5) * 1.2
                for i in range(75)
            ]
            high_vol_pts = _make_points(high_vol_closes, spread_ratio=0.045)

            db.upsert_watchlist_item(
                pool="watch", group_name="测试", label_cn="低波动标的", market_hash_name="Item | LowVol (Factory New)"
            )
            db.save_kline("Item | LowVol (Factory New)", "YOUPIN", "day", low_vol_pts)
            db.save_price_snapshot("Item | LowVol (Factory New)", _make_platforms(low_vol_closes[-1]))

            db.upsert_watchlist_item(
                pool="watch", group_name="测试", label_cn="高波动标的", market_hash_name="Item | HighVol (Factory New)"
            )
            db.save_kline("Item | HighVol (Factory New)", "YOUPIN", "day", high_vol_pts)
            db.save_price_snapshot("Item | HighVol (Factory New)", _make_platforms(high_vol_closes[-1]))

            res_short = signal_engine.analyze_market_snapshot(db, horizon="short", fee_rate=0.02)
            res_swing = signal_engine.analyze_market_snapshot(db, horizon="swing", fee_rate=0.02)
            res_mid = signal_engine.analyze_market_snapshot(db, horizon="mid", fee_rate=0.02)

            def _by_mhn(res: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
                return {w["market_hash_name"]: w for w in res["watchlist"]}

            m_short = _by_mhn(res_short)
            m_swing = _by_mhn(res_swing)
            m_mid = _by_mhn(res_mid)

            # 低波动止损率比高波动更紧凑（stop_loss_net_pct 更接近 0）
            lv_low = m_swing["Item | LowVol (Factory New)"]["levels"]
            lv_high = m_swing["Item | HighVol (Factory New)"]["levels"]
            self.assertGreater(
                lv_low["stop_loss_net_pct"],
                lv_high["stop_loss_net_pct"],
                f"低波动止损 {lv_low['stop_loss_net_pct']}% 应比高波动 {lv_high['stop_loss_net_pct']}% 更紧凑",
            )

            # 周期单调性：stop_loss(short) >= stop_loss(swing) >= stop_loss(mid) 且均严格低于 buy_low
            for mhn in ("Item | LowVol (Factory New)", "Item | HighVol (Factory New)"):
                sl_s = m_short[mhn]["levels"]["stop_loss"]
                sl_w = m_swing[mhn]["levels"]["stop_loss"]
                sl_m = m_mid[mhn]["levels"]["stop_loss"]
                self.assertGreaterEqual(sl_s, sl_w)
                self.assertGreaterEqual(sl_w, sl_m)
                self.assertLess(sl_s, m_short[mhn]["levels"]["buy_low"])
                self.assertLess(sl_w, m_swing[mhn]["levels"]["buy_low"])
                self.assertLess(sl_m, m_mid[mhn]["levels"]["buy_low"])
        finally:
            db.close()

    def test_net_rr_ratio_and_spot_net_rr_ratio_boundaries(self) -> None:
        ma_info = {"latest": {"ma10": 100.0, "ma20": 98.0, "ma60": 92.0, "bias_ma20_pct": 2.0}}
        boll_info = {"latest": {"mid": 98.0, "upper": 106.0}}
        atr_info = {"atr": 4.0, "atr_pct": 4.0}
        pivots = {
            "s20": {"low": 94.0, "high": 105.0},
            "s30": {"low": 92.0, "high": 106.0},
            "s60": {"low": 88.0, "high": 112.0},
            "fib_1y": {"fib_236": 110.0, "fib_382": 120.0, "fib_500": 130.0},
        }
        profile = signal_engine.HORIZON_PROFILES["swing"]

        # 1) 正常行情：精确校验 net_rr_ratio 与 spot_net_rr_ratio 公式
        lv_norm = signal_engine._compute_levels(
            current_price=102.0,
            ma_info=ma_info,
            boll_info=boll_info,
            rsi_val=55.0,
            atr_info=atr_info,
            pivots=pivots,
            youpin_bid=99.0,
            profile=profile,
            fee_rate=0.02,
        )
        expected_entry_rr = round(lv_norm["t1_net_pct"] / max(abs(lv_norm["stop_loss_net_pct"]), 0.5), 2)
        expected_spot_rr = round(
            lv_norm["t1_from_spot_net_pct"] / max(abs(lv_norm["stop_loss_from_spot_net_pct"]), 0.5), 2
        )
        self.assertEqual(lv_norm["net_rr_ratio"], expected_entry_rr)
        self.assertEqual(lv_norm["spot_net_rr_ratio"], expected_spot_rr)

        # 2) 现价严重暴涨透支 T1（overheated 将 buy_high 压回 ma10=100 附近，现价=150 远高于 T1）
        lv_overextended = signal_engine._compute_levels(
            current_price=150.0,
            ma_info={"latest": {"ma10": 100.0, "ma20": 95.0, "ma60": 85.0, "bias_ma20_pct": 57.9}},
            boll_info={"latest": {"mid": 95.0, "upper": 120.0}},
            rsi_val=82.0,
            atr_info={"atr": 5.0, "atr_pct": 3.33},
            pivots=pivots,
            youpin_bid=145.0,
            profile=profile,
            fee_rate=0.02,
        )
        self.assertLess(lv_overextended["t1_from_spot_net_pct"], 0.0)
        self.assertLess(lv_overextended["spot_net_rr_ratio"], 0.0)

        # 3) 防除零边界：极端微幅序列若 stop_loss_from_spot_net_pct 接近 0，分母保底 0.5 绝不 ZeroDivisionError
        lv_tiny = signal_engine._compute_levels(
            current_price=0.02,
            ma_info={"latest": {"ma10": 0.02, "ma20": 0.02, "ma60": 0.02, "bias_ma20_pct": 0.0}},
            boll_info={"latest": {"mid": 0.02, "upper": 0.03}},
            rsi_val=50.0,
            atr_info={"atr": 0.001, "atr_pct": 5.0},
            pivots={"s20": {}, "s30": {}, "s60": {}, "fib_1y": {}},
            youpin_bid=0.02,
            profile=profile,
            fee_rate=0.02,
        )
        self.assertTrue(math.isfinite(lv_tiny["net_rr_ratio"]))
        self.assertTrue(math.isfinite(lv_tiny["spot_net_rr_ratio"]))

    def test_detect_market_changepoints_short_flat_and_four_phases(self) -> None:
        # 1) 短序列（<20）安全降级
        self.assertFalse(detect_market_changepoints([])["available"])
        short_res = detect_market_changepoints(_make_points([100.0 + i for i in range(19)]))
        self.assertFalse(short_res["available"])
        self.assertEqual(short_res["changepoint_indices"], [])
        self.assertEqual(short_res["changepoint_timestamps"], [])
        self.assertEqual(short_res["segments"], [])
        self.assertIsNone(short_res["current_phase"])

        # 2) 全平零方差序列：零 NaN、单段 横盘吸筹
        flat_res = detect_market_changepoints(_make_points([100.0] * 50, spread_ratio=0.0))
        self.assertTrue(flat_res["available"])
        self.assertEqual(flat_res["changepoint_indices"], [])
        self.assertEqual(flat_res["changepoint_timestamps"], [])
        self.assertEqual(len(flat_res["segments"]), 1)
        self.assertEqual(flat_res["segments"][0]["phase"], "横盘吸筹")
        self.assertEqual(flat_res["segments"][0]["cum_ret_pct"], 0.0)
        self.assertEqual(flat_res["segments"][0]["volatility_pct"], 0.0)
        self.assertEqual(flat_res["current_phase"]["phase"], "横盘吸筹")
        self.assertFalse(math.isnan(flat_res["current_phase"]["cum_ret_pct"]))

        # 3) 合成四阶段典型走势（100 根：横盘吸筹 -> 主升拉盘 -> 回调洗盘 -> 震荡整理/横盘）
        phase1 = [100.0 + (i % 3) * 0.25 for i in range(25)]  # 100 -> 100.25
        phase2 = [101.0 + i * 2.2 for i in range(25)]         # 101 -> 153.8 (+52%)
        phase3 = [152.0 - i * 1.8 for i in range(25)]         # 152 -> 108.8 (-28%)
        phase4 = [110.0 + (6.0 if i % 2 == 0 else -6.0) for i in range(25)]  # 宽幅震荡整理
        four_phase_pts = _make_points(phase1 + phase2 + phase3 + phase4, spread_ratio=0.02)

        cp_res = detect_market_changepoints(four_phase_pts)
        self.assertTrue(cp_res["available"])
        self.assertGreaterEqual(len(cp_res["changepoint_indices"]), 2)
        self.assertLessEqual(len(cp_res["changepoint_indices"]), 4)
        self.assertEqual(len(cp_res["changepoint_timestamps"]), len(cp_res["changepoint_indices"]))
        self.assertEqual(len(cp_res["segments"]), len(cp_res["changepoint_indices"]) + 1)

        phases_found = {seg["phase"] for seg in cp_res["segments"]}
        self.assertIn("主升拉盘", phases_found)
        self.assertIn("回调洗盘", phases_found)
        self.assertTrue(phases_found & {"横盘吸筹", "震荡整理"})

        # 4) 注入主流程与 _build_debate 多空辩论
        db = Database(self.tmp_dir / "cp_engine.db")
        try:
            self._seed_broad(db, [720.0 + i for i in range(25)])
            db.upsert_watchlist_item(
                pool="watch",
                group_name="变点测试",
                label_cn="四阶段测试饰品",
                market_hash_name="Item | FourPhase (Factory New)",
            )
            db.save_kline("Item | FourPhase (Factory New)", "YOUPIN", "day", four_phase_pts)
            db.save_price_snapshot("Item | FourPhase (Factory New)", _make_platforms(phase4[-1]))
            full = signal_engine.analyze_market_snapshot(db)
            w0 = full["watchlist"][0]
            self.assertTrue(w0["changepoints"]["available"])
            self.assertIsNotNone(w0["changepoints"]["current_phase"])
        finally:
            db.close()

        # 验证 _build_debate 根据不同阶段分别注入 bull_case 与 bear_case
        base_debate_args: Dict[str, Any] = {
            "current_price": 120.0,
            "broad": {"chg_7d_pct": 0.5},
            "ma_info": {"latest": {"bias_ma20_pct": 2.0}, "alignment": "多头排列"},
            "macd_info": {"latest": {"cross_state": "金叉", "hist": 0.3}},
            "rsi_val": 55.0,
            "boll_info": {"latest": {"bandwidth_pct": 12.0, "pct_b": 55.0}},
            "pivots": {"ret_7d_pct": 2.0, "ret_30d_pct": 5.0, "pos_1y_pct": 40.0, "s60": {"drawdown_pct": -3.0}},
            "market_snap": {"youpin_sell_cnt": 240, "youpin_bid_cnt": 40, "youpin_spread_pct": 2.0, "total_cn_sell_cnt": 450},
            "levels": {
                "buy_low": 115.0,
                "buy_high": 118.0,
                "t1_price": 132.0,
                "t1_net_pct": 11.0,
                "net_rr_ratio": 1.4,
                "stop_loss": 108.0,
                "stop_loss_net_pct": -9.0,
                "fee_rate": 0.02,
                "spot_breakeven_price": 122.45,
            },
            "prob_cone": {"available": False},
            "backtest_t7": {"trades_count": 0},
            "vs_note_pct": None,
            "risk_veto": {"warnings": [], "verdict": "通过"},
        }
        d_accum = signal_engine._build_debate(
            **base_debate_args,
            changepoints={"current_phase": {"phase": "横盘吸筹", "duration_days": 18, "cum_ret_pct": 1.2}},
        )
        self.assertIn("结构变点阶段", "\n".join(d_accum["bull_case"]))
        self.assertIn("横盘吸筹", "\n".join(d_accum["bull_case"]))

        d_pullback = signal_engine._build_debate(
            **base_debate_args,
            changepoints={"current_phase": {"phase": "回调洗盘", "duration_days": 10, "cum_ret_pct": -9.5}},
        )
        self.assertIn("结构变点阶段", "\n".join(d_pullback["bear_case"]))
        self.assertIn("回调洗盘", "\n".join(d_pullback["bear_case"]))


if __name__ == "__main__":
    unittest.main()
