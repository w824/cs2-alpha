"""V5.0 测试：多维防接飞刀/假低吸陷阱规则、软性警示与 AI 深度研判（离线/大模型/接口隔离）。"""

from __future__ import annotations

import gc
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from starlette.testclient import TestClient

from cs2_alpha import ai_analyst
from cs2_alpha.alerts import AlertManager
from cs2_alpha.data.db import Database
from cs2_alpha.server import create_app
from cs2_alpha.strategy import signal_engine
from cs2_alpha.strategy.scoring_core import detect_entry_traps


def _make_platforms(yp_sell: float, *, yp_sell_cnt: int = 260, yp_bid_cnt: int = 60, ts: int = 1798600000) -> List[Dict[str, Any]]:
    yp_bid = round(yp_sell * 0.965, 2)
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "8001",
            "sellPrice": yp_sell,
            "sellCount": yp_sell_cnt,
            "biddingPrice": yp_bid,
            "biddingCount": yp_bid_cnt,
            "updateTime": ts,
        },
        {
            "platform": "BUFF",
            "platformItemId": "8002",
            "sellPrice": round(yp_sell * 1.03, 2),
            "sellCount": 180,
            "biddingPrice": round(yp_sell * 0.95, 2),
            "biddingCount": 30,
            "updateTime": ts,
        },
        {
            "platform": "C5",
            "platformItemId": "8003",
            "sellPrice": round(yp_sell * 1.04, 2),
            "sellCount": 90,
            "biddingPrice": round(yp_sell * 0.94, 2),
            "biddingCount": 20,
            "updateTime": ts,
        },
    ]


def _seed_uptrend_with_last_bar(
    db: Database,
    *,
    last_bar: Dict[str, Any],
    now_ts: int,
    broad_closes: List[float] | None = None,
) -> int:
    db.set_meta("youpin_seed_bundle_applied", "1")
    b_closes = broad_closes or [700.0 + i * 1.8 for i in range(25)]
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

    mhn = "M4A1-S | Briefing (Factory New)"
    wid = db.upsert_watchlist_item(
        pool="watch",
        group_name="测试组",
        label_cn="M4A1消音版 | 简报 (崭新出厂)",
        market_hash_name=mhn,
    )

    # 构造前 34 根稳步上涨（280 -> 400）+ 末尾指定 K 线
    pts: List[Dict[str, Any]] = []
    start_ts = now_ts - 35 * 86400
    for i in range(34):
        c = 280.0 + i * (120.0 / 33.0)
        o = c - 2.5
        pts.append(
            {
                "timestamp": start_ts + i * 86400,
                "open": round(o, 2),
                "close": round(c, 2),
                "high": round(c + 3.0, 2),
                "low": round(o - 2.0, 2),
            }
        )
    final_bar = dict(last_bar)
    final_bar["timestamp"] = now_ts - 86400
    pts.append(final_bar)

    db.save_kline(mhn, "YOUPIN", "day", pts, fetched_at=now_ts - 300)
    db.save_price_snapshot(mhn, _make_platforms(float(final_bar["close"]), ts=now_ts - 300), captured_at=now_ts - 300)
    return wid


class TestV5EntryTrapsAndAi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "v5.db"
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

    def test_falling_knife_vs_pin_bar_and_auto_alert_suppression(self) -> None:
        now_ts = 1798646400
        # 1) 复现光头光脚大阴线（400 -> 365, -8.75%, 零下影线）：触发 falling_knife_bar，总分封顶并拦截自动低吸
        wid = _seed_uptrend_with_last_bar(
            self.db,
            last_bar={"open": 400.0, "high": 400.0, "low": 365.0, "close": 365.0},
            now_ts=now_ts,
        )
        det = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts)
        assert det is not None
        codes = {r["code"] for r in det["risk_veto"]["rules_hit"]}
        self.assertIn("falling_knife_bar", codes)
        self.assertLessEqual(det["total_score"], 58.0)
        self.assertEqual(det["signal_tier"], "watch")
        self.assertEqual(det["action_status"], "急跌/异动未企稳·暂缓接刀")

        self.db.update_settings({"auto_signal_alerts_enabled": True})
        analysis = signal_engine.analyze_market_snapshot(self.db, now_ts=now_ts, persist_signals=False)
        alerts = AlertManager(self.db).evaluate_alerts(analysis, now_ts=now_ts)
        self.assertEqual(alerts, [])

        # 1.5) 次日凌晨快照弱反抽 +1.64%（365 -> 371，低于 MA5 与阴线中轴 382.5）：仍继续触发 falling_knife_bar
        mhn = "M4A1-S | Briefing (Factory New)"
        self.db.save_price_snapshot(mhn, _make_platforms(371.0, ts=now_ts + 4 * 3600), captured_at=now_ts + 4 * 3600)
        det_bounce = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts + 4 * 3600)
        assert det_bounce is not None
        self.assertIn("falling_knife_bar", {r["code"] for r in det_bounce["risk_veto"]["rules_hit"]})
        self.assertLessEqual(det_bounce["total_score"], 58.0)
        self.assertEqual(det_bounce["action_status"], "急跌/异动未企稳·暂缓接刀")

        # 若强力反包至 392.0（站回 MA5 且过阴线中轴 382.5），则正确解除 falling_knife_bar
        self.db.save_price_snapshot(mhn, _make_platforms(392.0, ts=now_ts + 5 * 3600), captured_at=now_ts + 5 * 3600)
        det_recover = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts + 5 * 3600)
        assert det_recover is not None
        self.assertNotIn("falling_knife_bar", {r["code"] for r in det_recover["risk_veto"]["rules_hit"]})

        # 2) 长下影金针探底（355 低点拉回 380 收盘，下影占比 > 50%）：不应误杀为 falling_knife_bar
        kline = self.db.get_kline(mhn, "YOUPIN", "day")
        assert kline is not None
        pts = list(kline["points"])
        pts[-1] = {"timestamp": now_ts - 86400, "open": 400.0, "high": 402.0, "low": 355.0, "close": 380.0}
        self.db.save_kline(mhn, "YOUPIN", "day", pts, fetched_at=now_ts + 6 * 3600)
        self.db.save_price_snapshot(mhn, _make_platforms(380.0, ts=now_ts + 6 * 3600), captured_at=now_ts + 6 * 3600)

        det_pin = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts + 6 * 3600)
        assert det_pin is not None
        pin_codes = {r["code"] for r in det_pin["risk_veto"]["rules_hit"]}
        self.assertNotIn("falling_knife_bar", pin_codes)

    def test_continuous_bleeding_upper_shadow_supply_dump_and_soft_warnings(self) -> None:
        # 1) 连续三阴破位 (continuous_bleeding)
        pts_bleed = [
            {"open": 100.0, "high": 101.0, "low": 98.0, "close": 100.0},
            {"open": 100.0, "high": 100.0, "low": 96.0, "close": 96.5},
            {"open": 96.5, "high": 97.0, "low": 92.5, "close": 93.0},
            {"open": 93.0, "high": 93.5, "low": 88.5, "close": 89.0},
        ]
        traps_b, soft_b = detect_entry_traps(
            current_price=89.0,
            calc_points=pts_bleed,
            ma_info={"latest": {"ma5": 95.0, "ma10": 96.0}},
            macd_info={"latest": {"hist": 2.0, "prev_hist": 5.0}},
            pivots={"ret_1d_pct": -4.3, "ret_3d_pct": -11.0, "ret_14d_pct": -5.0, "ret_30d_pct": 0.0},
            market_snap={"youpin_sell_cnt": 200},
            snapshot_delta={"delta_youpin_sell_cnt": 30, "delta_youpin_bid_cnt": -8},
            broad={"diff_yesterday_ratio_pct": -1.5, "index_now": 740.0, "ma5": 750.0},
            backtest_t7={"trades_count": 12, "win_rate_pct": 33.3, "avg_net_return_pct": -3.5},
        )
        trap_codes_b = {r["code"] for r in traps_b}
        self.assertIn("continuous_bleeding", trap_codes_b)
        self.assertIn("supply_dump_bid_retreat", trap_codes_b)
        self.assertGreaterEqual(len(soft_b), 3)

        # 2) 高位长上影出货陷阱 (upper_shadow_distribution)
        pts_shadow = [
            {"open": 120.0, "high": 150.0, "low": 118.0, "close": 124.0},
        ]
        traps_u, _ = detect_entry_traps(
            current_price=124.0,
            calc_points=pts_shadow,
            ma_info={"latest": {"ma5": 118.0, "ma10": 112.0}},
            macd_info={"latest": {}},
            pivots={"ret_1d_pct": 3.3, "ret_3d_pct": 4.0, "ret_14d_pct": 22.0, "ret_30d_pct": 30.0},
        )
        self.assertIn("upper_shadow_distribution", {r["code"] for r in traps_u})

    def test_ai_review_offline_llm_gemini_caching_and_endpoints(self) -> None:
        now_ts = 1798646400
        wid = _seed_uptrend_with_last_bar(
            self.db,
            last_bar={"open": 400.0, "high": 400.0, "low": 365.0, "close": 365.0},
            now_ts=now_ts,
        )
        # 同步在持仓池建一件同款，验证 AI 上下文自动关联同款锁仓成本
        self.db.upsert_watchlist_item(
            pool="holding",
            group_name="测试持仓",
            label_cn="M4A1消音版 | 简报 (崭新出厂)",
            market_hash_name="M4A1-S | Briefing (Factory New)",
            cost_price=389.5,
            purchased_at=now_ts - 3600,
            quantity=1,
        )

        # A) 直接调用 offline_rules 研判，自动关联同款持仓且落库
        analysis = signal_engine.analyze_market_snapshot(self.db, now_ts=now_ts, persist_signals=False)
        detail = signal_engine.analyze_single_item(self.db, wid, now_ts=now_ts)
        assert detail is not None
        res_off = ai_analyst.run_item_ai_review(self.db, detail, analysis, env_path=self.env_path)
        self.assertTrue(res_off["ok"])
        self.assertEqual(res_off["mode"], "offline_rules")
        self.assertTrue(res_off["needs_api_key"])
        self.assertEqual(res_off["action_bias"], "wait")
        self.assertIn("389.5", res_off["review"]["holding_advice"])
        self.assertIn("M4A1消音版 | 简报", res_off["prompt_text"])

        # B) 端到端 HTTP API + DeepSeek Mock + Gemini Mock + 密钥脱敏
        self.db.close()
        app = create_app(db_path=self.db_path, env_path=self.env_path, reports_dir=self.tmp_dir / "reports")
        client = TestClient(app)
        try:
            # 1) GET 缓存命中之前保存的离线研判
            r_get = client.get(f"/api/items/{wid}/ai-review")
            self.assertEqual(r_get.status_code, 200)
            self.assertTrue(r_get.json()["has_review"])

            # 2) 配置 AI Key 与 DeepSeek
            secret_ai_key = "sk-deepseek-secret-99887766"
            r_set = client.post(
                "/api/settings",
                json={
                    "ai_provider": "deepseek",
                    "ai_base_url": "https://api.deepseek.com/v1",
                    "ai_model": "deepseek-chat",
                    "ai_api_key": secret_ai_key,
                },
            )
            self.assertEqual(r_set.status_code, 200)
            cfg = r_set.json()
            self.assertTrue(cfg["has_ai_api_key"])
            self.assertNotIn(secret_ai_key, str(cfg))

            # 验证脱敏备份绝对不包含 AI Key
            bak = app.state.server_ctx.db.export_sanitized_backup()
            self.assertNotIn(secret_ai_key, str(bak))

            # 3) 测试连通性 & 触发 OpenAI 协议 LLM 研判
            fake_ping = mock.Mock(status_code=200, json=lambda: {"choices": [{"message": {"content": "OK"}}]})
            with mock.patch("requests.post", return_value=fake_ping) as post_ping:
                r_test = client.post("/api/ai/test", json={})
                self.assertEqual(r_test.status_code, 200)
                self.assertTrue(r_test.json()["ok"])
                self.assertEqual(post_ping.call_args[1].get("proxies"), {"http": None, "https": None})

            llm_json = (
                '```json\n{"verdict_tag":"光脚阴线暂观望","action_bias":"wait","confidence":84,'
                '"summary":"破位急跌第一天切勿伸手接刀。","kline_diagnosis":"收破MA5且下影线为0。",'
                '"supply_demand_diagnosis":"大盘偏弱共振。","trap_or_risk_points":["T+7锁仓","无下影承接"],'
                '"execution_plan":"挂¥340钓鱼单。","wait_for_conditions":["次日不再破¥365"],'
                '"holding_advice":"已有持仓在T+7锁仓中，不急着补仓。"}\n```'
            )
            fake_llm = mock.Mock(status_code=200, json=lambda: {"choices": [{"message": {"content": llm_json}}]})
            with mock.patch("requests.post", return_value=fake_llm):
                r_llm = client.post(f"/api/items/{wid}/ai-review", json={"mode": "auto"})
                self.assertEqual(r_llm.status_code, 200)
                d_llm = r_llm.json()
                self.assertTrue(d_llm["ok"])
                self.assertEqual(d_llm["mode"], "llm")
                self.assertEqual(d_llm["verdict_tag"], "光脚阴线暂观望")
                self.assertEqual(d_llm["confidence"], 84)

            # 4) 切换 Gemini 协议（走代理转发、headers 使用 x-goog-api-key）
            r_set_gem = client.post(
                "/api/settings",
                json={
                    "ai_provider": "gemini",
                    "ai_base_url": "https://generativelanguage.googleapis.com/v1beta",
                    "ai_model": "gemini-2.5-flash",
                },
            )
            self.assertEqual(r_set_gem.status_code, 200)
            gem_reply = '{"verdict_tag":"Gemini等企稳","action_bias":"wait","confidence":81,"summary":"等待止跌。","kline_diagnosis":"偏弱","supply_demand_diagnosis":"撤单","trap_or_risk_points":["T+7"],"execution_plan":"等","wait_for_conditions":["阳线"],"holding_advice":"观望"}'
            fake_gem = mock.Mock(
                status_code=200,
                json=lambda: {"candidates": [{"content": {"parts": [{"text": gem_reply}]}}]},
            )
            with mock.patch("requests.post", return_value=fake_gem) as gem_post:
                r_gem = client.post(f"/api/items/{wid}/ai-review", json={"mode": "auto"})
                self.assertEqual(r_gem.status_code, 200)
                self.assertTrue(r_gem.json()["ok"])
                self.assertEqual(r_gem.json()["verdict_tag"], "Gemini等企稳")
                self.assertEqual(gem_post.call_args[1]["headers"].get("x-goog-api-key"), secret_ai_key)

            # 5) 异常响应中即使含密钥也必须被脱敏
            with mock.patch("requests.post", side_effect=RuntimeError(f"bad key {secret_ai_key}")):
                r_err = client.post("/api/ai/test", json={})
                self.assertEqual(r_err.status_code, 200)
                self.assertFalse(r_err.json()["ok"])
                self.assertNotIn(secret_ai_key, r_err.json()["message"])
        finally:
            getattr(app.state, "close_resources", lambda: None)()
            client.close()
            gc.collect()

    def test_agy_cli_provider_review_and_connection_test(self) -> None:
        now_ts = 1798646400
        wid = _seed_uptrend_with_last_bar(
            self.db,
            last_bar={"open": 400.0, "high": 400.0, "low": 365.0, "close": 365.0},
            now_ts=now_ts,
        )
        self.db.close()

        app = create_app(db_path=self.db_path, env_path=self.env_path, reports_dir=self.tmp_dir / "reports")
        client = TestClient(app)
        try:
            # 1) 免 API Key / 免 Base URL 保存 agy_cli 设置
            r_set = client.post(
                "/api/settings",
                json={
                    "ai_provider": "agy_cli",
                    "ai_base_url": "",
                    "ai_model": "gemini-4-hydrogen-medium",
                },
            )
            self.assertEqual(r_set.status_code, 200)
            cfg = r_set.json()
            self.assertEqual(cfg["ai_provider"], "agy_cli")
            self.assertEqual(cfg["ai_base_url"], "")
            self.assertEqual(cfg["ai_model"], "gemini-4-hydrogen-medium")

            # 2) Mock 本机 agy.exe 测试连通性
            fake_ping_proc = mock.Mock(returncode=0, stdout="OK\n", stderr="")
            with (
                mock.patch("cs2_alpha.ai_analyst.find_agy_cli_executable", return_value=r"C:\fake\agy.exe"),
                mock.patch("cs2_alpha.ai_analyst.subprocess.run", return_value=fake_ping_proc) as run_ping,
            ):
                r_test = client.post("/api/ai/test", json={})
                self.assertEqual(r_test.status_code, 200)
                t_body = r_test.json()
                self.assertTrue(t_body["ok"])
                self.assertEqual(t_body["provider"], "agy_cli")
                cmd_ping = run_ping.call_args[0][0]
                self.assertEqual(cmd_ping[0], r"C:\fake\agy.exe")
                self.assertIn("--disable-slash-commands", cmd_ping)
                self.assertIn("plan", cmd_ping)
                self.assertTrue(any(str(arg).startswith("--print=") for arg in cmd_ping))

            # 3) Mock 本机 agy.exe 执行单品研判并落库
            agy_reply = (
                '{"verdict_tag":"AGY实盘观望","action_bias":"wait","confidence":86,'
                '"summary":"光头大阴线无下影承接，暂缓接刀。","kline_diagnosis":"收破MA5。",'
                '"supply_demand_diagnosis":"大盘偏弱。","trap_or_risk_points":["急跌第一天","T+7锁仓"],'
                '"execution_plan":"等次日企稳后挂¥345低吸。","wait_for_conditions":["停止创新低"],'
                '"holding_advice":"观望等企稳。"}'
            )
            fake_rev_proc = mock.Mock(returncode=0, stdout=agy_reply, stderr="")
            with (
                mock.patch("cs2_alpha.ai_analyst.find_agy_cli_executable", return_value=r"C:\fake\agy.exe"),
                mock.patch("cs2_alpha.ai_analyst.subprocess.run", return_value=fake_rev_proc),
            ):
                r_rev = client.post(f"/api/items/{wid}/ai-review", json={"mode": "auto"})
                self.assertEqual(r_rev.status_code, 200)
                rev_body = r_rev.json()
                self.assertTrue(rev_body["ok"])
                self.assertEqual(rev_body["provider"], "agy_cli")
                self.assertEqual(rev_body["mode"], "llm")
                self.assertEqual(rev_body["verdict_tag"], "AGY实盘观望")
                self.assertEqual(rev_body["confidence"], 86)

            # 4) 未检测到 agy.exe 时返回清晰中文错误
            with mock.patch("cs2_alpha.ai_analyst.find_agy_cli_executable", return_value=None):
                r_miss = client.post("/api/ai/test", json={})
                self.assertEqual(r_miss.status_code, 200)
                self.assertFalse(r_miss.json()["ok"])
                self.assertIn("agy", r_miss.json()["message"])
        finally:
            getattr(app.state, "close_resources", lambda: None)()
            client.close()
            gc.collect()


if __name__ == "__main__":
    unittest.main()
