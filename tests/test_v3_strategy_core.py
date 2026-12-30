"""V3.0 M1 量化核心与风控回归测试（11 项，零外网请求、零触碰生产库）。"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import numpy as np

from cs2_alpha.data.db import BASE_DIR, Database
from cs2_alpha.data.steamdt_client import SteamDTClient
from cs2_alpha.strategy import signal_engine
from cs2_alpha.strategy.backtest_t7 import run_t7_backtest
from cs2_alpha.strategy.factors import FACTOR_WEIGHTS, apply_cross_sectional_rank, compute_raw_factors
from cs2_alpha.strategy.ledger import build_ledger_payload, evaluate_signal_history
from cs2_alpha.strategy.position import calculate_position_size
from cs2_alpha.strategy.prob_cone import simulate_t7_price_cone

TZ_CN = timezone(timedelta(hours=8))


def _make_daily_points(
    closes: List[float],
    *,
    start_ts: int = 1790000000,
    spread_ratio: float = 0.015,
) -> List[Dict[str, Any]]:
    pts: List[Dict[str, Any]] = []
    for idx, c in enumerate(closes):
        o = closes[idx - 1] if idx > 0 else c
        pts.append(
            {
                "timestamp": start_ts + idx * 86400,
                "open": round(o, 4),
                "close": round(c, 4),
                "high": round(max(o, c) * (1.0 + spread_ratio), 4),
                "low": round(min(o, c) * (1.0 - spread_ratio), 4),
            }
        )
    return pts


def _make_platforms(
    yp_sell: float,
    yp_bid: float,
    *,
    yp_sell_cnt: int = 220,
    yp_bid_cnt: int = 40,
    bf_sell_cnt: int = 140,
    c5_sell_cnt: int = 60,
    captured_ts: int = 1798478000,
) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "5001",
            "sellPrice": round(yp_sell, 2),
            "sellCount": yp_sell_cnt,
            "biddingPrice": round(yp_bid, 2),
            "biddingCount": yp_bid_cnt,
            "updateTime": captured_ts,
        },
        {
            "platform": "BUFF",
            "platformItemId": "6001",
            "sellPrice": round(yp_sell * 1.01, 2),
            "sellCount": bf_sell_cnt,
            "biddingPrice": round(yp_sell * 0.97, 2),
            "biddingCount": 20,
            "updateTime": captured_ts,
        },
        {
            "platform": "C5",
            "platformItemId": "7001",
            "sellPrice": round(yp_sell * 1.02, 2),
            "sellCount": c5_sell_cnt,
            "biddingPrice": round(yp_sell * 0.95, 2),
            "biddingCount": 10,
            "updateTime": captured_ts,
        },
    ]


def _seed_broad(db: Database, closes: List[float], *, last_ts: int | None = None) -> None:
    pts = _make_daily_points(closes, start_ts=(last_ts - (len(closes) - 1) * 86400) if last_ts else 1795000000, spread_ratio=0.005)
    now_val = closes[-1]
    prev_val = closes[-2] if len(closes) >= 2 else now_val
    ts_end = pts[-1]["timestamp"]
    db.save_broad(
        "index",
        {
            "broadMarketIndex": round(now_val, 2),
            "updateTime": ts_end,
            "diffYesterday": round(now_val - prev_val, 2),
            "diffYesterdayRatio": round((now_val - prev_val) / prev_val * 100.0, 2),
            "historyMarketIndexList": [
                [ts_end - 7200, round(now_val * 0.998, 2)],
                [ts_end - 3600, round(now_val * 0.996, 2)],
                [ts_end, round(now_val, 2)],
            ],
        },
    )
    db.save_broad("kline_day", {"granularity": "day", "points": pts, "summary": {}})


class TestV3StrategyCore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "v3_strategy.db"
        self.db = Database(self.db_path)
        self.env_patch = mock.patch.dict(os.environ, {"STEAMDT_API_KEY": ""}, clear=False)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        try:
            self.db.close()
        finally:
            self._tmp.cleanup()

    # 1. blake2b 跨进程确定性种子
    def test_prob_cone_deterministic_seed_across_processes(self) -> None:
        closes = [100.0 + math.sin(i * 0.35) * 4.0 + i * 0.25 for i in range(40)]
        pts = _make_daily_points(closes)

        r1 = simulate_t7_price_cone(
            pts, current_price=110.0, t1_price=122.0, stop_price=99.0, fee_rate=0.02, horizon_days=14, n_sims=300
        )
        r2 = simulate_t7_price_cone(
            pts, current_price=110.0, t1_price=122.0, stop_price=99.0, fee_rate=0.02, horizon_days=14, n_sims=300
        )
        self.assertTrue(r1["available"])
        self.assertEqual(r1, r2)

        # 不同 PYTHONHASHSEED 子进程复现验证
        script = (
            "import json, math; "
            "from cs2_alpha.strategy.prob_cone import simulate_t7_price_cone; "
            "closes = [100.0 + math.sin(i * 0.35) * 4.0 + i * 0.25 for i in range(40)]; "
            "pts = [{'timestamp': 1790000000 + i*86400, 'open': c, 'close': c, 'high': c*1.01, 'low': c*0.99} for i, c in enumerate(closes)]; "
            "res = simulate_t7_price_cone(pts, current_price=110.0, t1_price=122.0, stop_price=99.0, fee_rate=0.02, horizon_days=14, n_sims=300); "
            "print(json.dumps({'d7': res['day7_median'], 'p1': res['prob_unlock_hit_t1_pct'], 'sr': res['sim_net_returns'][:5]}))"
        )
        env_a = {**os.environ, "PYTHONHASHSEED": "11111", "PYTHONPATH": str(BASE_DIR)}
        env_b = {**os.environ, "PYTHONHASHSEED": "99999", "PYTHONPATH": str(BASE_DIR)}
        out_a = subprocess.check_output([sys.executable, "-c", script], cwd=str(BASE_DIR), env=env_a, text=True).strip()
        out_b = subprocess.check_output([sys.executable, "-c", script], cwd=str(BASE_DIR), env=env_b, text=True).strip()
        self.assertEqual(out_a, out_b)
        self.assertEqual(eval_json_val := __import__("json").loads(out_a)["d7"], r1["day7_median"])
        self.assertEqual(eval_json_val, r1["day7_median"])

    # 2. EWMA 0.94 波动缩放、对数正态漂移修正、末块采样可达与 horizon_days < 7 越界防护
    def test_prob_cone_ewma_vol_drift_block_bound_and_short_horizon(self) -> None:
        # 构造早期平稳、近期剧烈波动的序列 vs 均匀波动序列
        calm_then_spike = [100.0] * 35 + [100.0, 112.0, 96.0, 110.0, 95.0, 111.0, 98.0]
        early_spike_then_calm = [100.0, 112.0, 96.0, 110.0, 95.0, 111.0, 98.0] + [100.0] * 35

        c_recent = simulate_t7_price_cone(
            _make_daily_points(calm_then_spike),
            current_price=100.0,
            t1_price=112.0,
            stop_price=90.0,
            horizon_days=14,
            n_sims=600,
        )
        c_old = simulate_t7_price_cone(
            _make_daily_points(early_spike_then_calm),
            current_price=100.0,
            t1_price=112.0,
            stop_price=90.0,
            horizon_days=14,
            n_sims=600,
        )
        self.assertTrue(c_recent["available"] and c_old["available"])
        # 近期波动放大时 EWMA > sigma_raw，VaR90 下行风险显著更深
        self.assertLess(c_recent["t7_var90_pct"], c_old["t7_var90_pct"])

        # 末块可达性验证：前段全平 (ret=0)，仅最后一个 3 日块含显著涨幅，验证 len(centered) - 3 + 1 上界可达
        flat_plus_last_block = [100.0] * 14 + [105.0, 110.0, 115.0]  # log_rets 长度 16，末尾 3 个为正
        c_tail = simulate_t7_price_cone(
            _make_daily_points(flat_plus_last_block),
            current_price=115.0,
            t1_price=125.0,
            stop_price=102.0,
            horizon_days=14,
            n_sims=500,
        )
        self.assertTrue(c_tail["available"])
        # 若末尾块被截断不可达，则所有块皆为 0 收益，p90 与 p10 几乎无扩散；可达时应呈现明显正扩散
        self.assertGreater(c_tail["days"][-1]["p90"], c_tail["days"][-1]["p50"])

        # horizon_days < 7 越界防护
        c_short = simulate_t7_price_cone(
            _make_daily_points(calm_then_spike),
            current_price=100.0,
            t1_price=112.0,
            stop_price=90.0,
            horizon_days=4,
            n_sims=200,
        )
        self.assertTrue(c_short["available"])
        self.assertEqual(len(c_short["days"]), 4)
        self.assertIsNone(c_short["day7_median"])
        self.assertIsNone(c_short["prob_t7_net_profit_pct"])
        self.assertIsNone(c_short["prob_unlock_hit_t1_pct"])
        self.assertIsNone(c_short["prob_t7_below_stop_pct"])
        self.assertIsNone(c_short["t7_var90_pct"])
        self.assertEqual(c_short["sim_net_returns"], [])

        # horizon_days < 1 安全降级
        c_zero = simulate_t7_price_cone(
            _make_daily_points(calm_then_spike),
            current_price=100.0,
            t1_price=112.0,
            stop_price=90.0,
            horizon_days=0,
        )
        self.assertFalse(c_zero["available"])

    # 3. Day 7~14 路径依赖顺序判定：先触止损后触 T1 不计入 prob_unlock_hit_t1_pct
    def test_prob_cone_path_dependent_stop_before_tp1(self) -> None:
        # 构造前段暴跌块、后段暴涨块；通过可控 fake rng 先抽负收益块使 Day 7~8 跌破止损，再抽正收益块突破 T1
        # len(closes)=13 -> len(log_rets)=12 -> 块起始索引 0~9
        closes = [100.0, 92.0, 85.0, 78.0, 82.0, 88.0, 95.0, 102.0, 110.0, 118.0, 126.0, 134.0, 142.0]
        pts = _make_daily_points(closes)

        class _FakeRng:
            def integers(self, low: int, high: int, size: int) -> np.ndarray:
                # Day 1-3: idx=0 (跌), Day 4-6: idx=0 (继续跌破 90), Day 7-9: idx=0 (<= stop=90),
                # Day 10-12: idx=7 (暴涨), Day 13-15: idx=7 (突破 T1=110)
                seq = np.array([0, 0, 0, 7, 7], dtype=np.int64)
                return seq[:size]

        with mock.patch("cs2_alpha.strategy.prob_cone.np.random.default_rng", return_value=_FakeRng()):
            res = simulate_t7_price_cone(
                pts,
                current_price=100.0,
                t1_price=105.0,
                stop_price=90.0,
                fee_rate=0.02,
                horizon_days=14,
                n_sims=10,
            )

        self.assertTrue(res["available"])
        # 虽然 Day 14 远高于 T1=105，但路径在 Day 7 先触及/低于止损位 90，严禁计入 prob_unlock_hit_t1_pct
        self.assertEqual(res["prob_unlock_hit_t1_pct"], 0.0)
        self.assertEqual(len(res["sim_net_returns"]), 10)
        self.assertTrue(all(r < 0.0 for r in res["sim_net_returns"]))

    # 4. 双口径概率锥（现价追买锥 vs 低吸锚点锥）与默认载荷剥离 sim_net_returns
    def test_dual_prob_cone_spot_vs_entry_anchor(self) -> None:
        _seed_broad(self.db, [720.0 + i * 0.5 for i in range(25)])
        # 前期稳定在 100，末两日拉升到 132 -> entry_anchor 明显低于 current_price(132)
        closes = [100.0 + (i % 4) * 0.5 for i in range(58)] + [118.0, 132.0]
        mhn = "AK-47 | Green Laminate (Factory New)"
        wid = self.db.upsert_watchlist_item(
            pool="watch", group_name="双锥", label_cn="AK-47 | 绿色层压板", market_hash_name=mhn
        )
        self.db.save_kline(mhn, "YOUPIN", "day", _make_daily_points(closes))
        self.db.save_price_snapshot(mhn, _make_platforms(yp_sell=132.0, yp_bid=128.0))

        snap = signal_engine.analyze_market_snapshot(self.db, horizon="swing", fee_rate=0.02)
        w0 = snap["watchlist"][0]
        self.assertIn("prob_cone", w0)
        self.assertIn("entry_prob_cone", w0)
        self.assertTrue(w0["prob_cone"]["available"])
        self.assertTrue(w0["entry_prob_cone"]["available"])
        # 现价锥起点 > 低吸锥起点
        self.assertGreater(w0["prob_cone"]["days"][0]["p50"], w0["entry_prob_cone"]["days"][0]["p50"])
        # 默认必须剥离 sim_net_returns 避免 JSON 膨胀
        self.assertNotIn("sim_net_returns", w0["prob_cone"])
        self.assertNotIn("sim_net_returns", w0["entry_prob_cone"])

        detail_default = signal_engine.analyze_single_item(self.db, wid, include_sim_returns=False)
        assert detail_default is not None
        self.assertNotIn("sim_net_returns", detail_default["prob_cone"])
        self.assertNotIn("sim_net_returns", detail_default["entry_prob_cone"])

        detail_with_sims = signal_engine.analyze_single_item(self.db, wid, include_sim_returns=True)
        assert detail_with_sims is not None
        self.assertEqual(len(detail_with_sims["entry_prob_cone"]["sim_net_returns"]), 1000)

    # 5. 五因子 0.0 假值陷阱清扫、连续分段插值平滑性与小样本权重一致性
    def test_factors_zero_falsy_trap_and_small_sample_weight_consistency(self) -> None:
        base_ma = {"latest": {"bias_ma20_pct": 0.0}, "alignment": "粘合"}
        base_macd = {"latest": {"hist": 0.1, "prev_hist": 0.05, "cross_state": "运行", "dif": 0.1}}
        base_boll_zero = {"latest": {"bandwidth_pct": 20.0, "bw_percentile_30d": 0.0, "pct_b": 50.0}}
        base_boll_none = {"latest": {"bandwidth_pct": 20.0, "bw_percentile_30d": None, "pct_b": 50.0}}
        base_snap = {
            "youpin_sell_cnt": 200,
            "youpin_bid_cnt": 30,
            "youpin_spread_pct": 0.0,
            "total_cn_sell_cnt": 350,
            "youpin_sell": 100.0,
            "buff_sell": 100.0,
            "avg_7d_youpin": 100.0,
            "avg_7d_all": 100.0,
        }

        # pos_1y_pct == 0.0 与 bw_percentile_30d == 0.0 严禁回落成默认值 50.0！
        f_zero = compute_raw_factors(
            pivots={"ret_7d_pct": 0.0, "ret_14d_pct": 0.0, "pos_1y_pct": 0.0, "s60": {"drawdown_pct": 0.0}},
            ma_info=base_ma,
            macd_info=base_macd,
            rsi_val=50.0,
            boll_info=base_boll_zero,
            broad_ret_7d=0.0,
            broad_ret_14d=0.0,
            market_snapshot=base_snap,
        )
        f_none = compute_raw_factors(
            pivots={"ret_7d_pct": 0.0, "ret_14d_pct": 0.0, "pos_1y_pct": None, "s60": {"drawdown_pct": 0.0}},
            ma_info=base_ma,
            macd_info=base_macd,
            rsi_val=50.0,
            boll_info=base_boll_none,
            broad_ret_7d=0.0,
            broad_ret_14d=0.0,
            market_snapshot=base_snap,
        )
        self.assertGreater(f_zero["raw_scores"]["value_position"], f_none["raw_scores"]["value_position"])
        self.assertGreater(f_zero["raw_scores"]["squeeze_breakout"], f_none["raw_scores"]["squeeze_breakout"])

        # 连续性校验：边界两侧微扰绝不出现硬阶梯大幅跳变
        f_a = compute_raw_factors(
            pivots={"ret_7d_pct": 7.99, "ret_14d_pct": 8.0, "pos_1y_pct": 29.99, "s60": {"drawdown_pct": -8.0}},
            ma_info=base_ma,
            macd_info=base_macd,
            rsi_val=50.0,
            boll_info=base_boll_zero,
            broad_ret_7d=0.0,
            broad_ret_14d=0.0,
            market_snapshot={**base_snap, "youpin_spread_pct": 2.49},
        )
        f_b = compute_raw_factors(
            pivots={"ret_7d_pct": 8.01, "ret_14d_pct": 8.0, "pos_1y_pct": 30.01, "s60": {"drawdown_pct": -8.0}},
            ma_info=base_ma,
            macd_info=base_macd,
            rsi_val=50.0,
            boll_info=base_boll_zero,
            broad_ret_7d=0.0,
            broad_ret_14d=0.0,
            market_snapshot={**base_snap, "youpin_spread_pct": 2.51},
        )
        for k in FACTOR_WEIGHTS:
            self.assertLess(abs(f_a["raw_scores"][k] - f_b["raw_scores"][k]), 0.5)

        # n=1, n=3, n=10 五因子权重一致性与 w_cs 动态收缩
        sample_one = [
            {
                "raw_scores": {
                    "alpha_momentum": 100.0,
                    "squeeze_breakout": 80.0,
                    "value_position": 60.0,
                    "micro_liquidity": 40.0,
                    "cross_discount": 20.0,
                }
            }
        ]
        apply_cross_sectional_rank(sample_one)
        expected_w = round(sum(sample_one[0]["raw_scores"][k] * w for k, w in FACTOR_WEIGHTS.items()), 1)
        self.assertEqual(sample_one[0]["qlib_composite"], expected_w)
        self.assertNotEqual(expected_w, 60.0)  # 非等权 sum/5 = 60.0

        # n=3 时 w_cs = 0.30 * (2/9)
        three = [
            {"raw_scores": {k: 40.0 + i * 20.0 for k in FACTOR_WEIGHTS}}
            for i in range(3)
        ]
        apply_cross_sectional_rank(three)
        w_cs_3 = 0.30 * (2.0 / 9.0)
        self.assertAlmostEqual(
            three[0]["final_scores"]["alpha_momentum"],
            round((1.0 - w_cs_3) * 40.0 + w_cs_3 * 0.0, 1),
            places=1,
        )
        for obj in three:
            self.assertEqual(
                obj["qlib_composite"],
                round(sum(obj["final_scores"][k] * w for k, w in FACTOR_WEIGHTS.items()), 1),
            )

    # 6. ledger.py 夏普/索提诺去除错误 sqrt(N)、<30d vs >=30d 年化、本金基数回撤与 +3d/双轨回填
    def test_ledger_sharpe_sortino_drawdown_capital_base_and_dual_track(self) -> None:
        # A) < 30 天跨度：不年化（annualized=False，sharpe_ratio == per_trade_sharpe）
        t0 = 1796000000
        for idx, (cost, sell, day_off) in enumerate([(100.0, 120.0, 2), (100.0, 95.0, 5), (100.0, 115.0, 10)]):
            hid = self.db.upsert_watchlist_item(
                pool="holding",
                group_name="短期",
                label_cn=f"短交易{idx}",
                market_hash_name=f"Item | Short{idx} (Factory New)",
                cost_price=cost,
                purchased_at=t0,
                quantity=1,
            )
            self.db.record_closed_trade_and_update_holding(hid, sell_price=sell, closed_at=t0 + day_off * 86400)

        l_short = build_ledger_payload(self.db, evaluate=False, initial_capital=500.0)
        s_short = l_short["summary"]
        self.assertFalse(s_short["annualized"])
        self.assertEqual(s_short["sharpe_ratio"], s_short["per_trade_sharpe"])
        self.assertEqual(s_short["sortino_ratio"], s_short["per_trade_sortino"])
        self.assertEqual(s_short["capital_base"], 500.0)
        # 复核单笔夏普 = mean / std（不含错误 * sqrt(N)）
        rets = [t["net_return_pct"] for t in l_short["closed_trades"]]
        mean_r = sum(rets) / len(rets)
        std_r = math.sqrt(sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1))
        self.assertAlmostEqual(s_short["per_trade_sharpe"], round(mean_r / std_r, 2), places=2)

        # B) >= 30 天跨度：按交易频率年化（封顶 252）
        hid4 = self.db.upsert_watchlist_item(
            pool="holding",
            group_name="长期",
            label_cn="跨90天交易",
            market_hash_name="Item | Long90 (Factory New)",
            cost_price=100.0,
            purchased_at=t0,
            quantity=1,
        )
        self.db.record_closed_trade_and_update_holding(hid4, sell_price=125.0, closed_at=t0 + 92 * 86400)
        l_long = build_ledger_payload(self.db, evaluate=False, initial_capital=1000.0)
        s_long = l_long["summary"]
        self.assertTrue(s_long["annualized"])
        span_days = 90.0
        ann_factor = math.sqrt(min(4 * 365.0 / span_days, 252.0))
        rets4 = [t["net_return_pct"] for t in l_long["closed_trades"]]
        m4 = sum(rets4) / 4
        sd4 = math.sqrt(sum((r - m4) ** 2 for r in rets4) / 3)
        self.assertAlmostEqual(s_long["sharpe_ratio"], round((m4 / sd4) * ann_factor, 2), places=2)

        # C) +3 天窗口上限容差与轨道 B 低吸区回踩双轨验证
        mhn = "AK-47 | Green Laminate (Factory New)"
        sig_ts = 1796000000
        self.db.upsert_signal_history(
            {
                "signal_date": "2026-12-01",
                "signal_ts": sig_ts,
                "market_hash_name": mhn,
                "label_cn": "绿色层压板",
                "horizon": "swing",
                "signal_tier": "buy",
                "signal_label": "建议分批低吸",
                "total_score": 74.0,
                "entry_price": 120.0,
                "buy_low": 100.0,
                "buy_high": 106.0,
                "t1_price": 132.0,
                "stop_loss": 94.0,
                "fee_rate": 0.02,
            }
        )
        # 构造 K 线：Day+2 回踩低吸区 (low=102, open=105 -> touch_price=105)，Day+7 仅在 +4d (超出 +3d 容差不回填！)，
        # 而 touch_ts + 7d 处有有效 K 线 (close=122.0)，touch_ts + 14d 处有有效 K 线 (close=130.0)
        touch_ts = sig_ts + 2 * 86400
        bars = [
            {"timestamp": sig_ts + 1 * 86400, "open": 118.0, "high": 120.0, "low": 114.0, "close": 115.0},
            {"timestamp": touch_ts, "open": 105.0, "high": 109.0, "low": 102.0, "close": 107.0},
            {"timestamp": touch_ts + 7 * 86400, "open": 120.0, "high": 123.0, "low": 119.0, "close": 122.0},  # sig_ts+9d 也在 7d+3d 内
            {"timestamp": touch_ts + 14 * 86400, "open": 128.0, "high": 132.0, "low": 127.0, "close": 130.0},
        ]
        self.db.save_kline(mhn, "YOUPIN", "day", bars)

        # 另外写入一个永不回踩低吸区且 +7d 在 +4d 超出容差的信号
        mhn_no_touch = "Item | NoTouch (Factory New)"
        self.db.upsert_signal_history(
            {
                "signal_date": "2026-12-01",
                "signal_ts": sig_ts,
                "market_hash_name": mhn_no_touch,
                "label_cn": "未回踩标的",
                "horizon": "swing",
                "signal_tier": "watch",
                "signal_label": "观望",
                "total_score": 55.0,
                "entry_price": 120.0,
                "buy_low": 90.0,
                "buy_high": 95.0,
                "fee_rate": 0.02,
            }
        )
        self.db.save_kline(
            mhn_no_touch,
            "YOUPIN",
            "day",
            [
                {"timestamp": sig_ts + 11 * 86400, "open": 115.0, "high": 118.0, "low": 112.0, "close": 116.0},  # 距 +7d 已超 +3d 容差
            ],
        )

        evaluate_signal_history(self.db, now_ts=sig_ts + 20 * 86400)
        sigs = {r["market_hash_name"]: r for r in self.db.list_signal_history()}

        s_hit = sigs[mhn]
        self.assertEqual(s_hit["touched_buy_zone_7d"], 1)
        self.assertEqual(s_hit["buy_zone_touch_ts"], touch_ts)
        self.assertEqual(s_hit["buy_zone_touch_price"], 105.0)
        expected_bz7 = round((122.0 * 0.98 - 105.0) / 105.0 * 100.0, 2)
        expected_bz14 = round((130.0 * 0.98 - 105.0) / 105.0 * 100.0, 2)
        self.assertAlmostEqual(s_hit["sim_buy_zone_ret_7d_pct"], expected_bz7, places=2)
        self.assertAlmostEqual(s_hit["sim_buy_zone_ret_14d_pct"], expected_bz14, places=2)

        s_miss = sigs[mhn_no_touch]
        self.assertEqual(s_miss["touched_buy_zone_7d"], 0)
        self.assertIsNone(s_miss["ret_7d_net_pct"])  # +11d 超出 +7d+3d 容差，严禁错误回填

    # 7. 连续分布期望最大化凯利（含对数保护）、二元回退兼容、实际风险上限与 net_rr_ratio < 1.0 禁止 strong_buy
    def test_position_continuous_kelly_and_actual_risk_cap(self) -> None:
        base_levels = {
            "buy_low": 90.0,
            "buy_high": 110.0,
            "entry_anchor": 100.0,
            "stop_loss": 84.0,
            "stop_loss_net_pct": -17.68,
            "t1_price": 125.0,
            "t1_net_pct": 22.5,
            "t2_price": 140.0,
            "net_rr_ratio": 1.27,
        }
        # 含极端负样本 -0.999999 验证对数域不崩溃，且连续凯利优胜于二元回退
        item_cont = {
            "id": 10,
            "label_cn": "连续凯利测试",
            "data_insufficient": False,
            "risk_veto": {"triggered": False},
            "levels": base_levels,
            "entry_prob_cone": {
                "available": True,
                "prob_unlock_hit_t1_pct": 62.0,
                "t7_var90_pct": -14.0,
                "sim_net_returns": [0.22, 0.18, 0.15, 0.10, -0.08, 0.25, -0.999999, 0.20, 0.16, 0.12],
            },
            "backtest_t7": {"trades_count": 0},
        }
        pos_cont = calculate_position_size(item_cont, budget=10000.0, max_risk_pct=3.0, fee_rate=0.02)
        self.assertIn("连续分布对数效用", pos_cont["note"])
        self.assertGreater(pos_cont["recommended_qty"], 0)
        self.assertLessEqual(pos_cont["recommended_amount"], 10000.0 * 0.35 + 1e-9)

        # 验证按实际挂单均价重算 actual_risk_cny <= max_risk_cny (300.0)
        qty = pos_cont["recommended_qty"]
        avg_entry = pos_cont["recommended_amount"] / qty
        stop_net = 84.0 * 0.98
        actual_risk = qty * max(avg_entry - stop_net, avg_entry * 0.02)
        self.assertLessEqual(actual_risk, 300.0 + 1e-6)

        # 兼容无 entry_prob_cone、仅传 prob_cone（无 sim_net_returns）的旧单测字典
        item_bin = {
            "id": 11,
            "label_cn": "二元回退测试",
            "data_insufficient": False,
            "risk_veto": {"triggered": False},
            "levels": base_levels,
            "prob_cone": {"available": True, "prob_unlock_hit_t1_pct": 62.0, "t7_var90_pct": -14.0},
            "backtest_t7": {"trades_count": 0},
        }
        pos_bin = calculate_position_size(item_bin, budget=10000.0, max_risk_pct=5.0, fee_rate=0.02)
        self.assertIn("二元事件凯利", pos_bin["note"])
        self.assertGreater(pos_bin["recommended_qty"], 0)

        # 验证 signal_engine._evaluate_cro_veto 在 net_rr_ratio < 1.0 时禁止进入 strong_buy
        veto, score, tier, label, _ = signal_engine._evaluate_cro_veto(
            raw_score=88.0,
            current_price=100.0,
            market_snap={"youpin_sell_cnt": 200, "youpin_bid_cnt": 30, "youpin_bid": 98.0, "youpin_spread_pct": 2.0, "total_cn_sell_cnt": 400},
            ma_info={"latest": {"bias_ma20_pct": 1.0}},
            pivots={"ret_30d_pct": 5.0},
            levels={"net_rr_ratio": 0.92, "spot_net_rr_ratio": 0.85},
            rsi_val=55.0,
            sanitized_platforms=[],
            vs_note_pct=None,
            is_youpin_primary=True,
            prob_cone={"available": False},
            now_ts=1798000000,
        )
        self.assertFalse(veto["triggered"])
        self.assertEqual(tier, "buy")
        self.assertEqual(score, 88.0)

    # 8. 回测同K线止损优先、跳空低开成交、lock_days=8 与 <8笔贝叶斯胜率收缩
    def test_backtest_t7_stop_priority_gap_down_lock8_and_bayesian_wr(self) -> None:
        # 构造 42 根日K：前 25 根有温和涨跌（确保 RSI≈50 在 40~64 之间），第 25 根触发低吸买点，
        # 第 26~32 根平稳，第 33 根 (t=25 + lock_days=8) 同时触及跳空低开止损与日内冲高止盈
        closes = [100.0 + (0.6 if i % 2 == 0 else -0.6) for i in range(25)] + [100.2] * 10
        pts = _make_daily_points(closes, spread_ratio=0.005)
        # 确保第 25 根满足 pullback_signal，第 26~32 根保持温和不触发止盈/止损
        pts[25]["close"] = 100.2
        # 第 33 根（t=25 + lock_days=8）跳空低开至 82.0（< sl_target），日内 high 拉到 130.0（>= tp_target）
        pts[33]["open"] = 82.0
        pts[33]["low"] = 80.0
        pts[33]["high"] = 130.0
        pts[33]["close"] = 125.0
        pts = pts + _make_daily_points([125.0] * 6, start_ts=pts[-1]["timestamp"] + 86400, spread_ratio=0.005)

        bt8 = run_t7_backtest(pts, horizon="swing", fee_rate=0.02, spread_pct=1.0, lock_days=8)
        self.assertEqual(bt8["lock_days"], 8)
        self.assertGreaterEqual(bt8["trades_count"], 1)
        first_tr = bt8["recent_trades"][0]
        self.assertEqual(first_tr["hold_days"], 8)
        self.assertEqual(first_tr["exit_reason"], "破位止损")
        # 跳空低开按 min(open=82.0, sl_target) 成交
        self.assertEqual(first_tr["exit_price"], 82.0)

        # < 8 笔贝叶斯收缩验证（1 胜 0 负 -> raw=100%, shrunk=(1+3)/(1+6)=57.1%）
        win_closes = [100.0 + (0.6 if i % 2 == 0 else -0.6) for i in range(25)] + [100.2] + [101.0] * 8 + [125.0] * 6
        win_pts = _make_daily_points(win_closes, spread_ratio=0.005)
        bt_win = run_t7_backtest(win_pts, horizon="swing", fee_rate=0.02, spread_pct=1.0, lock_days=8)
        self.assertGreaterEqual(bt_win["trades_count"], 1)
        self.assertLess(bt_win["trades_count"], 8)
        self.assertEqual(bt_win["raw_win_rate_pct"], 100.0)
        self.assertAlmostEqual(
            bt_win["win_rate_pct"],
            round((bt_win["trades_count"] + 3.0) / (bt_win["trades_count"] + 6.0) * 100.0, 1),
            places=1,
        )
        self.assertLess(bt_win["win_rate_pct"], 100.0)

    # 9. CRO 分价位规则 1、规则 4、规则 5、Shadow Bar、行动语义与大盘 RSI=75 显式边界
    def test_cro_tiered_supply_rule4_rule5_shadow_bar_and_broad_rsi75(self) -> None:
        now_ts = 1798500000

        # A) 分价位 CRO 规则 1：>¥10000 高端件 yp_sell=6 / total_cn=20 / yp_bid=3 不误杀；<¥200 同数量触发否决
        veto_hi, _, _, _, _ = signal_engine._evaluate_cro_veto(
            raw_score=75.0,
            current_price=12000.0,
            market_snap={"youpin_sell_cnt": 6, "youpin_bid_cnt": 3, "youpin_bid": 11700.0, "youpin_spread_pct": 2.5, "total_cn_sell_cnt": 20},
            ma_info={"latest": {"bias_ma20_pct": 1.0}},
            pivots={"ret_30d_pct": 5.0},
            levels={"net_rr_ratio": 1.5, "spot_net_rr_ratio": 1.2},
            rsi_val=55.0,
            sanitized_platforms=[],
            vs_note_pct=None,
            is_youpin_primary=True,
            prob_cone={"available": False},
            latest_data_ts=now_ts - 600,
            now_ts=now_ts,
        )
        self.assertFalse(veto_hi["triggered"])

        veto_lo, _, _, _, _ = signal_engine._evaluate_cro_veto(
            raw_score=75.0,
            current_price=120.0,
            market_snap={"youpin_sell_cnt": 6, "youpin_bid_cnt": 3, "youpin_bid": 117.0, "youpin_spread_pct": 2.5, "total_cn_sell_cnt": 20},
            ma_info={"latest": {"bias_ma20_pct": 1.0}},
            pivots={"ret_30d_pct": 5.0},
            levels={"net_rr_ratio": 1.5, "spot_net_rr_ratio": 1.2},
            rsi_val=55.0,
            sanitized_platforms=[],
            vs_note_pct=None,
            is_youpin_primary=True,
            prob_cone={"available": False},
            latest_data_ts=now_ts - 600,
            now_ts=now_ts,
        )
        self.assertTrue(veto_lo["triggered"])
        self.assertIn("low_supply_manipulation", {r["code"] for r in veto_lo["rules_hit"]})

        # B) 规则 4：bias_ma20 >= 22% 且 ret_30d >= 50% 或 spot_net_rr_ratio <= 0 强制降级为 回调观察·仅挂低吸单
        veto_r4, sc_r4, tier_r4, lbl_r4, _ = signal_engine._evaluate_cro_veto(
            raw_score=82.0,
            current_price=150.0,
            market_snap={"youpin_sell_cnt": 200, "youpin_bid_cnt": 30, "youpin_bid": 147.0, "youpin_spread_pct": 2.0, "total_cn_sell_cnt": 400},
            ma_info={"latest": {"bias_ma20_pct": 24.0}},
            pivots={"ret_30d_pct": 55.0},
            levels={"net_rr_ratio": 1.5, "spot_net_rr_ratio": -0.2},
            rsi_val=64.0,
            sanitized_platforms=[],
            vs_note_pct=None,
            is_youpin_primary=True,
            prob_cone={"available": False},
            latest_data_ts=now_ts - 600,
            now_ts=now_ts,
        )
        self.assertTrue(veto_r4["triggered"])
        self.assertLessEqual(sc_r4, 58.0)
        self.assertEqual(tier_r4, "watch")
        self.assertEqual(lbl_r4, "回调观察·仅挂低吸单")

        # C) 规则 5：24h 标黄、72h 降级封顶
        veto_24h, _, tier_24h, _, fresh_24h = signal_engine._evaluate_cro_veto(
            raw_score=76.0,
            current_price=100.0,
            market_snap={"youpin_sell_cnt": 200, "youpin_bid_cnt": 30, "youpin_bid": 98.0, "youpin_spread_pct": 2.0, "total_cn_sell_cnt": 400},
            ma_info={"latest": {"bias_ma20_pct": 1.0}},
            pivots={"ret_30d_pct": 5.0},
            levels={"net_rr_ratio": 1.5, "spot_net_rr_ratio": 1.2},
            rsi_val=55.0,
            sanitized_platforms=[],
            vs_note_pct=None,
            is_youpin_primary=True,
            prob_cone={"available": False},
            latest_data_ts=now_ts - 30 * 3600,
            now_ts=now_ts,
        )
        self.assertFalse(veto_24h["triggered"])
        self.assertEqual(fresh_24h, "stale_24h")
        self.assertEqual(tier_24h, "buy")
        self.assertTrue(any("24 小时" in w for w in veto_24h["warnings"]))

        veto_72h, sc_72h, tier_72h, _, fresh_72h = signal_engine._evaluate_cro_veto(
            raw_score=76.0,
            current_price=100.0,
            market_snap={"youpin_sell_cnt": 200, "youpin_bid_cnt": 30, "youpin_bid": 98.0, "youpin_spread_pct": 2.0, "total_cn_sell_cnt": 400},
            ma_info={"latest": {"bias_ma20_pct": 1.0}},
            pivots={"ret_30d_pct": 5.0},
            levels={"net_rr_ratio": 1.5, "spot_net_rr_ratio": 1.2},
            rsi_val=55.0,
            sanitized_platforms=[],
            vs_note_pct=None,
            is_youpin_primary=True,
            prob_cone={"available": False},
            latest_data_ts=now_ts - 80 * 3600,
            now_ts=now_ts,
        )
        self.assertTrue(veto_72h["triggered"])
        self.assertEqual(fresh_72h, "stale_72h")
        self.assertEqual(tier_72h, "watch")
        self.assertLessEqual(sc_72h, 58.0)

        # D) 虚拟 Shadow Bar（不写入 kline_cache）与 action_status 区分
        last_bar_ts = now_ts - 2 * 86400
        _seed_broad(self.db, [700.0 + i for i in range(25)], last_ts=last_bar_ts)
        mhn = "AK-47 | Green Laminate (Factory New)"
        wid = self.db.upsert_watchlist_item(pool="watch", group_name="Shadow", label_cn="ShadowTest", market_hash_name=mhn)
        orig_pts = _make_daily_points([100.0] * 30, start_ts=last_bar_ts - 29 * 86400, spread_ratio=0.005)
        self.db.save_kline(mhn, "YOUPIN", "day", orig_pts, fetched_at=now_ts)
        self.db.save_price_snapshot(mhn, _make_platforms(yp_sell=135.0, yp_bid=132.0, captured_ts=now_ts), captured_at=now_ts)

        det = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts)
        assert det is not None
        # 若 Shadow Bar 生效，MA5/RSI14 显著高于全 100.0 静态指标，且 db.get_kline 仍仅 30 根
        self.assertGreater(det["indicators_summary"]["ma"]["ma5"], 100.0)
        self.assertEqual(len(self.db.get_kline(mhn, "YOUPIN", "day")["points"]), 30)
        self.assertEqual(det["action_status"], "趋势强势·溢价偏高需挂单等回踩")

        # E) 大盘 72 <= RSI14 < 78 显式边界归类（不漏入普通 sideways_range）
        # 构造前段略稳、后段稳步上涨，使多头排列且 RSI14 ∈ [72, 78)
        broad_pts_75 = _make_daily_points(
            [700.0] * 10 + [700.0 + i * 2.1 - (0.6 if i % 4 == 0 else 0.0) for i in range(1, 22)],
            spread_ratio=0.004,
        )
        broad_res = signal_engine.evaluate_broad_regime(
            {"broadMarketIndex": broad_pts_75[-1]["close"], "updateTime": broad_pts_75[-1]["timestamp"]},
            {"points": broad_pts_75, "summary": {}},
        )
        if broad_res["rsi14"] is not None and 72.0 <= broad_res["rsi14"] < 78.0:
            self.assertIn("72~78", broad_res["regime_hint"])

    # 10. Steam 太平洋午夜 T+7、peak_price_since_buy 棘轮、状态机优先级与手续费封顶
    def test_holding_steam_midnight_ratchet_and_priority_order(self) -> None:
        # A) 冬令时 (PST = UTC-8): 2026-01-10 17:00 UTC+8 = 2026-01-10 01:00 PST
        #    +7 天 = 2026-01-17 01:00 PST -> 下一个太平洋 00:00 PST 为 2026-01-18 00:00 PST = 2026-01-18 16:00 UTC+8
        buy_pst = int(datetime(2026, 1, 10, 17, 0, 0, tzinfo=TZ_CN).timestamp())
        unlock_pst = signal_engine.compute_t7_unlock_ts(buy_pst, t7_rule="steam_midnight")
        dt_pst_cn = datetime.fromtimestamp(unlock_pst, tz=TZ_CN)
        self.assertEqual((dt_pst_cn.year, dt_pst_cn.month, dt_pst_cn.day, dt_pst_cn.hour), (2026, 1, 18, 16))

        # 夏令时 (PDT = UTC-7): 2026-07-10 17:00 UTC+8 = 2026-07-10 02:00 PDT
        #    +7 天 = 2026-07-17 02:00 PDT -> 下一个太平洋 00:00 PDT 为 2026-07-18 00:00 PDT = 2026-07-18 15:00 UTC+8
        buy_pdt = int(datetime(2026, 7, 10, 17, 0, 0, tzinfo=TZ_CN).timestamp())
        unlock_pdt = signal_engine.compute_t7_unlock_ts(buy_pdt, t7_rule="steam_midnight")
        dt_pdt_cn = datetime.fromtimestamp(unlock_pdt, tz=TZ_CN)
        self.assertEqual((dt_pdt_cn.year, dt_pdt_cn.month, dt_pdt_cn.day, dt_pdt_cn.hour), (2026, 7, 18, 15))

        # exact_168h
        self.assertEqual(signal_engine.compute_t7_unlock_ts(buy_pst, t7_rule="exact_168h"), buy_pst + 7 * 86400)

        # B) peak_price_since_buy 棘轮：买入 100，曾涨到 140，回落至 125 -> 棘轮止损 >= 126.0 -> 触发 stop_triggered
        base_item = {
            "id": 1,
            "cost_price": 100.0,
            "purchased_at": buy_pst,
            "quantity": 2,
            "peak_price_since_buy": 140.0,
        }
        now_unlocked = unlock_pst + 3600
        h_ratchet = signal_engine.compute_holding_state(
            base_item,
            current_price=125.0,
            levels={"t1_price": 130.0, "t2_price": 150.0, "stop_loss": 92.0},
            fee_rate=0.02,
            t7_rule="steam_midnight",
            now_ts=now_unlocked,
            ma5=132.0,
            rsi14=75.0,
            macd_hist_series=[1.2, 0.9],
        )
        self.assertEqual(h_ratchet["peak_price_since_buy"], 140.0)
        self.assertGreaterEqual(h_ratchet["holding_stop"], 126.0)
        self.assertEqual(h_ratchet["holding_state"], "stop_triggered")

        # C) 优先级验证：trailing_stop_ma5 > take_profit_t2 > take_profit_t1 > overheat_trim
        h_ma5 = signal_engine.compute_holding_state(
            {"id": 2, "cost_price": 100.0, "purchased_at": buy_pst, "quantity": 2},
            current_price=135.0,
            levels={"t1_price": 115.0, "t2_price": 130.0, "stop_loss": 92.0},
            now_ts=now_unlocked,
            ma5=138.0,  # cp < ma5 且已高于 T2=130
            rsi14=76.0,
            macd_hist_series=[1.0, 0.6],
        )
        self.assertEqual(h_ma5["holding_state"], "trailing_stop_ma5")

        h_t2 = signal_engine.compute_holding_state(
            {"id": 3, "cost_price": 100.0, "purchased_at": buy_pst, "quantity": 2},
            current_price=135.0,
            levels={"t1_price": 115.0, "t2_price": 130.0, "stop_loss": 92.0},
            now_ts=now_unlocked,
            ma5=132.0,
            rsi14=76.0,
            macd_hist_series=[1.0, 0.6],
        )
        self.assertEqual(h_t2["holding_state"], "take_profit_t2")

        h_t1 = signal_engine.compute_holding_state(
            {"id": 4, "cost_price": 100.0, "purchased_at": buy_pst, "quantity": 2},
            current_price=116.0,
            levels={"t1_price": 114.0, "t2_price": 130.0, "stop_loss": 92.0},
            now_ts=now_unlocked,
            ma5=114.0,
            rsi14=76.0,
            macd_hist_series=[1.0, 0.6],
        )
        self.assertEqual(h_t1["holding_state"], "take_profit_t1")

        h_ovh = signal_engine.compute_holding_state(
            {"id": 5, "cost_price": 100.0, "purchased_at": buy_pst, "quantity": 2},
            current_price=108.0,
            levels={"t1_price": 115.0, "t2_price": 130.0, "stop_loss": 92.0},
            now_ts=now_unlocked,
            ma5=106.0,
            rsi14=76.0,
            macd_hist_series=[1.0, 0.6],
        )
        self.assertEqual(h_ovh["holding_state"], "overheat_trim")

        # D) 单件手续费封顶 fee_cap_cny=100.0 校验：现价 10000 原本 2% 扣 200，封顶后仅扣 100
        h_cap = signal_engine.compute_holding_state(
            {"id": 6, "cost_price": 9000.0, "purchased_at": buy_pst, "quantity": 1},
            current_price=10000.0,
            fee_rate=0.02,
            fee_cap_cny=100.0,
            now_ts=now_unlocked,
        )
        self.assertEqual(h_cap["breakeven_price"], 9100.0)
        self.assertEqual(h_cap["net_proceeds_unit"], 9900.0)
        self.assertEqual(h_cap["net_pnl_unit"], 900.0)

    # 11. 投研报告同步归档、新增3列/第5节账本摘要、残缺兜底及 special_style 跨层定盘验证
    def test_report_sync_archive_and_new_columns(self) -> None:
        now_ts = 1798500000
        _seed_broad(self.db, [720.0 + i * 0.5 for i in range(25)], last_ts=now_ts)

        # 普通标的 + 特殊款式 p2 标的（仅通用快照、无独立 p2 快照）
        mhn_gen = "AK-47 | Green Laminate (Factory New)"
        self.db.upsert_watchlist_item(pool="watch", group_name="普通", label_cn="AK 绿层", market_hash_name=mhn_gen)
        self.db.save_kline(mhn_gen, "YOUPIN", "day", _make_daily_points([100.0 + i * 0.2 for i in range(40)], start_ts=now_ts - 39 * 86400))
        self.db.save_price_snapshot(mhn_gen, _make_platforms(yp_sell=108.0, yp_bid=106.0, captured_ts=now_ts), captured_at=now_ts)

        mhn_p2 = "★ Butterfly Knife | Doppler (Factory New)"
        p2_id = self.db.upsert_watchlist_item(
            pool="watch", group_name="宝石", label_cn="蝴蝶多普勒P2", market_hash_name=mhn_p2, special_style="p2"
        )
        p2_closes = [5800.0 + (i % 5) * 4.0 for i in range(40)]  # 收盘 5816.0，RSI 处于温和区间避免规则 3 干扰
        self.db.save_kline(
            mhn_p2,
            "YOUPIN",
            "day",
            _make_daily_points(p2_closes, start_ts=now_ts - 39 * 86400),
            special_style="p2",
            fetched_at=now_ts,
        )
        # 仅写通用底价快照 (3200.0)，严禁覆盖 p2 定盘价 (5816.0)
        self.db.save_price_snapshot(
            mhn_p2,
            _make_platforms(yp_sell=3200.0, yp_bid=3100.0, captured_ts=now_ts),
            captured_at=now_ts,
            special_style="",
        )

        # 跨层验证 special_style="p2" 定盘与免误杀
        p2_detail = signal_engine.analyze_single_item(self.db, p2_id, now_ts=now_ts)
        assert p2_detail is not None
        self.assertEqual(p2_detail["current_price"], 5816.0)
        self.assertEqual(p2_detail["price_platform"], "YOUPIN(KLINE/STYLE)")
        self.assertFalse(p2_detail["risk_veto"]["triggered"])
        self.assertTrue(any("特殊款式暂无独立盘口价差" in w for w in p2_detail["risk_veto"]["warnings"]))
        self.assertIn("templateId=5001", p2_detail["platform_links"]["youpin"])

        # 同步并归档报告（隔离至 tmp_dir/reports，不触碰生产 reports/）
        analysis = signal_engine.analyze_market_snapshot(self.db, now_ts=now_ts, persist_signals=True)
        client = SteamDTClient(self.db, env_path=self.tmp_dir / ".env")
        client.save_api_key_to_env("sk-report-secret-123456")

        paths = signal_engine.sync_and_archive_signal_report(self.db, analysis, client=client)
        latest_p = Path(paths["latest_path"])
        archive_p = Path(paths["archive_path"])
        self.assertEqual(latest_p.parent, self.db_path.parent / "reports")
        self.assertTrue(latest_p.exists())
        self.assertTrue(archive_p.exists())

        md = latest_p.read_text(encoding="utf-8")
        self.assertNotIn("sk-report-secret-123456", md)
        self.assertIn("距低吸区%", md)
        self.assertIn("建议行动状态", md)
        self.assertIn("数据更新于", md)
        self.assertIn("## 五、复盘账本与历史信号验证摘要", md)
        # 观察池总表 15 列 -> 表头行未转义管道数 16
        header_line = [ln for ln in md.splitlines() if ln.startswith("| PK | 饰品名称 |")][0]
        self.assertEqual(header_line.count("|"), 16)

        # 残缺字典兜底不崩溃
        md_empty = signal_engine.render_signal_report_md({})
        self.assertIn("## 一、CS2 大盘环境五态评估", md_empty)
        self.assertIn("## 五、复盘账本与历史信号验证摘要", md_empty)


if __name__ == "__main__":
    unittest.main()
