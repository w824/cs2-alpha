"""V2.0 M4 测试：Half-Kelly 仓位计算器、平仓复盘账本与历史信号 7D/14D 事后验证。"""

from __future__ import annotations

import gc
import json
import math
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from starlette.testclient import TestClient

from cs2_alpha.data.db import BASE_DIR, Database
from cs2_alpha.launcher import is_cs2_alpha_running
from cs2_alpha.strategy import signal_engine
from cs2_alpha.strategy.ledger import build_ledger_payload, evaluate_signal_history
from cs2_alpha.strategy.position import calculate_position_size


def _make_daily_points(closes: List[float], *, start_ts: int = 1790000000) -> List[Dict[str, Any]]:
    pts: List[Dict[str, Any]] = []
    for idx, c in enumerate(closes):
        o = closes[idx - 1] if idx > 0 else c
        pts.append(
            {
                "timestamp": start_ts + idx * 86400,
                "open": round(o, 4),
                "close": round(c, 4),
                "high": round(max(o, c) * 1.015, 4),
                "low": round(min(o, c) * 0.985, 4),
            }
        )
    return pts


def _make_platforms(yp_sell: float = 120.0, yp_bid: float = 117.5) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "3001",
            "sellPrice": yp_sell,
            "sellCount": 260,
            "biddingPrice": yp_bid,
            "biddingCount": 48,
            "updateTime": 1798478000,
        },
        {
            "platform": "BUFF",
            "platformItemId": "3002",
            "sellPrice": round(yp_sell * 1.01, 2),
            "sellCount": 140,
            "biddingPrice": round(yp_sell * 0.96, 2),
            "biddingCount": 22,
            "updateTime": 1798478000,
        },
        {
            "platform": "C5",
            "platformItemId": "3003",
            "sellPrice": round(yp_sell * 1.02, 2),
            "sellCount": 80,
            "biddingPrice": round(yp_sell * 1.25, 2),
            "biddingCount": 10,
            "updateTime": 1798478000,
        },
    ]


def _assert_no_nan_or_inf(testcase: unittest.TestCase, obj: Any, path: str = "root") -> None:
    if isinstance(obj, float):
        testcase.assertTrue(math.isfinite(obj), f"{path} 出现非有限浮点值: {obj}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_nan_or_inf(testcase, v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _assert_no_nan_or_inf(testcase, v, f"{path}[{i}]")


class TestV2LedgerAndPosition(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "v2_ledger.db"
        self.env_path = self.tmp_dir / ".env"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"STEAMDT_API_KEY": "", "YOUPIN_FEE_RATE": "", "WEBHOOK_URL": ""},
            clear=False,
        )
        self.env_patch.start()

        root_env = BASE_DIR / ".env"
        self.root_env_snapshot: Optional[object] = None
        if root_env.exists():
            try:
                self.root_env_snapshot = ("text", root_env.read_text(encoding="utf-8"))
            except PermissionError:
                st = root_env.stat()
                self.root_env_snapshot = ("stat", st.st_mtime_ns, st.st_size)
        self.root_db_mtime = (
            (BASE_DIR / "data" / "cs2_alpha.db").stat().st_mtime_ns
            if (BASE_DIR / "data" / "cs2_alpha.db").exists()
            else None
        )

        db = Database(self.db_path)
        try:
            db.set_meta("youpin_seed_bundle_applied", "1")
            db.save_broad(
                "index",
                {
                    "broadMarketIndex": 745.0,
                    "updateTime": 1798478000,
                    "diffYesterday": 2.0,
                    "diffYesterdayRatio": 0.27,
                    "historyMarketIndexList": [[1798470000, 742.0], [1798478000, 745.0]],
                },
            )
            db.save_broad(
                "kline_day",
                {
                    "granularity": "day",
                    "points": _make_daily_points([700.0 + i * 1.5 for i in range(25)]),
                    "summary": {},
                },
            )

            closes = [100.0 + i * 0.35 + (1.0 if i % 6 == 0 else -0.2) for i in range(70)]
            self.watch_id = db.upsert_watchlist_item(
                pool="watch",
                group_name="主力观察",
                label_cn="AK-47 | 绿色层压板 (崭新出厂)",
                market_hash_name="AK-47 | Green Laminate (Factory New)",
            )
            db.save_kline("AK-47 | Green Laminate (Factory New)", "YOUPIN", "day", _make_daily_points(closes))
            db.save_price_snapshot(
                "AK-47 | Green Laminate (Factory New)",
                _make_platforms(yp_sell=closes[-1], yp_bid=closes[-1] * 0.985),
                avg_7d={"avgPrice": round(closes[-1], 2), "dataList": []},
            )

            self.empty_watch_id = db.upsert_watchlist_item(
                pool="watch",
                group_name="缺失",
                label_cn="缺失K线测试标的",
                market_hash_name="Item | EmptyData (Factory New)",
            )
        finally:
            db.close()

        from cs2_alpha.server import create_app

        self.app = create_app(db_path=self.db_path, env_path=self.env_path)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        try:
            if self.client is not None:
                self.client.close()
        finally:
            self.client = None
            self.app = None
            self.env_patch.stop()
            root_env = BASE_DIR / ".env"
            if self.root_env_snapshot is not None and root_env.exists():
                kind = self.root_env_snapshot[0]
                if kind == "text":
                    self.assertEqual(root_env.read_text(encoding="utf-8"), self.root_env_snapshot[1])
                else:
                    st = root_env.stat()
                    self.assertEqual((st.st_mtime_ns, st.st_size), self.root_env_snapshot[1:])
            elif self.root_env_snapshot is None:
                self.assertFalse(root_env.exists())
            if (
                not is_cs2_alpha_running("127.0.0.1", 8765, timeout=0.3)
                and self.root_db_mtime is not None
                and (BASE_DIR / "data" / "cs2_alpha.db").exists()
            ):
                self.assertEqual((BASE_DIR / "data" / "cs2_alpha.db").stat().st_mtime_ns, self.root_db_mtime)
            gc.collect()
            self._tmp.cleanup()

    def test_position_size_unit_and_api_boundaries(self) -> None:
        # 1) 算法纯函数边界测试
        healthy_item: Dict[str, Any] = {
            "id": 1,
            "label_cn": "AK-47 | 绿色层压板 (崭新出厂)",
            "data_insufficient": False,
            "risk_veto": {"triggered": False},
            "levels": {
                "buy_low": 95.0,
                "buy_high": 105.0,
                "entry_anchor": 100.0,
                "stop_loss": 88.0,
                "stop_loss_net_pct": -13.76,
                "t1_price": 122.0,
                "t1_net_pct": 19.56,
                "t2_price": 135.0,
                "net_rr_ratio": 1.42,
            },
            "prob_cone": {
                "available": True,
                "prob_t7_net_profit_pct": 68.0,
                "prob_unlock_hit_t1_pct": 56.0,
                "t7_var90_pct": -15.0,
            },
            "backtest_t7": {"trades_count": 5, "win_rate_pct": 70.0},
        }

        pos = calculate_position_size(healthy_item, budget=5000.0, max_risk_pct=5.0, fee_rate=0.02, horizon="swing")
        _assert_no_nan_or_inf(self, pos)
        self.assertGreater(pos["recommended_qty"], 0)
        self.assertGreater(pos["recommended_amount"], 0.0)
        self.assertLessEqual(pos["recommended_amount"], 5000.0)
        self.assertLessEqual(pos["recommended_amount"], 5000.0 * 0.35 + 105.0)
        self.assertGreaterEqual(len(pos["tranches"]), 1)
        self.assertEqual(pos["tranches"][0]["batch"], "第一批底仓")
        self.assertEqual(pos["tranches"][0]["bid_price"], 105.0)
        if len(pos["tranches"]) == 2:
            self.assertEqual(pos["tranches"][1]["batch"], "第二批补仓")
            self.assertEqual(pos["tranches"][1]["bid_price"], 95.0)
        self.assertGreater(pos["expected_t1_net_profit_cny"], 0.0)
        self.assertGreater(pos["expected_t2_net_profit_cny"], pos["expected_t1_net_profit_cny"])
        self.assertLess(pos["t7_worst_drawdown_cny"], 0.0)

        # CRO 一票否决强制封顶 0
        vetoed_item = {**healthy_item, "risk_veto": {"triggered": True, "verdict": "在售少高控盘"}}
        pos_veto = calculate_position_size(vetoed_item, budget=5000.0, max_risk_pct=5.0)
        self.assertTrue(pos_veto["risk_veto_triggered"])
        self.assertEqual(pos_veto["recommended_qty"], 0)
        self.assertEqual(pos_veto["recommended_amount"], 0.0)
        self.assertEqual(pos_veto["tranches"], [])
        self.assertEqual(pos_veto["t7_worst_drawdown_cny"], 0.0)

        # 负期望：胜率低 + 赔率低 -> Half-Kelly = 0 -> 建议 0 件
        neg_exp_item = {
            **healthy_item,
            "levels": {**healthy_item["levels"], "t1_net_pct": 2.0, "net_rr_ratio": 0.25},
            "prob_cone": {"available": True, "prob_t7_net_profit_pct": 25.0, "prob_unlock_hit_t1_pct": 15.0},
            "backtest_t7": {"trades_count": 0},
        }
        pos_neg = calculate_position_size(neg_exp_item, budget=5000.0, max_risk_pct=5.0)
        self.assertEqual(pos_neg["half_kelly_pct"], 0.0)
        self.assertEqual(pos_neg["recommended_qty"], 0)
        self.assertEqual(pos_neg["tranches"], [])

        # 单件超预算防超支收敛：entry_anchor=100 <= budget=103 < buy_high=105
        # 原本 floor(target/100)=1，但第一批按 buy_high=105 挂单会超出预算 103，必须收敛至 0 件！
        pos_tight_budget = calculate_position_size(
            {
                **healthy_item,
                "levels": {**healthy_item["levels"], "buy_low": 95.0, "buy_high": 105.0, "entry_anchor": 100.0},
            },
            budget=103.0,
            max_risk_pct=100.0,
        )
        self.assertEqual(pos_tight_budget["recommended_qty"], 0)
        self.assertEqual(pos_tight_budget["recommended_amount"], 0.0)
        self.assertEqual(pos_tight_budget["tranches"], [])

        # data_insufficient 安全降级
        pos_empty = calculate_position_size(
            {"id": 9, "label_cn": "空", "data_insufficient": True, "levels": {}},
            budget=5000.0,
        )
        self.assertEqual(pos_empty["recommended_qty"], 0)
        self.assertEqual(pos_empty["recommended_amount"], 0.0)
        self.assertEqual(pos_empty["tranches"], [])
        self.assertEqual(pos_empty["t7_worst_drawdown_cny"], 0.0)

        # 2) POST /api/position-size 路由校验
        self.assertEqual(
            self.client.post("/api/position-size", json={"item_id": 999999, "budget": 5000}).status_code, 404
        )
        self.assertEqual(
            self.client.post("/api/position-size", json={"item_id": 0, "budget": 5000}).status_code, 404
        )
        for bad_body in [
            {"item_id": self.watch_id, "budget": 0},
            {"item_id": self.watch_id, "budget": -100},
            {"item_id": self.watch_id, "budget": 5000, "max_risk_pct": 0},
            {"item_id": self.watch_id, "budget": 5000, "max_risk_pct": 101},
            {"item_id": self.watch_id, "budget": 5000, "horizon": "invalid_h"},
        ]:
            with self.subTest(bad_body=bad_body):
                self.assertEqual(self.client.post("/api/position-size", json=bad_body).status_code, 400)

        r_ok = self.client.post(
            "/api/position-size",
            json={"item_id": self.watch_id, "budget": 5000.0, "max_risk_pct": 5.0, "horizon": "swing"},
        )
        self.assertEqual(r_ok.status_code, 200)
        r_ok_json = r_ok.json()
        self.assertEqual(r_ok_json["item_id"], self.watch_id)
        _assert_no_nan_or_inf(self, r_ok_json)

        # 数据不足标的接口同样安全 200 降级为 0 件
        r_insuff = self.client.post(
            "/api/position-size",
            json={"item_id": self.empty_watch_id, "budget": 5000.0},
        )
        self.assertEqual(r_insuff.status_code, 200)
        self.assertEqual(r_insuff.json()["recommended_qty"], 0)

    def test_close_holding_partial_full_validation_and_ledger_metrics(self) -> None:
        # 1) 空账本基线校验
        r_ledger0 = self.client.get("/api/ledger")
        self.assertEqual(r_ledger0.status_code, 200)
        l0 = r_ledger0.json()
        self.assertEqual(l0["summary"]["total_trades"], 0)
        self.assertEqual(l0["summary"]["win_rate_pct"], 0.0)
        self.assertEqual(l0["summary"]["realized_net_pnl"], 0.0)
        self.assertEqual(l0["summary"]["profit_factor"], 0.0)
        self.assertIsNone(l0["summary"]["sharpe_ratio"])
        self.assertIsNone(l0["summary"]["sortino_ratio"])
        self.assertEqual(l0["summary"]["max_drawdown_cny"], 0.0)
        self.assertEqual(l0["summary"]["max_drawdown_pct"], 0.0)
        self.assertEqual(l0["equity_curve"], [])
        _assert_no_nan_or_inf(self, l0)

        # 2) 非法平仓校验：404 缺项、400 非持仓
        self.assertEqual(self.client.post("/api/holdings/999999/close", json={"sell_price": 120.0}).status_code, 404)
        self.assertEqual(
            self.client.post(f"/api/holdings/{self.watch_id}/close", json={"sell_price": 120.0}).status_code, 400
        )

        # 3) 导入两条持仓：一条含明确 purchased_at，一条 purchased_at=None（测试兜底 hold_days=0.0）
        base_ts = int(time.time()) - 20 * 86400
        r_imp = self.client.post(
            "/api/items/import",
            json={
                "items": [
                    {
                        "pool": "holding",
                        "label_cn": "持仓甲",
                        "market_hash_name": "AK-47 | Green Laminate (Factory New)",
                        "cost_price": 100.0,
                        "quantity": 3,
                        "purchased_at": base_ts,
                    },
                    {
                        "pool": "holding",
                        "label_cn": "持仓乙无买入时间",
                        "market_hash_name": "Desert Eagle | Light Rail (Factory New)",
                        "cost_price": 50.0,
                        "quantity": 1,
                    },
                ],
                "auto_fetch": False,
            },
        )
        self.assertEqual(r_imp.status_code, 200)
        hid1, hid2 = r_imp.json()["imported_ids"]

        # 400 非法参数：sell_price <= 0、超卖、quantity <= 0、closed_at < purchased_at
        self.assertEqual(self.client.post(f"/api/holdings/{hid1}/close", json={"sell_price": 0}).status_code, 400)
        self.assertEqual(
            self.client.post(f"/api/holdings/{hid1}/close", json={"sell_price": 120, "quantity": 4}).status_code, 400
        )
        self.assertEqual(
            self.client.post(f"/api/holdings/{hid1}/close", json={"sell_price": 120, "quantity": 0}).status_code, 400
        )
        self.assertEqual(
            self.client.post(
                f"/api/holdings/{hid1}/close", json={"sell_price": 120, "closed_at": base_ts - 100}
            ).status_code,
            400,
        )

        # 4) 第 1 笔部分平仓：卖出 1 件，sell_price=153.06 -> 扣 2% 费率后净回款 150.00 -> 净赚 +50.00
        r_close1 = self.client.post(
            f"/api/holdings/{hid1}/close",
            json={"sell_price": 153.06, "quantity": 1, "closed_at": base_ts + 10 * 86400, "note": "T1兑现"},
        )
        self.assertEqual(r_close1.status_code, 200)
        c1 = r_close1.json()
        self.assertTrue(c1["ok"])
        self.assertEqual(c1["remaining_quantity"], 2)
        self.assertAlmostEqual(c1["trade"]["net_pnl_total"], 50.0, places=2)
        self.assertAlmostEqual(c1["trade"]["hold_days"], 10.0, places=2)

        # 仅 1 笔全盈利账本：profit_factor 应为 None（严禁输出 inf），sharpe/sortino 为 None
        l1 = self.client.get("/api/ledger").json()
        self.assertEqual(l1["summary"]["total_trades"], 1)
        self.assertIsNone(l1["summary"]["profit_factor"])
        self.assertIsNone(l1["summary"]["sharpe_ratio"])
        self.assertIsNone(l1["summary"]["sortino_ratio"])
        _assert_no_nan_or_inf(self, l1)

        # 5) 第 2 笔全部平仓剩余 2 件，亏损卖出：net_proceeds_unit = 85.00 -> 亏损 -30.00
        #    85.0 / 0.98 = 86.7347 -> round(86.73 * 0.98, 2) = 85.00
        r_close2 = self.client.post(
            f"/api/holdings/{hid1}/close",
            json={"sell_price": 86.73, "closed_at": base_ts + 15 * 86400, "note": "止损离场"},
        )
        self.assertEqual(r_close2.status_code, 200)
        self.assertEqual(r_close2.json()["remaining_quantity"], 0)
        self.assertEqual(self.client.get(f"/api/items/{hid1}").status_code, 404)

        # 6) 第 3 笔平仓 purchased_at=None 的持仓乙（使用当前时间戳兜底 hold_days=0.0），净赚 +20.00
        #    70.0 / 0.98 = 71.4286 -> 71.43 * 0.98 = 70.00
        db_direct = Database(self.db_path)
        try:
            item2_row = db_direct.get_watchlist_item(hid2)
        finally:
            db_direct.close()
        self.assertIsNotNone(item2_row)
        r_close3 = self.client.post(
            f"/api/holdings/{hid2}/close",
            json={"sell_price": 71.43, "closed_at": int(item2_row["created_at"])},
        )
        self.assertEqual(r_close3.status_code, 200)
        self.assertEqual(r_close3.json()["trade"]["hold_days"], 0.0)
        self.assertAlmostEqual(r_close3.json()["trade"]["net_pnl_total"], 20.0, places=2)

        # 7) 复核多笔含亏损账本指标与净值曲线（P0-3：最大回撤百分比改用峰值投入本金基数分母）
        l_final = self.client.get("/api/ledger").json()
        _assert_no_nan_or_inf(self, l_final)
        summary = l_final["summary"]
        self.assertEqual(summary["total_trades"], 3)
        self.assertEqual(summary["win_count"], 2)
        self.assertEqual(summary["loss_count"], 1)
        self.assertAlmostEqual(summary["win_rate_pct"], 66.67, places=2)
        self.assertAlmostEqual(summary["realized_net_pnl"], 40.0, places=2)
        self.assertAlmostEqual(summary["profit_factor"], round(70.0 / 30.0, 2), places=2)
        self.assertIsNotNone(summary["sharpe_ratio"])
        self.assertIsNotNone(summary["sortino_ratio"])
        self.assertAlmostEqual(summary["max_drawdown_cny"], -30.0, places=2)
        # 持仓甲同时占用本金 300.0 + 峰值浮盈 50.0 = 350.0 -> -30.0 / 350.0 = -8.57%
        self.assertAlmostEqual(summary["capital_base"], 300.0, places=2)
        self.assertAlmostEqual(summary["max_drawdown_pct"], round(-30.0 / 350.0 * 100.0, 2), places=2)

        curve = l_final["equity_curve"]
        self.assertEqual(len(curve), 3)
        self.assertLessEqual(curve[0]["closed_at"], curve[1]["closed_at"])
        self.assertLessEqual(curve[1]["closed_at"], curve[2]["closed_at"])
        self.assertAlmostEqual(curve[-1]["cum_pnl"], 40.0, places=2)

    def test_signal_history_idempotent_and_7d_14d_backfill(self) -> None:
        db = Database(self.tmp_dir / "sig_hist.db")
        try:
            t0 = 1796000000  # 对应固定北京时间日期
            db.save_broad("index", {"broadMarketIndex": 740.0, "updateTime": t0})
            db.save_broad("kline_day", {"points": _make_daily_points([710.0 + i for i in range(25)], start_ts=t0 - 25 * 86400)})

            mhn = "AK-47 | Green Laminate (Factory New)"
            db.upsert_watchlist_item(
                pool="watch",
                group_name="测试",
                label_cn="AK-47 | 绿色层压板 (崭新出厂)",
                market_hash_name=mhn,
            )
            # 先写入 t0 之前的 65 根日K（截至 t0）
            base_closes = [100.0 + (i % 4) * 0.5 for i in range(65)]
            base_pts = _make_daily_points(base_closes, start_ts=t0 - 64 * 86400)
            db.save_kline(mhn, "YOUPIN", "day", base_pts)
            db.save_price_snapshot(mhn, _make_platforms(yp_sell=100.0, yp_bid=98.0), captured_at=t0)

            # 第 1 次分析（显式 persist_signals=True）：写入当日信号，此时无未来 K 线，7D/14D 必须为 None
            signal_engine.analyze_market_snapshot(
                db, horizon="swing", fee_rate=0.02, now_ts=t0, persist_signals=True
            )
            rows1 = db.list_signal_history()
            self.assertEqual(len(rows1), 1)
            self.assertEqual(rows1[0]["entry_price"], 100.0)
            self.assertIsNone(rows1[0]["ret_7d_net_pct"])
            self.assertIsNone(rows1[0]["ret_14d_net_pct"])

            # 同日 2 小时后再次分析：价格更新为 102.0，应幂等更新（总条数仍为 1）
            db.save_price_snapshot(mhn, _make_platforms(yp_sell=102.0, yp_bid=99.0), captured_at=t0 + 7200)
            signal_engine.analyze_market_snapshot(
                db, horizon="swing", fee_rate=0.02, now_ts=t0 + 7200, persist_signals=True
            )
            rows2 = db.list_signal_history()
            self.assertEqual(len(rows2), 1)
            self.assertEqual(rows2[0]["entry_price"], 102.0)

            # 构造未满期旧快照（captured_at = t0 + 3 天），即使 now_ts 已过 +8 天，也绝不能用旧快照回填 7D！
            evaluate_signal_history(db, now_ts=t0 + 8 * 86400)
            rows_no_stale = db.list_signal_history()
            self.assertIsNone(rows_no_stale[0]["ret_7d_net_pct"])

            # 补充 +7 天 K 线（close=120.0）并回填 7D（此时 14D 仍未满期）
            pts_plus_7 = base_pts + _make_daily_points([120.0], start_ts=t0 + 7 * 86400 + 7200)
            db.save_kline(mhn, "YOUPIN", "day", pts_plus_7)
            updated_7d = evaluate_signal_history(db, now_ts=t0 + 8 * 86400)
            self.assertEqual(updated_7d, 1)
            rows_7d = db.list_signal_history()
            expected_7d = round((120.0 * 0.98 - 102.0) / 102.0 * 100.0, 2)
            self.assertAlmostEqual(rows_7d[0]["ret_7d_net_pct"], expected_7d, places=2)
            self.assertIsNone(rows_7d[0]["ret_14d_net_pct"])

            # 验证当日再次触发 analyze_market_snapshot 幂等更新不会覆盖已回填的 ret_7d_net_pct！
            signal_engine.analyze_market_snapshot(
                db, horizon="swing", fee_rate=0.02, now_ts=t0 + 7300, persist_signals=True
            )
            rows_preserved = db.list_signal_history()
            self.assertEqual(len(rows_preserved), 1)
            self.assertAlmostEqual(rows_preserved[0]["ret_7d_net_pct"], expected_7d, places=2)
            self.assertIsNotNone(rows_preserved[0]["evaluated_7d_at"])

            # 14 天后通过满期新快照（captured_at >= signal_ts + 14*86400）回填 14D
            t14 = t0 + 7300 + 14 * 86400 + 60
            db.save_price_snapshot(mhn, _make_platforms(yp_sell=130.0, yp_bid=126.0), captured_at=t14)
            ledger = build_ledger_payload(db, evaluate=True, now_ts=t14)
            _assert_no_nan_or_inf(self, ledger)
            expected_14d = round((130.0 * 0.98 - 102.0) / 102.0 * 100.0, 2)
            sv = ledger["signal_validation"]
            self.assertEqual(sv["total_signals"], 1)
            self.assertEqual(sv["evaluated_7d_count"], 1)
            self.assertEqual(sv["evaluated_14d_count"], 1)
            self.assertAlmostEqual(sv["records"][0]["ret_14d_net_pct"], expected_14d, places=2)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
