"""V6.0 专项测试：多窗口筹码动态、庄家×散户筹码博弈定性、CRO差异化风控、AI双视角研判与高优告警。"""

from __future__ import annotations

import gc
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from starlette.testclient import TestClient

from cs2_alpha import ai_analyst
from cs2_alpha.alerts import AlertManager
from cs2_alpha.data.db import Database
from cs2_alpha.server import STATIC_DIR, create_app
from cs2_alpha.strategy import signal_engine


def _make_platforms(
    yp_sell: float,
    *,
    yp_sell_cnt: int = 220,
    yp_bid: float | None = None,
    yp_bid_cnt: int = 50,
    bf_sell_cnt: int = 120,
    c5_sell_cnt: int = 80,
    ts: int = 1798600000,
) -> List[Dict[str, Any]]:
    eff_bid = round(yp_sell * 0.96, 2) if yp_bid is None else yp_bid
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "9001",
            "sellPrice": yp_sell,
            "sellCount": yp_sell_cnt,
            "biddingPrice": eff_bid,
            "biddingCount": yp_bid_cnt,
            "updateTime": ts,
        },
        {
            "platform": "BUFF",
            "platformItemId": "9002",
            "sellPrice": round(yp_sell * 1.03, 2),
            "sellCount": bf_sell_cnt,
            "biddingPrice": round(yp_sell * 0.94, 2),
            "biddingCount": 25,
            "updateTime": ts,
        },
        {
            "platform": "C5",
            "platformItemId": "9003",
            "sellPrice": round(yp_sell * 1.04, 2),
            "sellCount": c5_sell_cnt,
            "biddingPrice": round(yp_sell * 0.93, 2),
            "biddingCount": 15,
            "updateTime": ts,
        },
    ]


def _seed_broad(db: Database, now_ts: int, *, closes: List[float] | None = None) -> None:
    db.set_meta("youpin_seed_bundle_applied", "1")
    b_closes = closes or [700.0 + i * 1.5 for i in range(25)]
    b_pts = [
        {
            "timestamp": now_ts - (len(b_closes) - idx) * 86400,
            "open": round(c - 1.0, 2),
            "close": round(c, 2),
            "high": round(c + 2.0, 2),
            "low": round(c - 2.0, 2),
        }
        for idx, c in enumerate(b_closes)
    ]
    db.save_broad(
        "index",
        {
            "broadMarketIndex": b_closes[-1],
            "updateTime": now_ts - 300,
            "diffYesterday": round(b_closes[-1] - b_closes[-2], 2),
            "diffYesterdayRatio": round((b_closes[-1] - b_closes[-2]) / b_closes[-2] * 100.0, 2),
            "historyMarketIndexList": [[now_ts - 3600, b_closes[-2]], [now_ts - 300, b_closes[-1]]],
        },
        fetched_at=now_ts - 300,
    )
    db.save_broad("kline_day", {"granularity": "day", "points": b_pts, "summary": {}}, fetched_at=now_ts - 300)


class TestV6ChipBehavior(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "v6.db"
        self.env_path = self.tmp_dir / ".env"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"STEAMDT_API_KEY": "", "AI_API_KEY": "", "WEBHOOK_URL": ""},
            clear=False,
        )
        self.env_patch.start()
        self.db = Database(self.db_path)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.db.close()
        self._tmp.cleanup()

    def test_snapshot_dynamics_windows_cross_platform_and_rebound(self) -> None:
        now_ts = 1798646400
        mhn = "M4A1-S | Briefing (Factory New)"
        # 7d 前 / 24h 前 / 6h 前 / 3h 前 / 当前（含求购止跌回流 + 买一价抗跌）
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(340.0, yp_sell_cnt=200, yp_bid=326.0, yp_bid_cnt=48, bf_sell_cnt=100, ts=now_ts - 7 * 86400),
            captured_at=now_ts - 7 * 86400,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(395.0, yp_sell_cnt=210, yp_bid=380.0, yp_bid_cnt=52, bf_sell_cnt=110, ts=now_ts - 24 * 3600),
            captured_at=now_ts - 24 * 3600,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(390.0, yp_sell_cnt=215, yp_bid=376.0, yp_bid_cnt=50, bf_sell_cnt=112, ts=now_ts - 6 * 3600),
            captured_at=now_ts - 6 * 3600,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(365.0, yp_sell_cnt=240, yp_bid=356.0, yp_bid_cnt=40, bf_sell_cnt=126, ts=now_ts - 3 * 3600),
            captured_at=now_ts - 3 * 3600,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(368.0, yp_sell_cnt=242, yp_bid=360.0, yp_bid_cnt=47, bf_sell_cnt=128, ts=now_ts - 600),
            captured_at=now_ts - 600,
        )

        dyn = self.db.get_snapshot_dynamics(mhn)
        self.assertEqual(dyn["snapshot_count"], 5)
        self.assertTrue(dyn["short_6h"]["available"])
        self.assertTrue(dyn["day_24h"]["available"])
        self.assertTrue(dyn["swing_7d"]["available"])
        self.assertGreater(dyn["short_6h"]["sell_cnt_pct"], 10.0)
        self.assertTrue(dyn["cross_platform_dump"])
        self.assertTrue(dyn["bid_rebounding"])

        batch = self.db.get_snapshot_dynamics_batch([(mhn, "")])
        self.assertEqual(batch[(mhn, "")]["snapshot_count"], 5)

    def test_m4a1_briefing_retail_dump_not_maker_distribution(self) -> None:
        now_ts = 1798646400
        _seed_broad(self.db, now_ts)
        mhn = "M4A1-S | Briefing (Factory New)"
        wid = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="硕king公告",
            label_cn="M4A1消音版 | 简报 (崭新出厂)",
            market_hash_name=mhn,
        )

        # 第一轮从 285 稳步拉到 402 (+41%)，最后一天光脚急跌到 365 (-9.2%)，仍在 1 年腰部(high_1y=680)
        pts = []
        start_ts = now_ts - 35 * 86400
        for i in range(34):
            c = 285.0 + i * (117.0 / 33.0)
            pts.append(
                {
                    "timestamp": start_ts + i * 86400,
                    "open": round(c - 2.0, 2),
                    "close": round(c, 2),
                    "high": round(c + 3.0, 2),
                    "low": round(c - 4.0, 2),
                }
            )
        pts.append(
            {
                "timestamp": now_ts - 86400,
                "open": 400.0,
                "high": 402.0,
                "low": 365.0,
                "close": 365.0,
            }
        )
        self.db.save_kline(
            mhn,
            "YOUPIN",
            "day",
            pts,
            summary={"highestPrice": 680.0, "lowestPrice": 210.0},
            fetched_at=now_ts - 300,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(400.0, yp_sell_cnt=215, yp_bid_cnt=51, ts=now_ts - 5 * 3600),
            captured_at=now_ts - 5 * 3600,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(365.0, yp_sell_cnt=242, yp_bid_cnt=42, ts=now_ts - 300),
            captured_at=now_ts - 300,
        )

        det = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts)
        assert det is not None
        cb = det["chip_behavior"]
        self.assertTrue(cb["available"])
        self.assertEqual(cb["maker_exit_feasibility"], "low")
        self.assertEqual(cb["behavior_code"], "retail_dump")
        self.assertEqual(cb["support_absorption"], "unconfirmed")
        self.assertLessEqual(det["total_score"], 58.0)
        self.assertEqual(det["signal_tier"], "watch")
        self.assertEqual(det["signal_label"], "散户砸盘/洗盘·暂缓接刀等承接")
        self.assertEqual(det["action_status"], "急跌/异动未企稳·暂缓接刀")
        self.assertNotIn("maker_distribution_risk", {r["code"] for r in det["risk_veto"]["rules_hit"]})

    def test_suspected_distribution_strict_three_evidences_and_cro_downgrade(self) -> None:
        now_ts = 1798646400
        _seed_broad(self.db, now_ts)
        mhn = "AK-47 | Gold Arabesque (Factory New)"
        wid = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="高端派发测试",
            label_cn="AK-47 | 黄金藤蔓 (崭新出厂)",
            market_hash_name=mhn,
        )

        # 构造两轮台阶暴涨（100 -> 145 -> 130 -> 215，+115%）后高位长上影冲高回落至 188（破 MA10）
        closes: List[float] = []
        for i in range(18):
            closes.append(100.0 + i * 2.5)  # 100 -> 142.5
        for i in range(10):
            closes.append(142.5 - i * 1.2)  # 142.5 -> 131.7
        for i in range(18):
            closes.append(131.7 + i * 4.8)  # 131.7 -> 213.3

        pts = []
        start_ts = now_ts - (len(closes) + 1) * 86400
        for idx, c in enumerate(closes):
            pts.append(
                {
                    "timestamp": start_ts + idx * 86400,
                    "open": round(c - 1.5, 2),
                    "close": round(c, 2),
                    "high": round(c + 2.5, 2),
                    "low": round(c - 2.5, 2),
                }
            )
        # 高位长上影冲高回落（冲高 238 后回落至 188，破 MA10）
        pts.append(
            {
                "timestamp": now_ts - 86400,
                "open": 212.0,
                "high": 238.0,
                "low": 187.0,
                "close": 188.0,
            }
        )
        self.db.save_kline(
            mhn,
            "YOUPIN",
            "day",
            pts,
            summary={"highestPrice": 240.0, "lowestPrice": 98.0},
            fetched_at=now_ts - 300,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(212.0, yp_sell_cnt=80, yp_bid=200.0, yp_bid_cnt=30, bf_sell_cnt=50, ts=now_ts - 24 * 3600),
            captured_at=now_ts - 24 * 3600,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(188.0, yp_sell_cnt=108, yp_bid=165.0, yp_bid_cnt=14, bf_sell_cnt=70, ts=now_ts - 300),
            captured_at=now_ts - 300,
        )

        det = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts)
        assert det is not None
        cb = det["chip_behavior"]
        self.assertEqual(cb["maker_exit_feasibility"], "high")
        self.assertEqual(cb["behavior_code"], "suspected_distribution")
        self.assertIn("maker_distribution_risk", {r["code"] for r in det["risk_veto"]["rules_hit"]})
        self.assertIn(det["signal_tier"], ("caution", "avoid"))
        self.assertEqual(det["action_status"], "疑似高位派发·禁止抄底")

    def test_healthy_washout_strong_absorption_lifts_knife_veto(self) -> None:
        now_ts = 1798646400
        _seed_broad(self.db, now_ts)
        mhn = "Desert Eagle | Printstream (Factory New)"
        wid = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="承接洗盘测试",
            label_cn="沙漠之鹰 | 印花集 (崭新出厂)",
            market_hash_name=mhn,
        )

        # 前 33 天稳涨 300 -> 400 (+33%), 第 34 天大阴线急跌到 372，第 35 天长下影探底回升至 386（守住 MA20~368）
        pts = []
        start_ts = now_ts - 35 * 86400
        for i in range(33):
            c = 300.0 + i * (100.0 / 32.0)
            pts.append(
                {
                    "timestamp": start_ts + i * 86400,
                    "open": round(c - 1.5, 2),
                    "close": round(c, 2),
                    "high": round(c + 2.5, 2),
                    "low": round(c - 2.5, 2),
                }
            )
        pts.append({"timestamp": now_ts - 2 * 86400, "open": 400.0, "high": 400.0, "low": 372.0, "close": 372.0})
        pts.append({"timestamp": now_ts - 86400, "open": 372.0, "high": 388.0, "low": 360.0, "close": 386.0})
        self.db.save_kline(
            mhn,
            "YOUPIN",
            "day",
            pts,
            summary={"highestPrice": 520.0, "lowestPrice": 280.0},
            fetched_at=now_ts - 300,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(395.0, yp_sell_cnt=180, yp_bid=378.0, yp_bid_cnt=42, ts=now_ts - 6 * 3600),
            captured_at=now_ts - 6 * 3600,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(372.0, yp_sell_cnt=192, yp_bid=360.0, yp_bid_cnt=38, ts=now_ts - 3 * 3600),
            captured_at=now_ts - 3 * 3600,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(386.0, yp_sell_cnt=186, yp_bid=377.0, yp_bid_cnt=52, ts=now_ts - 300),
            captured_at=now_ts - 300,
        )

        det = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts)
        assert det is not None
        cb = det["chip_behavior"]
        self.assertEqual(cb["behavior_code"], "healthy_washout")
        self.assertEqual(cb["support_absorption"], "strong")
        self.assertNotIn("falling_knife_bar", {r["code"] for r in det["risk_veto"]["rules_hit"]})

    def test_holding_state_chip_behavior_hints_and_percentage_scaling(self) -> None:
        now_ts = 1798646400
        _seed_broad(self.db, now_ts)
        # 万元品：仅 +15% 在售变化按百分比一致判定，不受绝对件数影响
        mhn = "Sport Gloves | Pandora's Box (Field-Tested)"
        hid = self.db.upsert_watchlist_item(
            pool="holding",
            group_name="高价持仓",
            label_cn="运动手套 | 潘多拉之盒 (久经沙场)",
            market_hash_name=mhn,
            cost_price=10500.0,
            purchased_at=now_ts - 3600,
            quantity=1,
        )
        pts = []
        start_ts = now_ts - 30 * 86400
        for i in range(29):
            c = 9000.0 + i * 70.0
            pts.append(
                {
                    "timestamp": start_ts + i * 86400,
                    "open": round(c - 40.0, 2),
                    "close": round(c, 2),
                    "high": round(c + 50.0, 2),
                    "low": round(c - 50.0, 2),
                }
            )
        pts.append({"timestamp": now_ts - 86400, "open": 10960.0, "high": 10960.0, "low": 10150.0, "close": 10150.0})
        self.db.save_kline(
            mhn,
            "YOUPIN",
            "day",
            pts,
            summary={"highestPrice": 18000.0, "lowestPrice": 8000.0},
            fetched_at=now_ts - 300,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(10960.0, yp_sell_cnt=10, yp_bid=10600.0, yp_bid_cnt=4, bf_sell_cnt=8, ts=now_ts - 4 * 3600),
            captured_at=now_ts - 4 * 3600,
        )
        self.db.save_price_snapshot(
            mhn,
            _make_platforms(10150.0, yp_sell_cnt=12, yp_bid=9700.0, yp_bid_cnt=3, bf_sell_cnt=9, ts=now_ts - 300),
            captured_at=now_ts - 300,
        )

        det = signal_engine.analyze_single_item(self.db, hid, now_ts=now_ts)
        assert det is not None
        self.assertEqual(det["chip_behavior"]["behavior_code"], "retail_dump")
        self.assertIn("一起锁 7 天", det["holding"]["holding_advice"])

    def test_ai_review_preserves_input_adds_perspectives_and_intel_crosscheck(self) -> None:
        now_ts = 1798646400
        _seed_broad(self.db, now_ts)
        mhn = "M4A1-S | Briefing (Factory New)"
        wid = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="硕king公告",
            label_cn="M4A1消音版 | 简报 (崭新出厂)",
            market_hash_name=mhn,
        )
        pts = [
            {
                "timestamp": now_ts - (30 - i) * 86400,
                "open": round(290.0 + i * 3.0, 2),
                "close": round(292.0 + i * 3.0, 2),
                "high": round(295.0 + i * 3.0, 2),
                "low": round(288.0 + i * 3.0, 2),
            }
            for i in range(29)
        ]
        pts.append({"timestamp": now_ts - 86400, "open": 379.0, "high": 380.0, "low": 350.0, "close": 350.0})
        self.db.save_kline(mhn, "YOUPIN", "day", pts, summary={"highestPrice": 620.0, "lowestPrice": 210.0})
        self.db.save_price_snapshot(mhn, _make_platforms(379.0, yp_sell_cnt=210, yp_bid_cnt=50), captured_at=now_ts - 3600)
        self.db.save_price_snapshot(mhn, _make_platforms(350.0, yp_sell_cnt=238, yp_bid_cnt=40), captured_at=now_ts - 300)

        analysis = signal_engine.analyze_market_snapshot(self.db, now_ts=now_ts, persist_signals=False)
        detail = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts)
        assert detail is not None

        # 1) 无盘外情报：保留 15 根日 K 原格式，不请求 intel_crosscheck
        res_no_intel = ai_analyst.run_item_ai_review(self.db, detail, analysis, env_path=self.env_path, force_offline=True)
        self.assertTrue(res_no_intel["ok"])
        self.assertIn("maker_perspective", res_no_intel["review"])
        self.assertIn("retail_perspective", res_no_intel["review"])
        self.assertNotIn("intel_crosscheck", res_no_intel["review"])
        self.assertIn("近 15 根日 K 线（时间 / 开-高-低-收 / 涨跌幅 / 上下影占比）：", res_no_intel["prompt_text"])
        self.assertIn("筹码博弈定性：", res_no_intel["prompt_text"])
        self.assertNotIn('"intel_crosscheck":', res_no_intel["prompt_text"])

        # 2) HTTP 透传 external_intel 并检验 LLM 返回 + snapshots dynamics
        self.db.close()
        app = create_app(db_path=self.db_path, env_path=self.env_path, reports_dir=self.tmp_dir / "reports")
        client = TestClient(app)
        try:
            r_snaps = client.get(f"/api/item/{wid}/snapshots?limit=20")
            self.assertEqual(r_snaps.status_code, 200)
            self.assertIn("dynamics", r_snaps.json())
            self.assertIn("short_6h", r_snaps.json()["dynamics"])

            r_off = client.post(
                f"/api/items/{wid}/ai-review",
                json={"mode": "offline", "external_intel": "群里传wf在砸盘，预期下周版本更新"},
            )
            self.assertEqual(r_off.status_code, 200)
            d_off = r_off.json()
            self.assertTrue(d_off["ok"])
            self.assertIn('"intel_crosscheck":', d_off["prompt_text"])
            self.assertIn("群里传wf在砸盘", d_off["prompt_text"])
            self.assertIn("intel_crosscheck", d_off["review"])
            self.assertTrue(d_off["review"]["maker_perspective"])
            self.assertTrue(d_off["review"]["retail_perspective"])
        finally:
            getattr(app.state, "close_resources", lambda: None)()
            client.close()
            gc.collect()

    def test_alerts_and_report_table_and_frontend_dom_contracts(self) -> None:
        now_ts = 1798646400
        _seed_broad(self.db, now_ts)
        self.db.update_settings({"auto_signal_alerts_enabled": True})

        # 1) 持仓疑似庄家派发 -> 触发 holding_maker_distribution（且去重）
        fake_holding_item = {
            "id": 101,
            "label_cn": "AK-47 | 黄金藤蔓 (崭新出厂)",
            "market_hash_name": "AK-47 | Gold Arabesque (Factory New)",
            "current_price": 188.0,
            "data_insufficient": False,
            "holding": {"holding_state": "unlocked_hold", "purchased_at": now_ts - 10 * 86400, "unlock_ts": now_ts - 86400},
            "chip_behavior": {
                "available": True,
                "behavior_code": "suspected_distribution",
                "behavior_label": "疑似庄家派发/跑路",
                "maker_exit_label": "高",
                "support_absorption_label": "承接偏弱",
                "one_line_verdict": "高位放量长上影派发。",
            },
        }
        # 2) 观察池洗盘承接确认 -> 触发 watch_washout_confirmed
        fake_watch_item = {
            "id": 102,
            "label_cn": "沙漠之鹰 | 印花集 (崭新出厂)",
            "market_hash_name": "Desert Eagle | Printstream (Factory New)",
            "current_price": 370.0,
            "total_score": 76.5,
            "signal_tier": "buy",
            "signal_label": "建议分批低吸",
            "data_insufficient": False,
            "risk_veto": {"triggered": False},
            "levels": {"buy_low": 355.0, "buy_high": 375.0, "t1_price": 415.0, "t1_net_pct": 9.9, "stop_loss": 335.0},
            "chip_behavior": {
                "available": True,
                "behavior_code": "healthy_washout",
                "behavior_label": "良性回调·洗盘有承接",
                "support_absorption": "strong",
            },
        }
        mgr = AlertManager(self.db)
        alerts_1 = mgr.evaluate_alerts({"watchlist": [fake_watch_item], "holdings": [fake_holding_item]}, now_ts=now_ts)
        types_1 = {a["alert_type"] for a in alerts_1}
        self.assertIn("holding_maker_distribution", types_1)
        self.assertIn("watch_washout_confirmed", types_1)

        # 去重校验：短时间再次评估不再重复产生
        alerts_2 = mgr.evaluate_alerts({"watchlist": [fake_watch_item], "holdings": [fake_holding_item]}, now_ts=now_ts + 60)
        self.assertEqual(alerts_2, [])

        # 3) Markdown 报告表格列契约校验（依然保持 3 张表、管道数 [4, 16, 10]）
        analysis = {
            "analyzed_at": now_ts,
            "horizon_label": "短中波段",
            "fee_rate": 0.02,
            "broad": {"index_now": 750.0, "regime_cn": "多头主升", "base_market_score": 18.0, "regime_bias": 0.6, "breadth": {}},
            "watchlist": [
                {
                    "pk_rank": 1,
                    "label_cn": "M4A1消音版 | 简报 (崭新出厂)",
                    "market_hash_name": "M4A1-S | Briefing (Factory New)",
                    "current_price": 365.0,
                    "price_platform": "YOUPIN",
                    "signal_label": "散户砸盘/洗盘·暂缓接刀等承接",
                    "total_score": 58.0,
                    "raw_score": 78.0,
                    "action_status": "急跌/异动未企稳·暂缓接刀",
                    "dist_to_buy_high_pct": 0.5,
                    "levels": {"buy_low": 330.0, "buy_high": 364.0, "breakout_trigger": 444.0, "t1_price": 406.0, "t1_net_pct": 14.0, "t2_price": 470.0, "t2_net_pct": 32.0, "stop_loss": 292.0, "stop_loss_net_pct": -17.0, "stop_loss_from_spot_net_pct": -20.0, "net_rr_ratio": 0.85, "spot_net_rr_ratio": 0.43},
                    "risk_veto": {"triggered": True, "verdict": "CRO否决"},
                    "chip_behavior": {
                        "available": True,
                        "behavior_label": "散户砸盘·待测承接",
                        "maker_exit_label": "低",
                        "support_absorption_label": "待确认·看次日承接",
                        "one_line_verdict": "庄家出货可行性低。",
                        "historical_anchor": {"wave_gain_pct": 28.0, "pos_1y_pct": 42.0},
                    },
                    "dimensions": {},
                    "factors": {},
                    "debate": {},
                }
            ],
            "holdings": [
                {
                    "label_cn": "持仓测试品",
                    "current_price": 188.0,
                    "holding": {
                        "quantity": 1,
                        "cost_price": 150.0,
                        "breakeven_price": 153.06,
                        "net_pnl_pct": 22.8,
                        "net_pnl_total": 34.2,
                        "lock_status_text": "已解锁",
                        "holding_t1": 180.0,
                        "holding_t2": 210.0,
                        "holding_stop": 140.0,
                        "holding_action_label": "触发止盈",
                    },
                    "chip_behavior": {"available": True, "behavior_label": "疑似庄家派发/跑路"},
                }
            ],
            "summary": {"watch_count": 1, "buy_count": 0, "veto_count": 1, "avg_score": 58.0},
            "ledger": {},
        }
        md = signal_engine.render_signal_report_md(analysis)
        self.assertIn("筹码博弈定性", md)
        self.assertIn("散户砸盘·待测承接", md)
        lines = md.splitlines()
        tables: List[List[str]] = []
        cur: List[str] = []
        for ln in lines:
            if ln.strip().startswith("|"):
                cur.append(ln)
            elif cur:
                tables.append(cur)
                cur = []
        if cur:
            tables.append(cur)
        self.assertEqual(len(tables), 3)
        for tbl, exp_p in zip(tables, [4, 16, 10]):
            for row in tbl:
                unescaped = len(re.findall(r"(?<!\\)\|", row))
                self.assertEqual(unescaped, exp_p)

        # 4) 前端静态契约
        html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        for dom_id in (
            "hero-chip-badge",
            "chip-game-card",
            "chip-card-badge",
            "chip-card-evidence",
            "supply-demand-dynamics",
            "ai-external-intel",
        ):
            self.assertIn(f'id="{dom_id}"', html_text)


if __name__ == "__main__":
    unittest.main()
