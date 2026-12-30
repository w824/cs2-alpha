"""V4.0 Phase 4 专项回归测试：F1 多批次持仓 / F2 组合风控 / F4 配额省流 / F5 Walk-Forward / F7 事件日历 / F8 脱敏备份恢复。"""

from __future__ import annotations

import gc
import io
import json
import sqlite3
import tempfile
import time
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import requests
from starlette.testclient import TestClient

from cs2_alpha.cli import main as cli_main
from cs2_alpha.data.db import BUILTIN_MARKET_EVENTS, Database
from cs2_alpha.data.steamdt_client import SteamDTClient, SteamDTQuotaError
from cs2_alpha.server import create_app
from cs2_alpha.strategy.portfolio import analyze_portfolio_guard
from cs2_alpha.strategy.signal_engine import analyze_market_snapshot, compute_holding_state
from cs2_alpha.strategy.walkforward import (
    render_walkforward_report_md,
    run_parameter_grid_sandbox,
    run_walkforward_backtest,
)


def _make_daily_points(
    closes: List[float],
    *,
    start_ts: int = 1760000000,
    amp: float = 0.015,
) -> List[Dict[str, Any]]:
    pts: List[Dict[str, Any]] = []
    for idx, c in enumerate(closes):
        o = closes[idx - 1] if idx > 0 else c
        hi = max(o, c) * (1.0 + amp)
        lo = min(o, c) * (1.0 - amp)
        pts.append(
            {
                "timestamp": start_ts + idx * 86400,
                "open": round(o, 4),
                "close": round(c, 4),
                "high": round(hi, 4),
                "low": round(lo, 4),
            }
        )
    return pts


def _make_platforms(sell: float = 100.0, bid: float = 97.0, buff: float = 102.0) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "1001",
            "sellPrice": sell,
            "sellCount": 260,
            "biddingPrice": bid,
            "biddingCount": 80,
            "updateTime": 1790000000,
        },
        {
            "platform": "BUFF",
            "platformItemId": "2001",
            "sellPrice": buff,
            "sellCount": 220,
            "biddingPrice": buff * 0.97,
            "biddingCount": 60,
            "updateTime": 1790000000,
        },
    ]


class _TempEnvMixin:
    def _init_temp_env(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.db_path = self.tmp_path / "test_v4.db"
        self.env_path = self.tmp_path / ".env"
        self.reports_dir = self.tmp_path / "reports"
        self.env_path.write_text(
            "STEAMDT_API_KEY=TEST_SECRET_KEY_9988\nYOUPIN_FEE_RATE=0.02\nCS2_ALPHA_PORT=8765\n",
            encoding="utf-8",
        )
        self.db = Database(self.db_path)

    def _cleanup_temp_env(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass
        gc.collect()
        self._tmpdir.cleanup()


class TestV4F1MultiLot(_TempEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_env()

    def tearDown(self) -> None:
        self._cleanup_temp_env()

    def test_backfill_legacy_holding_to_lot(self) -> None:
        now = int(time.time())
        iid = self.db.upsert_watchlist_item(
            pool="holding",
            label_cn="AK-47 | 红线 (久经沙场)",
            market_hash_name="AK-47 | Redline (Field-Tested)",
            cost_price=180.0,
            quantity=3,
            purchased_at=now - 5 * 86400,
        )
        lots = self.db.list_holding_lots(item_id=iid)
        self.assertEqual(len(lots), 1)
        self.assertAlmostEqual(lots[0]["cost_price"], 180.0, places=2)
        self.assertEqual(lots[0]["remaining_qty"], 3)

    def test_add_lot_recomputes_weighted_cost_and_independent_t7_state(self) -> None:
        now = 1790000000
        # 批次1：10天前买入2件 @200（已解锁）
        iid = self.db.upsert_watchlist_item(
            pool="holding",
            label_cn="M4A1消音版 | 印花集 (略有磨损)",
            market_hash_name="M4A1-S | Printstream (Minimal Wear)",
            cost_price=200.0,
            quantity=2,
            purchased_at=now - 10 * 86400,
        )
        # 批次2：1天前补仓2件 @160（仍在锁定中）
        res = self.db.add_holding_lot(
            iid,
            cost_price=160.0,
            quantity=2,
            purchased_at=now - 1 * 86400,
            note="回踩补仓",
        )
        item = res["item"]
        self.assertEqual(item["quantity"], 4)
        self.assertAlmostEqual(item["cost_price"], 180.0, places=2)

        lots = self.db.list_holding_lots(item_id=iid)
        h_state = compute_holding_state(
            item,
            current_price=240.0,
            levels={"t1_price": 220.0, "t2_price": 260.0, "stop_loss": 160.0},
            fee_rate=0.02,
            now_ts=now,
            lots=lots,
        )
        self.assertEqual(h_state["lots_count"], 2)
        self.assertEqual(h_state["unlocked_qty"], 2)
        self.assertEqual(h_state["locked_qty"], 2)
        self.assertFalse(h_state["is_locked"])
        # 触达 T1 时（4件减半=2件，或触达 T2 全部），可卖数量不能超过已解锁件数 2
        self.assertLessEqual(h_state["suggested_sell_qty"], 2)
        self.assertIn("已解锁 2 件 / 锁定中 2 件", h_state["lock_status_text"])

    def test_fifo_cross_lot_close_and_specific_lot_close(self) -> None:
        now = 1790000000
        iid = self.db.upsert_watchlist_item(
            pool="holding",
            label_cn="沙漠之鹰 | 轻轨 (崭新出厂)",
            market_hash_name="Desert Eagle | Light Rail (Factory New)",
            cost_price=100.0,
            quantity=2,
            purchased_at=now - 12 * 86400,
        )
        lot2_res = self.db.add_holding_lot(
            iid,
            cost_price=140.0,
            quantity=2,
            purchased_at=now - 9 * 86400,
            note="加仓",
        )
        lot2_id = lot2_res["lot"]["id"]

        # FIFO 平仓 3 件 @200 -> 消耗批1(2件@100) + 批2(1件@140)
        close_res = self.db.record_closed_trade_and_update_holding(
            iid,
            sell_price=200.0,
            quantity=3,
            closed_at=now,
            fee_rate=0.02,
            close_mode="fifo",
        )
        self.assertEqual(close_res["remaining_quantity"], 1)
        self.assertEqual(len(close_res["trades"]), 2)
        self.assertEqual(close_res["trades"][0]["quantity"], 2)
        self.assertAlmostEqual(close_res["trades"][0]["cost_price"], 100.0, places=2)
        self.assertEqual(close_res["trades"][1]["quantity"], 1)
        self.assertAlmostEqual(close_res["trades"][1]["cost_price"], 140.0, places=2)

        # 剩余 1 件应属于批次2 @140
        rem_item = self.db.get_watchlist_item(iid)
        self.assertAlmostEqual(rem_item["cost_price"], 140.0, places=2)

        # 再指定 lot2_id 平仓剩余 1 件
        close_last = self.db.record_closed_trade_and_update_holding(
            iid,
            sell_price=180.0,
            quantity=1,
            closed_at=now + 60,
            fee_rate=0.02,
            lot_id=lot2_id,
        )
        self.assertEqual(close_last["remaining_quantity"], 0)
        self.assertIsNone(self.db.get_watchlist_item(iid))

    def test_convert_add_as_lot_delete_lot_and_avg_close(self) -> None:
        now = 1790000000
        mhn = "AK-47 | Green Laminate (Factory New)"
        wid = self.db.upsert_watchlist_item(pool="watch", label_cn="绿色层压板", market_hash_name=mhn)
        h1 = self.db.convert_watch_to_holding(wid, cost_price=100.0, purchased_at=now - 10 * 86400, quantity=2)
        hid = int(h1["id"])
        # 第二次转入持仓使用 add_as_lot=True 追加新批次
        h2 = self.db.convert_watch_to_holding(
            wid, cost_price=160.0, purchased_at=now - 5 * 86400, quantity=2, add_as_lot=True
        )
        self.assertEqual(int(h2["quantity"]), 4)
        self.assertAlmostEqual(float(h2["cost_price"]), 130.0, places=2)

        lots = self.db.list_holding_lots(item_id=hid)
        self.assertEqual(len(lots), 2)

        # avg 均价模式平仓 2 件，应生成 1 条均价成本 ¥130.00 的记录并保留 2 件库存
        avg_res = self.db.record_closed_trade_and_update_holding(
            hid, sell_price=200.0, quantity=2, closed_at=now, fee_rate=0.02, close_mode="avg"
        )
        self.assertEqual(len(avg_res["trades"]), 1)
        self.assertAlmostEqual(float(avg_res["trade"]["cost_price"]), 130.0, places=2)
        self.assertEqual(avg_res["remaining_quantity"], 2)

        # 删除剩余批次后持仓自动清理
        rem_lots = self.db.list_holding_lots(item_id=hid)
        del_res = self.db.delete_holding_lot(hid, int(rem_lots[0]["id"]))
        self.assertTrue(del_res["deleted_holding"])
        self.assertIsNone(self.db.get_watchlist_item(hid))


class TestV4F2PortfolioGuard(_TempEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_env()

    def tearDown(self) -> None:
        self._cleanup_temp_env()

    def _seed_sample_pool(self) -> tuple[int, int]:
        closes_a = [100.0 + (i % 7) * 1.5 + i * 0.4 for i in range(60)]
        closes_b = [200.0 + (i % 7) * 3.0 + i * 0.8 for i in range(60)]
        closes_w = [150.0 - (i % 5) * 0.8 + i * 0.35 for i in range(60)]
        pts_a = _make_daily_points(closes_a)
        pts_b = _make_daily_points(closes_b)
        pts_w = _make_daily_points(closes_w)
        now_ts = pts_a[-1]["timestamp"]

        mhn_a = "AK-47 | Green Laminate (Factory New)"
        mhn_b = "M4A1-S | Briefing (Factory New)"
        mhn_w = "Desert Eagle | Light Rail (Factory New)"

        self.db.save_broad("index", {"index": 700.0, "diffYesterday": 2.0, "diffYesterdayRatio": 0.29, "updateTime": now_ts})
        self.db.save_broad("kline_day", {"granularity": "day", "points": _make_daily_points([650.0 + i * 0.8 for i in range(60)])})

        for mhn, pts, px in ((mhn_a, pts_a, closes_a[-1]), (mhn_b, pts_b, closes_b[-1]), (mhn_w, pts_w, closes_w[-1])):
            self.db.save_kline(mhn, "YOUPIN", "day", pts, fetched_at=now_ts)
            self.db.save_price_snapshot(mhn, _make_platforms(px, px * 0.96, px * 1.02), captured_at=now_ts)

        self.db.upsert_skin_metadata(
            [
                {"base_name_en": "AK-47 | Green Laminate", "collections": ["2021 殒命大厦收藏品"], "crates": []},
                {"base_name_en": "M4A1-S | Briefing", "collections": ["2021 殒命大厦收藏品"], "crates": []},
                {"base_name_en": "Desert Eagle | Light Rail", "collections": ["棱彩收藏品"], "crates": ["棱彩武器箱"]},
            ]
        )

        h1 = self.db.upsert_watchlist_item(
            pool="holding",
            label_cn="AK-47 | 绿色层压板 (崭新出厂)",
            market_hash_name=mhn_a,
            cost_price=120.0,
            quantity=30,
            purchased_at=now_ts - 10 * 86400,
        )
        h2 = self.db.upsert_watchlist_item(
            pool="holding",
            label_cn="M4A1消音版 | 简报 (崭新出厂)",
            market_hash_name=mhn_b,
            cost_price=220.0,
            quantity=10,
            purchased_at=now_ts - 10 * 86400,
        )
        self.db.upsert_watchlist_item(
            pool="watch",
            label_cn="沙漠之鹰 | 轻轨 (崭新出厂)",
            market_hash_name=mhn_w,
        )
        return h1, h2

    def test_portfolio_concentration_warnings_and_var(self) -> None:
        self._seed_sample_pool()
        analysis = analyze_market_snapshot(self.db, persist_signals=False)
        res = analyze_portfolio_guard(analysis, self.db, total_capital_cny=10000.0)

        self.assertEqual(res["total_capital_cny"], 10000.0)
        self.assertAlmostEqual(res["occupied_cost_cny"], 5800.0, places=2)
        self.assertAlmostEqual(res["available_cash_cny"], 4200.0, places=2)
        self.assertLess(res["portfolio_t7_var90_pct"], 0.0)
        self.assertGreater(res["portfolio_t7_var90_cny"], 0.0)
        # 2021 殒命大厦收藏品占总资金 58%，必然触发集中度警告
        warn_dims = {w["dimension"] for w in res["warnings"]}
        self.assertIn("同收藏品集中度", warn_dims)
        self.assertIn("单品集中度", warn_dims)
        # 分配方案总金额不得超可用现金
        self.assertLessEqual(res["planned_total_cny"], res["available_cash_cny"] + 1e-6)

    def test_portfolio_empty_and_single_holding_fallback_readonly(self) -> None:
        # 空持仓池不崩溃
        ver_before = self.db.get_write_version()
        analysis_empty = analyze_market_snapshot(self.db, persist_signals=False)
        res_empty = analyze_portfolio_guard(analysis_empty, self.db, total_capital_cny=10000.0)
        self.assertEqual(res_empty["occupied_cost_cny"], 0.0)
        self.assertEqual(res_empty["available_cash_cny"], 10000.0)
        self.assertEqual(res_empty["var_method"], "empty")
        self.assertEqual(self.db.get_write_version(), ver_before)

        # 单持仓降级 VaR90
        pts = _make_daily_points([100.0 + i * 0.5 for i in range(40)])
        mhn = "AK-47 | Green Laminate (Factory New)"
        self.db.save_broad("index", {"index": 700.0, "updateTime": pts[-1]["timestamp"]})
        self.db.save_broad("kline_day", {"granularity": "day", "points": _make_daily_points([650.0 + i * 0.4 for i in range(40)])})
        self.db.save_kline(mhn, "YOUPIN", "day", pts)
        self.db.save_price_snapshot(mhn, _make_platforms(120.0, 116.0, 122.0))
        self.db.upsert_watchlist_item(
            pool="holding", label_cn="绿色层压板", market_hash_name=mhn,
            cost_price=100.0, quantity=5, purchased_at=pts[-1]["timestamp"] - 10 * 86400,
        )
        analysis_single = analyze_market_snapshot(self.db, persist_signals=False)
        res_single = analyze_portfolio_guard(analysis_single, self.db, total_capital_cny=10000.0)
        self.assertEqual(res_single["var_method"], "single_holding_cone")
        self.assertLess(res_single["portfolio_t7_var90_pct"], 0.0)


class TestV4F4QuotaTelemetry(_TempEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_env()
        self.client = SteamDTClient(self.db, env_path=self.env_path)

    def tearDown(self) -> None:
        self._cleanup_temp_env()

    def test_request_json_logs_quota_without_secret_leak(self) -> None:
        ok_resp = mock.Mock(status_code=200, text='{"success": true, "data": {"index": 720}}')
        ok_resp.json.return_value = {"success": True, "data": {"index": 720}}
        ok_resp.raise_for_status.return_value = None

        err_resp = mock.Mock(status_code=429, text="rate limit TEST_SECRET_KEY_9988")

        with mock.patch.object(self.client._get_session(), "request", side_effect=[ok_resp, err_resp]):
            self.client._request_json("GET", "/open/cs2/broad/v1/index")
            with self.assertRaises(SteamDTQuotaError):
                self.client._request_json("GET", "/open/cs2/v1/price/single", params={"marketHashName": "X"})

        summary = self.db.get_quota_summary(days=7)
        self.assertEqual(summary["today_total_calls"], 2)
        self.assertEqual(summary["today_quota_cost"], 2)
        self.assertEqual(summary["today_errors"], 1)
        self.assertEqual(summary["today_quota_errors"], 1)
        # 验证错误日志绝不包含明文 API Key
        for e in summary["recent_errors"]:
            self.assertNotIn("TEST_SECRET_KEY_9988", e.get("error_msg", ""))

    def test_priority_auto_downgrade_skips_low_priority_kline(self) -> None:
        self.db.update_settings(
            {
                "daily_quota_budget": 10,
                "refresh_priority_groups": "核心观察",
                "quota_auto_downgrade": True,
            }
        )
        # 预先写入 8 条今日配额日志，达到 80% 预算阈值
        for _ in range(8):
            self.db.record_api_quota_call("/open/cs2/v1/price/single", quota_cost=1)

        id_hold = self.db.upsert_watchlist_item(
            pool="holding",
            group_name="我的持仓",
            label_cn="持仓标",
            market_hash_name="AK-47 | Green Laminate (Factory New)",
            cost_price=100.0,
            quantity=1,
            purchased_at=int(time.time()),
        )
        id_core = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="核心观察",
            label_cn="核心标",
            market_hash_name="Desert Eagle | Light Rail (Factory New)",
        )
        id_low = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="普通长线",
            label_cn="普通标",
            market_hash_name="FAMAS | Valence (Factory New)",
        )
        self.assertTrue(id_hold and id_core and id_low)

        fetched_klines: List[str] = []
        with (
            mock.patch.object(self.client, "fetch_broad_index", return_value={"index": 700}),
            mock.patch.object(self.client, "fetch_broad_kline", return_value={"points": []}),
            mock.patch.object(
                self.client,
                "fetch_prices_for_items",
                return_value={
                    "AK-47 | Green Laminate (Factory New)": [],
                    "Desert Eagle | Light Rail (Factory New)": [],
                    "FAMAS | Valence (Factory New)": [],
                },
            ),
            mock.patch.object(
                self.client,
                "fetch_item_kline",
                side_effect=lambda mhn, **_kw: fetched_klines.append(mhn) or {"points": []},
            ),
            mock.patch.object(self.client, "fetch_avg_price_7d", return_value={}),
        ):
            res = self.client.refresh_watchlist_items(refresh_mode="incremental")

        self.assertTrue(res["quota_downgraded"])
        self.assertEqual(res["priority_skipped_items"], 1)
        self.assertIn("AK-47 | Green Laminate (Factory New)", fetched_klines)
        self.assertIn("Desert Eagle | Light Rail (Factory New)", fetched_klines)
        self.assertNotIn("FAMAS | Valence (Factory New)", fetched_klines)

    def test_batch_cooldown_and_mcp_quota_telemetry(self) -> None:
        self.assertEqual(self.client.get_batch_cooldown_remaining_sec(), 0.0)
        self.client._save_last_batch_price_call_ts(time.time())
        rem = self.client.get_batch_cooldown_remaining_sec()
        self.assertGreater(rem, 0.0)
        self.assertLessEqual(rem, 62.0)

        mcp_resp = mock.Mock(status_code=200, text=json.dumps({"result": {"content": [{"text": "[]"}]}}))
        mcp_resp.json.return_value = {"result": {"content": [{"text": "[]"}]}}
        mcp_resp.raise_for_status.return_value = None
        with mock.patch.object(self.client._get_session(), "post", return_value=mcp_resp):
            out = self.client.search_items_via_remote_mcp("红线")
            self.assertEqual(out, [])
        q = self.db.get_quota_summary(days=1)
        self.assertEqual(q["today_total_calls"], 1)
        self.assertEqual(q["by_endpoint"][0]["endpoint"], "mcp://search_items")


class TestV4F5WalkForward(_TempEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_env()

    def tearDown(self) -> None:
        self._cleanup_temp_env()

    def _seed_walkforward_db(self, *, override_after_idx: Optional[int] = None) -> List[Dict[str, Any]]:
        closes = [100.0 + i * 0.6 + (4.0 if (i % 15) >= 10 else -1.5) for i in range(90)]
        if override_after_idx is not None:
            for k in range(override_after_idx, len(closes)):
                closes[k] = 9999.0 if k % 2 == 0 else 10.0
        pts = _make_daily_points(closes, start_ts=1750000000, amp=0.01)
        mhn = "AK-47 | Green Laminate (Factory New)"
        self.db.upsert_watchlist_item(pool="watch", label_cn="绿色层压板", market_hash_name=mhn)
        self.db.save_kline(mhn, "YOUPIN", "day", pts)
        self.db.save_broad(
            "kline_day",
            {"granularity": "day", "points": _make_daily_points([600.0 + i * 0.5 for i in range(90)], start_ts=1750000000)},
        )
        return pts

    def test_walkforward_no_lookahead_and_t7_lock_enforced(self) -> None:
        pts = self._seed_walkforward_db()
        res_base = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            lock_days=8,
            min_score_threshold=55.0,
            tp1_pct=8.0,
            stop_loss_pct=10.0,
        )
        self.assertTrue(res_base["available"])
        for tr in res_base["trades"]:
            self.assertGreaterEqual(tr["hold_days"], 8)

        # 验证无未来函数：修改第 50 天之后的全部K线价格，第 50 天及以前的交易开仓与净值必须完全一致
        cutoff_idx = 50
        cutoff_date = res_base["equity_curve"][cutoff_idx - 25]["date"]
        self._seed_walkforward_db(override_after_idx=cutoff_idx + 1)
        res_mut = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            lock_days=8,
            min_score_threshold=55.0,
            tp1_pct=8.0,
            stop_loss_pct=10.0,
        )
        base_prefix_trades = [t for t in res_base["trades"] if t["buy_date"] <= cutoff_date]
        mut_prefix_trades = [t for t in res_mut["trades"] if t["buy_date"] <= cutoff_date]
        self.assertEqual(
            [(t["buy_date"], t["buy_price"]) for t in base_prefix_trades],
            [(t["buy_date"], t["buy_price"]) for t in mut_prefix_trades],
        )

    def test_parameter_grid_and_report_export(self) -> None:
        self._seed_walkforward_db()
        grid_res = run_parameter_grid_sandbox(self.db, base_params={"initial_capital": 10000.0, "min_score_threshold": 55.0})
        self.assertTrue(grid_res["available"])
        self.assertEqual(len(grid_res["comparisons"]), 4)
        md = render_walkforward_report_md(grid_res["best_result"])
        self.assertIn("Walk-Forward", md)
        self.assertNotIn("TEST_SECRET_KEY_9988", md)

    def test_walkforward_insufficient_data_and_stop_priority(self) -> None:
        # 空库优雅降级
        res_empty = run_walkforward_backtest(self.db)
        self.assertFalse(res_empty["available"])
        self.assertIn("观察/持仓池为空", res_empty["reason"])

        # 构造 K 线验证同一根 K 线同时触发止盈与止损时，必须按止损优先成交
        mhn = "Desert Eagle | Light Rail (Factory New)"
        closes = [100.0 + i * 0.4 for i in range(45)]
        pts = _make_daily_points(closes, start_ts=1750000000, amp=0.01)
        # 在最后几根制造巨幅振幅上下影线（low 触发止损、high 触发止盈）
        for k in range(36, 45):
            pts[k]["low"] = round(pts[k]["close"] * 0.70, 4)
            pts[k]["high"] = round(pts[k]["close"] * 1.40, 4)
        self.db.upsert_watchlist_item(pool="watch", label_cn="轻轨", market_hash_name=mhn)
        self.db.save_kline(mhn, "YOUPIN", "day", pts)
        res_sl = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            lock_days=8,
            min_score_threshold=50.0,
            tp1_pct=10.0,
            stop_loss_pct=10.0,
            use_broad_filter=False,
        )
        self.assertTrue(res_sl["available"])
        for tr in res_sl["trades"]:
            self.assertEqual(tr["exit_reason"], "stop_loss")

    def test_walkforward_shared_scoring_horizon_slippage_and_cro_veto(self) -> None:
        from cs2_alpha.strategy import scoring_core, signal_engine

        # 1) 共享打分核一致性：signal_engine 直接复用 scoring_core 同一函数对象
        self.assertIs(signal_engine.HORIZON_PROFILES, scoring_core.HORIZON_PROFILES)
        self.assertIs(signal_engine.evaluate_broad_regime, scoring_core.evaluate_broad_regime)
        self.assertIs(signal_engine._compute_levels, scoring_core.compute_levels)
        self.assertIs(signal_engine._evaluate_four_dimensions, scoring_core.evaluate_four_dimensions)
        self.assertIs(signal_engine._evaluate_cro_veto, scoring_core.evaluate_cro_veto)

        self._seed_walkforward_db()

        # 2) horizon 真实驱动持仓上限、ATR 动态止盈止损与 K 线长短周期权重
        res_short = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            horizon="short",
            min_score_threshold=55.0,
        )
        res_mid = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            horizon="mid",
            min_score_threshold=55.0,
        )
        self.assertTrue(res_short["available"])
        self.assertTrue(res_mid["available"])
        self.assertEqual(res_short["params"]["horizon"], "short")
        self.assertEqual(res_mid["params"]["horizon"], "mid")
        self.assertEqual(res_short["params"]["max_hold_days"], 14)
        self.assertEqual(res_mid["params"]["max_hold_days"], 50)
        self.assertTrue(res_short["params"]["use_atr_levels"])
        self.assertTrue(res_mid["params"]["use_atr_levels"])
        self.assertNotEqual(res_short["params"]["tp1_pct"], res_mid["params"]["tp1_pct"])

        # 3) 点差与成交滑点双边冲击成本建模：高滑点/点差严格压低成交净收益
        res_zero_cost = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            horizon="swing",
            min_score_threshold=55.0,
            tp1_pct=8.0,
            stop_loss_pct=10.0,
            use_broad_filter=False,
            spread_pct=0.0,
            slippage_pct=0.0,
        )
        res_high_cost = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            horizon="swing",
            min_score_threshold=55.0,
            tp1_pct=8.0,
            stop_loss_pct=10.0,
            use_broad_filter=False,
            spread_pct=3.0,
            slippage_pct=1.0,
        )
        self.assertTrue(res_zero_cost["available"] and res_high_cost["available"])
        self.assertGreater(res_zero_cost["trades_count"], 0)
        self.assertGreater(res_high_cost["trades_count"], 0)
        self.assertGreater(res_zero_cost["final_equity"], res_high_cost["final_equity"])

        # 4) CRO 价差过宽一票否决（spread_pct > 8.0%）即使关闭大盘滤网也应拦截全部开仓
        res_vetoed = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            horizon="swing",
            min_score_threshold=50.0,
            use_broad_filter=False,
            spread_pct=9.0,
        )
        self.assertTrue(res_vetoed["available"])
        self.assertEqual(res_vetoed["trades_count"], 0)
        self.assertEqual(res_vetoed["open_positions_count"], 0)


class TestV4F7F8EventsBackupAndAPI(_TempEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_temp_env()

    def tearDown(self) -> None:
        self._cleanup_temp_env()

    def test_builtin_events_seeded_once_and_crud(self) -> None:
        events = self.db.list_market_events()
        self.assertEqual(len(events), len(BUILTIN_MARKET_EVENTS))
        first_id = events[0]["id"]
        self.assertTrue(self.db.delete_market_event(first_id))

        # 重启建库（再次 init_schema）不得把用户已删除的内置事件复活
        db2 = Database(self.db_path)
        try:
            events_after = db2.list_market_events()
            self.assertEqual(len(events_after), len(BUILTIN_MARKET_EVENTS) - 1)
        finally:
            db2.close()

        custom_ev = self.db.add_market_event("2026-12-25", "测试事件", category="custom", impact_note="备注")
        self.assertEqual(custom_ev["title"], "测试事件")
        # 同日期+标题幂等更新备注不重复插入
        dup_ev = self.db.add_market_event("2026-12-25", "测试事件", category="major", impact_note="更新备注")
        self.assertEqual(dup_ev["id"], custom_ev["id"])
        self.assertEqual(dup_ev["impact_note"], "更新备注")
        majors = self.db.list_market_events(category="major")
        self.assertTrue(any(e["id"] == custom_ev["id"] for e in majors))
        with self.assertRaises(ValueError):
            self.db.add_market_event("2026/12/25", "非法日期")

    def test_sanitized_backup_excludes_secrets_and_restores_atomically(self) -> None:
        self.db.update_settings(
            {
                "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/SUPER_SECRET_HOOK_TOKEN",
                "proxy_url": "http://user:SUPER_PROXY_PASS@127.0.0.1:7897",
                "daily_quota_budget": 350,
            }
        )
        wid = self.db.upsert_watchlist_item(
            pool="holding",
            label_cn="AK-47 | 绿色层压板 (崭新出厂)",
            market_hash_name="AK-47 | Green Laminate (Factory New)",
            cost_price=300.0,
            quantity=2,
            purchased_at=1790000000,
        )
        self.db.add_holding_lot(wid, cost_price=280.0, quantity=1, purchased_at=1790086400)

        backup_obj = self.db.export_sanitized_backup()
        dumped = json.dumps(backup_obj, ensure_ascii=False)
        self.assertNotIn("SUPER_SECRET_HOOK_TOKEN", dumped)
        self.assertNotIn("SUPER_PROXY_PASS", dumped)
        self.assertNotIn("TEST_SECRET_KEY_9988", dumped)
        self.assertNotIn("webhook_url", backup_obj["settings"])
        self.assertNotIn("proxy_url", backup_obj["settings"])
        self.assertEqual(backup_obj["settings"]["daily_quota_budget"], "350")

        # 清空 watchlist 并用恢复接口还原，且原本地密钥与代理不能被抹除
        self.db.delete_watchlist_item(wid)
        self.assertEqual(len(self.db.list_watchlist()), 0)

        restore_res = self.db.restore_sanitized_backup(backup_obj)
        self.assertTrue(restore_res["ok"])
        self.assertEqual(restore_res["restored_counts"]["watchlist"], 1)
        self.assertEqual(restore_res["restored_counts"]["holding_lots"], 2)
        self.assertTrue(Path(restore_res["pre_restore_backup"]).exists())

        cur_settings = self.db.get_settings()
        self.assertEqual(
            cur_settings["webhook_url"],
            "https://open.feishu.cn/open-apis/bot/v2/hook/SUPER_SECRET_HOOK_TOKEN",
        )
        self.assertEqual(cur_settings["proxy_url"], "http://user:SUPER_PROXY_PASS@127.0.0.1:7897")

    def test_server_v4_routes_end_to_end(self) -> None:
        closes = [100.0 + i * 0.5 + (3.0 if i % 10 >= 6 else -1.0) for i in range(60)]
        pts = _make_daily_points(closes)
        mhn = "AK-47 | Green Laminate (Factory New)"
        self.db.save_broad("index", {"index": 750.0, "diffYesterday": 1.5, "diffYesterdayRatio": 0.2, "updateTime": pts[-1]["timestamp"]})
        self.db.save_broad("kline_day", {"granularity": "day", "points": _make_daily_points([700.0 + i * 0.5 for i in range(60)])})
        self.db.save_kline(mhn, "YOUPIN", "day", pts)
        self.db.save_price_snapshot(mhn, _make_platforms(120.0, 116.0, 122.0))
        hid = self.db.upsert_watchlist_item(
            pool="holding",
            label_cn="AK-47 | 绿色层压板 (崭新出厂)",
            market_hash_name=mhn,
            cost_price=100.0,
            quantity=1,
            purchased_at=pts[-1]["timestamp"] - 10 * 86400,
        )
        self.db.update_settings({"webhook_url": "https://example.com/hook/SECRET_12345"})
        self.db.close()

        app = create_app(db_path=self.db_path, env_path=self.env_path, reports_dir=self.reports_dir)
        with TestClient(app) as client:
            # 1. Dashboard 含 market_events & quota_badge，且绝不泄露密钥
            r_dash = client.get("/api/dashboard")
            self.assertEqual(r_dash.status_code, 200)
            dash_json = r_dash.json()
            self.assertIn("market_events", dash_json)
            self.assertIn("quota_badge", dash_json)
            self.assertNotIn("SECRET_12345", r_dash.text)

            # 2. F1 Lots CRUD + Close
            r_add_lot = client.post(
                f"/api/holdings/{hid}/lots",
                json={"cost_price": 110.0, "quantity": 2, "purchased_at": pts[-1]["timestamp"] - 86400},
            )
            self.assertEqual(r_add_lot.status_code, 200)
            lot2_id = r_add_lot.json()["lot"]["id"]

            r_lots = client.get(f"/api/holdings/{hid}/lots")
            self.assertEqual(r_lots.status_code, 200)
            self.assertEqual(len(r_lots.json()["lots"]), 2)

            # 3. F2 Portfolio
            r_pf = client.get("/api/portfolio?total_capital=15000")
            self.assertEqual(r_pf.status_code, 200)
            self.assertEqual(r_pf.json()["total_capital_cny"], 15000.0)

            # 4. F4 Quota
            r_q = client.get("/api/quota?days=7")
            self.assertEqual(r_q.status_code, 200)
            self.assertIn("daily_quota_budget", r_q.json())

            # 5. F5 Backtest
            r_bt = client.post("/api/backtest/walkforward", json={"initial_capital": 10000, "min_score_threshold": 55, "grid": True})
            self.assertEqual(r_bt.status_code, 200)
            self.assertIn("comparisons", r_bt.json())

            r_bt_exp = client.post("/api/backtest/export", json={"initial_capital": 10000, "min_score_threshold": 55})
            self.assertEqual(r_bt_exp.status_code, 200)
            self.assertNotIn("TEST_SECRET_KEY_9988", r_bt_exp.text)

            # 6. F7 Events CRUD
            r_ev_add = client.post(
                "/api/events/calendar",
                json={"event_date": "2026-11-11", "title": "测试节点", "category": "custom"},
            )
            self.assertEqual(r_ev_add.status_code, 200)
            ev_id = r_ev_add.json()["event"]["id"]
            r_ev_del = client.delete(f"/api/events/calendar/{ev_id}")
            self.assertEqual(r_ev_del.status_code, 200)

            # 7. F8 Backup ZIP & Restore
            r_zip = client.get("/api/admin/backup?format=zip")
            self.assertEqual(r_zip.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(r_zip.content), mode="r") as zf:
                self.assertIn("backup.json", zf.namelist())
                self.assertIn("manifest.json", zf.namelist())
                b_txt = zf.read("backup.json").decode("utf-8")
                self.assertNotIn("SECRET_12345", b_txt)
                self.assertNotIn("TEST_SECRET_KEY_9988", b_txt)

            # 删除一个批次后用 ZIP 恢复，验证还原
            r_del_lot = client.delete(f"/api/holdings/{hid}/lots/{lot2_id}")
            self.assertEqual(r_del_lot.status_code, 200)
            r_restore = client.post(
                "/api/admin/restore",
                content=r_zip.content,
                headers={"Content-Type": "application/zip"},
            )
            self.assertEqual(r_restore.status_code, 200)
            self.assertEqual(r_restore.json()["restored_counts"]["holding_lots"], 2)

            # 8. JSON 备份与损坏 SHA-256 校验拦截 + 非法参数 400 防护
            r_json_bk = client.get("/api/admin/backup?format=json")
            self.assertEqual(r_json_bk.status_code, 200)
            self.assertNotIn("SECRET_12345", r_json_bk.text)

            bad_buf = io.BytesIO()
            with zipfile.ZipFile(bad_buf, mode="w") as zf:
                zf.writestr("backup.json", r_json_bk.text)
                zf.writestr("manifest.json", json.dumps({"backup_sha256": "0" * 64}))
            r_bad_zip = client.post(
                "/api/admin/restore",
                content=bad_buf.getvalue(),
                headers={"Content-Type": "application/zip"},
            )
            self.assertEqual(r_bad_zip.status_code, 400)
            self.assertEqual(client.get("/api/portfolio?total_capital=-100").status_code, 400)
            self.assertEqual(client.get("/api/quota?days=99").status_code, 400)
            self.assertEqual(client.post("/api/backtest/walkforward", json={"lock_days": 3}).status_code, 400)

            # 9. 托盘模块可正常导入（不实际启动 GUI）
            import cs2_alpha.tray as tray_mod

            self.assertTrue(callable(tray_mod.run_tray))

    def test_cli_v4_commands_smoke(self) -> None:
        self._seed_cli_sample()
        self.db.close()

        for argv in (
            ["--db-path", str(self.db_path), "--env-path", str(self.env_path), "portfolio", "--capital", "12000"],
            ["--db-path", str(self.db_path), "--env-path", str(self.env_path), "quota", "--days", "7"],
            ["--db-path", str(self.db_path), "--env-path", str(self.env_path), "events", "list"],
            ["--db-path", str(self.db_path), "--env-path", str(self.env_path), "backtest", "--min-score", "55"],
            [
                "--db-path",
                str(self.db_path),
                "--env-path",
                str(self.env_path),
                "backup",
                "--output",
                str(self.tmp_path / "cli_bk.zip"),
            ],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(argv)
            self.assertEqual(rc, 0, msg=f"CLI 失败: {argv}")
        self.assertTrue((self.tmp_path / "cli_bk.zip").exists())

    def _seed_cli_sample(self) -> None:
        pts = _make_daily_points([100.0 + i * 0.5 for i in range(60)])
        mhn = "AK-47 | Green Laminate (Factory New)"
        self.db.save_broad("index", {"index": 720.0, "updateTime": pts[-1]["timestamp"]})
        self.db.save_broad("kline_day", {"granularity": "day", "points": _make_daily_points([650.0 + i * 0.4 for i in range(60)])})
        self.db.save_kline(mhn, "YOUPIN", "day", pts)
        self.db.save_price_snapshot(mhn, _make_platforms(120.0, 116.0, 122.0))
        self.db.upsert_watchlist_item(
            pool="holding",
            label_cn="AK-47 | 绿色层压板 (崭新出厂)",
            market_hash_name=mhn,
            cost_price=105.0,
            quantity=2,
            purchased_at=pts[-1]["timestamp"] - 10 * 86400,
        )


class TestV41AuditFixes(_TempEnvMixin, unittest.TestCase):
    """复审修复回归测试：网络熔断与零配额记账、组合字典桶与真实VaR90、零凯利不强配、回测ATR锚点与365夏普、太平洋夏令时边界。"""

    def setUp(self) -> None:
        self._init_temp_env()

    def tearDown(self) -> None:
        self._cleanup_temp_env()

    def test_network_error_circuit_breaker_and_zero_quota_cost(self) -> None:
        import requests

        client = SteamDTClient(self.db, env_path=self.env_path)
        now_ts = int(time.time())
        pts = _make_daily_points([100.0 + i for i in range(15)])

        # 写入 6 款自选且均带旧缓存（验证即使有缓存，刷新模式也不会静默吞掉网络异常并遍历全部饰品）
        self.db.save_broad("index", {"broadMarketIndex": 700.0, "updateTime": now_ts - 99999}, fetched_at=now_ts - 99999)
        for idx in range(6):
            mhn = f"AK-47 | Skin {idx} (Factory New)"
            self.db.upsert_watchlist_item(pool="watch", label_cn=f"测试饰品{idx}", market_hash_name=mhn)
            self.db.save_kline(mhn, "YOUPIN", "day", pts, fetched_at=now_ts - 99999)

        with (
            mock.patch("cs2_alpha.data.steamdt_client.time.sleep"),
            mock.patch.object(
                client._get_session(),
                "request",
                side_effect=requests.exceptions.SSLError("EOF occurred in violation of protocol"),
            ) as req_mock,
        ):
            res = client.refresh_watchlist_items(refresh_mode="full")

        self.assertTrue(res["network_error"])
        self.assertFalse(res["quota_exceeded"])
        self.assertEqual(res["refreshed"], 0)
        # 大盘 2 次 + 盘口 2 次即触发熔断（<=4 次请求），绝不会继续遍历 6 款饰品的 K 线和均价
        self.assertLessEqual(req_mock.call_count, 4)

        summary = self.db.get_quota_summary(days=1)
        self.assertEqual(summary["today_quota_cost"], 0)
        self.assertGreater(summary["today_errors"], 0)

    def test_portfolio_dict_buckets_t7_var90_and_zero_kelly_guard(self) -> None:
        from cs2_alpha.strategy.portfolio import _extract_buckets

        col_n, crate_n, weapon_n = _extract_buckets(
            {
                "market_hash_name": "AK-47 | Eye of Horus (Factory New)",
                "skin_meta": {
                    "collections": [{"id": "col-anubis", "name": "阿努比斯收藏品"}],
                    "crates": [{"id": "cr-1", "name": "裂空武器箱"}],
                    "is_collection_only": False,
                },
            }
        )
        self.assertEqual(col_n, "阿努比斯收藏品")
        self.assertEqual(crate_n, "裂空武器箱")
        self.assertEqual(weapon_n, "AK-47")

        # 单持仓必须读取 prob_cone.t7_var90_pct，而非回落硬编码 -12.0
        fake_analysis = {
            "settings": {"fee_rate": 0.02, "fee_cap_cny": 0.0, "horizon": "swing"},
            "fee_rate": 0.02,
            "fee_cap_cny": 0.0,
            "horizon": "swing",
            "holdings": [
                {
                    "id": 1,
                    "label_cn": "荷鲁斯之眼",
                    "market_hash_name": "AK-47 | Eye of Horus (Factory New)",
                    "current_price": 2000.0,
                    "holding": {"quantity": 1, "cost_price": 1500.0},
                    "skin_meta": {
                        "collections": [{"id": "col-anubis", "name": "阿努比斯收藏品"}],
                        "crates": [],
                        "is_collection_only": True,
                    },
                    "prob_cone": {"t7_var90_pct": -6.42},
                }
            ],
            "watchlist": [
                {
                    "id": 2,
                    "label_cn": "轻轨沙鹰",
                    "market_hash_name": "Desert Eagle | Light Rail (Factory New)",
                    "total_score": 78.0,
                    "signal_label": "建议分批低吸",
                    "data_insufficient": False,
                    "risk_veto": {"triggered": False},
                    "levels": {"entry_anchor": 100.0, "t1_price": 115.0, "stop_loss": 92.0, "net_rr_ratio": 1.6},
                    "skin_meta": {"collections": [{"id": "col-p", "name": "棱彩收藏品"}], "crates": []},
                }
            ],
        }
        # 当半凯利明确返回 recommended_amount=0 时，绝不能强行分配仓位
        with mock.patch("cs2_alpha.strategy.portfolio.calculate_position_size", return_value={"recommended_amount": 0.0}):
            res = analyze_portfolio_guard(fake_analysis, self.db, total_capital_cny=10000.0)

        self.assertEqual(res["var_method"], "single_holding_cone")
        self.assertAlmostEqual(res["portfolio_t7_var90_pct"], -6.42, places=2)
        self.assertEqual(res["concentrations"]["by_collection"][0]["name"], "阿努比斯收藏品")
        # 按当前市值 2000 / 10000 = 20.0% 计算集中度，而非历史成本 15%
        self.assertAlmostEqual(res["concentrations"]["by_item"][0]["weight_pct"], 20.0, places=2)
        self.assertEqual(res["allocation_plan"], [])
        self.assertEqual(res["planned_total_cny"], 0.0)

    def test_walkforward_atr_anchored_on_buy_price_and_365_sharpe(self) -> None:
        import math
        import numpy as np

        # 构造温和上升 + 周期波动序列，验证 ATR 止盈必在净保本线之上且夏普按 sqrt(365) 年化
        closes = [100.0 * (1.0 + 0.0045 * i + 0.03 * math.sin(i / 4.0)) for i in range(95)]
        pts = _make_daily_points(closes)
        mhn = "AK-47 | Green Laminate (Factory New)"
        self.db.save_broad("kline_day", {"granularity": "day", "points": _make_daily_points([650.0 + i * 0.6 for i in range(95)])})
        self.db.save_kline(mhn, "YOUPIN", "day", pts)
        self.db.upsert_watchlist_item(pool="watch", label_cn="绿色层压板", market_hash_name=mhn)

        res = run_walkforward_backtest(
            self.db,
            initial_capital=10000.0,
            horizon="swing",
            fee_rate=0.02,
            spread_pct=2.0,
            slippage_pct=1.0,
            min_score_threshold=50.0,
            use_atr_levels=True,
        )
        self.assertTrue(res["available"])
        for t in res["trades"]:
            if t["exit_reason"] == "take_profit":
                self.assertGreater(t["net_pnl_cny"], 0.0, "ATR 止盈单不得在净保本线以下平仓亏损")

        if res["sharpe_ratio"] is not None:
            eqs = [pt["equity"] for pt in res["equity_curve"]]
            prev = 10000.0
            d_rets = []
            for eq in eqs:
                d_rets.append((eq - prev) / prev)
                prev = eq
            expected_sharpe = round(float(np.mean(d_rets)) / float(np.std(d_rets, ddof=1)) * math.sqrt(365.0), 2)
            self.assertAlmostEqual(res["sharpe_ratio"], expected_sharpe, places=2)

    def test_pacific_fallback_tz_dst_transitions_and_fold(self) -> None:
        from datetime import datetime, timezone
        from cs2_alpha.strategy.holding_state import _USPacificFallbackTZ

        tz = _USPacificFallbackTZ()
        # 2026年春季夏令时切换：3月第2个周日 2026-03-08 10:00:00 UTC (02:00 PST -> 03:00 PDT)
        before_spring = datetime(2026, 3, 8, 9, 59, 59, tzinfo=timezone.utc).astimezone(tz)
        at_spring = datetime(2026, 3, 8, 10, 0, 0, tzinfo=timezone.utc).astimezone(tz)
        self.assertEqual((before_spring.hour, before_spring.tzname()), (1, "PST"))
        self.assertEqual((at_spring.hour, at_spring.tzname()), (3, "PDT"))

        # 2026年秋季冬令时切换：11月第1个周日 2026-11-01 09:00:00 UTC (02:00 PDT -> 01:00 PST)
        fall_pdt_ts = int(datetime(2026, 11, 1, 8, 30, 0, tzinfo=timezone.utc).timestamp())
        fall_pst_ts = int(datetime(2026, 11, 1, 9, 30, 0, tzinfo=timezone.utc).timestamp())
        dt_pdt = datetime.fromtimestamp(fall_pdt_ts, tz=tz)
        dt_pst = datetime.fromtimestamp(fall_pst_ts, tz=tz)
        self.assertEqual((dt_pdt.hour, dt_pdt.minute, dt_pdt.fold, dt_pdt.tzname()), (1, 30, 0, "PDT"))
        self.assertEqual((dt_pst.hour, dt_pst.minute, dt_pst.fold, dt_pst.tzname()), (1, 30, 1, "PST"))
        self.assertEqual(int(dt_pdt.timestamp()), fall_pdt_ts)
        self.assertEqual(int(dt_pst.timestamp()), fall_pst_ts)

    def test_frontend_refresh_timeout_and_incremental_contract(self) -> None:
        from cs2_alpha.server import STATIC_DIR

        api_js = (STATIC_DIR / "js" / "api.js").read_text(encoding="utf-8")
        main_js = (STATIC_DIR / "js" / "main.js").read_text(encoding="utf-8")
        self.assertIn("AbortController", api_js)
        self.assertIn("timeoutMs", api_js)
        self.assertIn('mode: "incremental"', main_js)
        self.assertIn("res.network_error", main_js)
