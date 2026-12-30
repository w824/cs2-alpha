"""V3.0 M3 回归测试：告警拆分/退避/钉钉加签/SSRF、服务端并发锁/只读隔离/CSRF/SSE/批量接口、启动器与 CLI。"""

from __future__ import annotations

import base64
import contextlib
import gc
import hashlib
import hmac
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock
from urllib.parse import parse_qs, quote_plus, urlparse

import requests
from starlette.testclient import TestClient

from cs2_alpha import alerts as alerts_mod
from cs2_alpha import cli, launcher
from cs2_alpha.data.db import Database
from cs2_alpha.data.steamdt_client import SteamDTAuthError, SteamDTClient
from cs2_alpha.server import create_app


def _make_daily_points(closes: List[float], *, start_ts: int = 1790000000) -> List[Dict[str, Any]]:
    pts: List[Dict[str, Any]] = []
    for idx, c in enumerate(closes):
        o = closes[idx - 1] if idx > 0 else c
        pts.append(
            {
                "timestamp": start_ts + idx * 86400,
                "open": round(o, 4),
                "close": round(c, 4),
                "high": round(max(o, c) * 1.016, 4),
                "low": round(min(o, c) * 0.984, 4),
            }
        )
    return pts


def _make_platforms(yp_sell: float = 120.0, yp_bid: float = 117.0) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "3001",
            "sellPrice": yp_sell,
            "sellCount": 240,
            "biddingPrice": yp_bid,
            "biddingCount": 42,
            "updateTime": 1798478000,
        },
        {
            "platform": "BUFF",
            "platformItemId": "3002",
            "sellPrice": round(yp_sell * 1.03, 2),
            "sellCount": 140,
            "biddingPrice": round(yp_sell * 0.96, 2),
            "biddingCount": 24,
            "updateTime": 1798478000,
        },
        {
            "platform": "C5",
            "platformItemId": "3003",
            "sellPrice": round(yp_sell * 1.04, 2),
            "sellCount": 70,
            "biddingPrice": round(yp_sell * 1.35, 2),
            "biddingCount": 10,
            "updateTime": 1798478000,
        },
    ]


def _seed_minimal_market(db: Database) -> tuple[int, int]:
    """写入大盘及 2 款观察池标的用于服务端与 CLI 测试。"""
    db.set_meta("youpin_seed_bundle_applied", "1")
    now_ts = int(time.time())
    broad_closes = [720.0 + i * 1.2 for i in range(25)]
    broad_start = now_ts - 25 * 86400
    db.save_broad(
        "index",
        {
            "broadMarketIndex": broad_closes[-1],
            "updateTime": now_ts - 600,
            "diffYesterday": 1.2,
            "diffYesterdayRatio": 0.16,
            "historyMarketIndexList": [[now_ts - 3600, broad_closes[-1] - 1.0], [now_ts - 600, broad_closes[-1]]],
        },
        fetched_at=now_ts - 600,
    )
    db.save_broad(
        "kline_day",
        {"granularity": "day", "points": _make_daily_points(broad_closes, start_ts=broad_start), "summary": {}},
        fetched_at=now_ts - 600,
    )

    c1 = [100.0 + i * 0.35 for i in range(45)]
    c2 = [200.0 + (0.4 if i % 2 == 0 else -0.3) for i in range(45)]
    item_start = now_ts - 45 * 86400

    id1 = db.upsert_watchlist_item(
        pool="watch",
        group_name="主力观察",
        label_cn="AK-47 | 绿色层压板 (崭新出厂)",
        market_hash_name="AK-47 | Green Laminate (Factory New)",
    )
    db.save_kline(
        "AK-47 | Green Laminate (Factory New)",
        "YOUPIN",
        "day",
        _make_daily_points(c1, start_ts=item_start),
        fetched_at=now_ts - 600,
    )
    db.save_price_snapshot(
        "AK-47 | Green Laminate (Factory New)",
        _make_platforms(yp_sell=c1[-1], yp_bid=c1[-1] * 0.985),
        avg_7d={"avgPrice": round(c1[-1] * 0.95, 2), "dataList": []},
        captured_at=now_ts - 600,
    )

    id2 = db.upsert_watchlist_item(
        pool="watch",
        group_name="备选观察",
        label_cn="USP消音版 | 小绿怪 (崭新出厂)",
        market_hash_name="USP-S | Monster Mashup (Factory New)",
    )
    db.save_kline(
        "USP-S | Monster Mashup (Factory New)",
        "YOUPIN",
        "day",
        _make_daily_points(c2, start_ts=item_start),
        fetched_at=now_ts - 600,
    )
    db.save_price_snapshot(
        "USP-S | Monster Mashup (Factory New)",
        _make_platforms(yp_sell=c2[-1], yp_bid=c2[-1] * 0.98),
        avg_7d={"avgPrice": round(c2[-1] * 1.03, 2), "dataList": []},
        captured_at=now_ts - 600,
    )
    return id1, id2


class TestV3AlertsServerCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "v3_test.db"
        self.env_path = self.tmp_dir / ".env"
        self.reports_dir = self.tmp_dir / "reports"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "STEAMDT_API_KEY": "",
                "YOUPIN_FEE_RATE": "",
                "WEBHOOK_URL": "",
                "CS2_ALPHA_PORT": "",
                "ALLOW_LOCAL_WEBHOOK": "",
            },
            clear=False,
        )
        self.env_patch.start()
        self.app = None
        self.client = None

    def tearDown(self) -> None:
        if self.app is not None:
            getattr(self.app.state, "close_resources", lambda: None)()
        if self.client is not None:
            self.client.close()
        self.client = None
        self.app = None
        gc.collect()
        self.env_patch.stop()
        self._tmp.cleanup()

    # 19. 告警拆分 5 类、止损 2h 去重与 t7_unlocked 永久单次触发
    def test_alerts_split_five_types_2h_stop_dedup_and_permanent_unlock(self) -> None:
        db = Database(self.db_path)
        try:
            mgr = alerts_mod.AlertManager(db)
            base_ts = 1798000000
            purchased_v1 = base_ts - 10 * 86400
            unlock_past = base_ts - 3600

            state_cases = [
                ("stop_triggered", "holding_stop_triggered"),
                ("trailing_stop_ma5", "holding_trailing_ma5"),
                ("take_profit_t2", "holding_t2"),
                ("take_profit_t1", "holding_t1"),
                ("overheat_trim", "holding_overheat_trim"),
            ]
            holdings_payload = []
            for idx, (h_state, _expected_type) in enumerate(state_cases, start=1):
                holdings_payload.append(
                    {
                        "id": idx,
                        "label_cn": f"测试持仓_{h_state}",
                        "current_price": 100.0,
                        "holding": {
                            "holding_state": h_state,
                            "holding_action_label": h_state,
                            "holding_advice": f"触发 {h_state}",
                            "purchased_at": purchased_v1,
                            "unlock_ts": unlock_past,
                            "net_pnl_pct": 5.0,
                            "suggested_sell_qty": 1,
                            "suggested_keep_qty": 1,
                        },
                    }
                )

            analysis = {"watchlist": [], "holdings": holdings_payload}

            # 第 1 轮：5 类持仓状态告警 + 5 条 t7_unlocked
            with mock.patch("time.time", return_value=base_ts):
                c1 = mgr.evaluate_alerts(analysis, now_ts=base_ts)
            types1 = {a["alert_type"] for a in c1}
            for _h_state, exp_type in state_cases:
                self.assertIn(exp_type, types1)
            self.assertIn("t7_unlocked", types1)
            self.assertEqual(len([a for a in c1 if a["alert_type"] == "t7_unlocked"]), 5)

            # +1 小时：所有告警（含 2h 止损与 6h 止盈）均应去重不触发
            with mock.patch("time.time", return_value=base_ts + 3600):
                c2 = mgr.evaluate_alerts(analysis, now_ts=base_ts + 3600)
            self.assertEqual(len(c2), 0)

            # +2 小时 5 秒：只有 holding_stop_triggered 允许再次触发；其余 6h 窗口仍去重，t7_unlocked 永久去重
            ts_2h = base_ts + 2 * 3600 + 5
            with mock.patch("time.time", return_value=ts_2h):
                c3 = mgr.evaluate_alerts(analysis, now_ts=ts_2h)
            self.assertEqual({a["alert_type"] for a in c3}, {"holding_stop_triggered"})

            # +10 天：t7_unlocked 针对 purchased_v1 永久去重，绝不重复触发；改变 purchased_at 后再次触发
            ts_10d = base_ts + 10 * 86400
            with mock.patch("time.time", return_value=ts_10d):
                c4 = mgr.evaluate_alerts(analysis, now_ts=ts_10d)
            self.assertNotIn("t7_unlocked", {a["alert_type"] for a in c4})

            purchased_v2 = purchased_v1 + 86400
            re_bought = [
                {
                    "id": 1,
                    "label_cn": "测试持仓_重买",
                    "current_price": 100.0,
                    "holding": {
                        "holding_state": "unlocked_hold",
                        "holding_action_label": "已解锁持有",
                        "purchased_at": purchased_v2,
                        "unlock_ts": purchased_v2 + 8 * 86400,
                        "net_pnl_pct": 1.0,
                    },
                }
            ]
            with mock.patch("time.time", return_value=ts_10d + 10):
                c5 = mgr.evaluate_alerts({"watchlist": [], "holdings": re_bought}, now_ts=ts_10d + 10)
            self.assertEqual({a["alert_type"] for a in c5}, {"t7_unlocked"})
        finally:
            db.close()

    # 20. Webhook 失败指数退避重试 2 次、alerts_log 状态落库与钉钉 HMAC-SHA256 加签
    def test_alerts_webhook_retry_backoff_and_dingtalk_hmac_sign(self) -> None:
        db = Database(self.db_path)
        try:
            secret = "SEC_TEST_SECRET_8899"
            token = "dt_secret_token_abc"
            raw_ding = f"dingtalk://{token}?secret={secret}"

            # 1) 失败前两次（Timeout + 502），第 3 次成功 -> attempts=3, sleep(0.5), sleep(1.5)
            side_effects = [
                requests.Timeout("timeout 1"),
                mock.Mock(status_code=502, text="bad gateway"),
                mock.Mock(status_code=200, text='{"errcode":0,"errmsg":"ok"}'),
            ]
            fixed_ms = 1798000000.123
            with (
                mock.patch("requests.post", side_effect=side_effects) as post_mock,
                mock.patch("cs2_alpha.alerts.time.sleep") as sleep_mock,
                mock.patch("cs2_alpha.alerts.time.time", return_value=fixed_ms),
            ):
                res = alerts_mod.send_webhook_detailed(
                    raw_ding,
                    "钉钉加签测试",
                    "正文内容",
                    max_retries=2,
                    retry_delays=(0.5, 1.5),
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["channel"], "dingtalk")
            self.assertEqual(res["attempts"], 3)
            self.assertNotIn(token, str(res["target_url"]))
            self.assertNotIn(secret, str(res["target_url"]))
            self.assertEqual([c.args[0] for c in sleep_mock.call_args_list], [0.5, 1.5])
            self.assertEqual(post_mock.call_count, 3)

            # 校验钉钉加签 URL 与 HMAC-SHA256 签名一致且剥离 secret
            called_url = post_mock.call_args[0][0]
            parsed = urlparse(called_url)
            qs = parse_qs(parsed.query)
            self.assertNotIn("secret", qs)
            self.assertEqual(qs.get("access_token"), [token])
            ts_ms_str = str(int(fixed_ms * 1000))
            self.assertEqual(qs.get("timestamp"), [ts_ms_str])
            expected_hmac = hmac.new(
                secret.encode("utf-8"),
                f"{ts_ms_str}\n{secret}".encode("utf-8"),
                digestmod=hashlib.sha256,
            ).digest()
            expected_sign_b64 = base64.b64encode(expected_hmac).decode("utf-8")
            self.assertEqual(qs.get("sign"), [expected_sign_b64])
            self.assertIn(f"sign={quote_plus(expected_sign_b64)}", called_url)

            # 2) HTTP 400 客户端错误不重试 (attempts == 1)
            with (
                mock.patch("requests.post", return_value=mock.Mock(status_code=400, text="bad request")) as p400,
                mock.patch("cs2_alpha.alerts.time.sleep") as s400,
            ):
                r400 = alerts_mod.send_webhook_detailed("feishu://tok_400", "T", "D", max_retries=2)
            self.assertFalse(r400["ok"])
            self.assertEqual(r400["attempts"], 1)
            self.assertEqual(p400.call_count, 1)
            self.assertEqual(s400.call_count, 0)

            # 3) AlertManager.evaluate_alerts 落库 webhook_status / webhook_attempts / webhook_error
            db.update_settings({"webhook_url": "feishu://tok_mgr_fail"})
            mgr = alerts_mod.AlertManager(db)
            analysis = {
                "watchlist": [
                    {
                        "id": 11,
                        "label_cn": "测试低吸",
                        "current_price": 90.0,
                        "alert_low": 95.0,
                    }
                ],
                "holdings": [],
            }
            with (
                mock.patch("requests.post", return_value=mock.Mock(status_code=503, text="unavailable")),
                mock.patch("cs2_alpha.alerts.time.sleep"),
            ):
                created = mgr.evaluate_alerts(analysis, now_ts=1798000500)
            self.assertEqual(len(created), 1)
            rows = db.list_alerts(limit=10)
            self.assertEqual(rows[0]["webhook_status"], "failed")
            self.assertEqual(rows[0]["webhook_attempts"], 3)
            self.assertIn("503", rows[0]["webhook_error"])
        finally:
            db.close()

    # 21. SSRF 私网/回环拦截、Clash FakeIP 放行与 ALLOW_LOCAL_WEBHOOK=1 开关
    def test_alerts_ssrf_private_loopback_blocked_and_allow_env(self) -> None:
        blocked_targets = [
            "http://127.0.0.1:8080/hook",
            "https://10.0.0.1/hook",
            "https://172.16.0.10/hook",
            "https://192.168.1.50/hook",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]:9000/hook",
            "http://198.18.0.1/hook",  # 字面量 198.18.0.0/15 必须拦截
            "http://localhost:8000/hook",
            "http://internal.localhost/hook",
            "https://printer.local/hook",
            "https://db.internal/hook",
        ]
        for url in blocked_targets:
            with self.subTest(blocked=url), mock.patch("requests.post") as post_mock:
                res = alerts_mod.send_webhook_detailed(url, "SSRF", "测试")
                self.assertFalse(res["ok"])
                self.assertEqual(res["attempts"], 0)
                self.assertIn("SSRF", res["message"])
                self.assertEqual(post_mock.call_count, 0)

        # DNS 解析至私网/回环 IP 拦截
        private_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 443))]
        with (
            mock.patch("cs2_alpha.alerts.socket.getaddrinfo", return_value=private_dns),
            mock.patch("requests.post") as post_mock,
        ):
            res_dns_priv = alerts_mod.send_webhook_detailed("https://hooks.example.com/p1", "SSRF", "测试")
            self.assertFalse(res_dns_priv["ok"])
            self.assertEqual(post_mock.call_count, 0)

        # Clash/TUN FakeIP (198.18.0.2) DNS 解析放行；socket.gaierror 放行
        fakeip_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.2", 443))]
        ok_resp = mock.Mock(status_code=200, text="ok")
        with (
            mock.patch("cs2_alpha.alerts.socket.getaddrinfo", return_value=fakeip_dns),
            mock.patch("requests.post", return_value=ok_resp) as post_mock,
        ):
            res_fakeip = alerts_mod.send_webhook_detailed("https://hooks.example.com/p2", "SSRF", "FakeIP放行")
            self.assertTrue(res_fakeip["ok"])
            self.assertEqual(post_mock.call_count, 1)

        with (
            mock.patch("cs2_alpha.alerts.socket.getaddrinfo", side_effect=socket.gaierror("offline")),
            mock.patch("requests.post", return_value=ok_resp) as post_mock,
        ):
            res_gai = alerts_mod.send_webhook_detailed("https://offline.example.invalid/p3", "SSRF", "gaierror放行")
            self.assertTrue(res_gai["ok"])
            self.assertEqual(post_mock.call_count, 1)

        # ALLOW_LOCAL_WEBHOOK=1 显式放行本地与私网调试目标
        with (
            mock.patch.dict(os.environ, {"ALLOW_LOCAL_WEBHOOK": "1"}, clear=False),
            mock.patch("requests.post", return_value=ok_resp) as post_mock,
        ):
            res_allow = alerts_mod.send_webhook_detailed("http://127.0.0.1:9999/hook", "Local", "放行")
            self.assertTrue(res_allow["ok"])
            self.assertEqual(post_mock.call_count, 1)

    # 22. 服务端并发 /api/refresh 409 锁与纯 GET 只读隔离（不写 signal_history）
    def test_server_refresh_lock_409_and_readonly_get_isolation(self) -> None:
        db = Database(self.db_path)
        try:
            id1, id2 = _seed_minimal_market(db)
        finally:
            db.close()

        self.app = create_app(db_path=self.db_path, env_path=self.env_path, reports_dir=self.reports_dir)
        self.client = TestClient(self.app)

        # 配置 API Key
        r_set = self.client.post("/api/settings", json={"api_key": "sk-lock-test-12345678"})
        self.assertEqual(r_set.status_code, 200)

        # 1) 纯 GET 路由（dashboard / item detail / radar / compare / export）绝不写入 signal_history 或 alerts_log
        for url in (
            "/api/dashboard",
            f"/api/items/{id1}",
            "/api/radar",
            f"/api/compare?ids={id1},{id2}",
            "/api/export/report",
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"GET {url} 失败: {resp.text}")

        db_check = Database(self.db_path)
        try:
            self.assertEqual(len(db_check.list_signal_history()), 0)
            self.assertEqual(len(db_check.list_alerts()), 0)
        finally:
            db_check.close()

        # 2) 并发刷新锁：模拟正在刷新时，第二个 /api/refresh 立即返回 409；import(auto_fetch=True) 降级本地入库返回 200
        entered_event = threading.Event()
        release_event = threading.Event()

        def blocking_refresh(*_args, **_kwargs) -> Dict[str, Any]:
            entered_event.set()
            release_event.wait(timeout=5.0)
            return {"refreshed": 2, "total_targets": 2, "errors": [], "quota_exceeded": False, "refresh_mode": "full"}

        res_holder: Dict[str, Any] = {}
        with mock.patch.object(SteamDTClient, "refresh_watchlist_items", side_effect=blocking_refresh):
            t1 = threading.Thread(target=lambda: res_holder.update({"r1": self.client.post("/api/refresh", json={})}))
            t1.start()
            self.assertTrue(entered_event.wait(timeout=3.0))

            r_conflict = self.client.post("/api/refresh", json={})
            self.assertEqual(r_conflict.status_code, 409)
            self.assertIn("刷新任务正在执行中", r_conflict.text)

            r_imp = self.client.post(
                "/api/items/import",
                json={
                    "items": [
                        {
                            "pool": "watch",
                            "label_cn": "沙漠之鹰 | 轻轨 (崭新出厂)",
                            "market_hash_name": "Desert Eagle | Light Rail (Factory New)",
                        }
                    ],
                    "auto_fetch": True,
                },
            )
            self.assertEqual(r_imp.status_code, 200)
            self.assertIn("跳过并发拉取", r_imp.json()["fetch_note"])

            release_event.set()
            t1.join(timeout=5.0)

        r1 = res_holder["r1"]
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.json()["ok"])
        # POST /api/refresh 传入 persist_signals=True，应回填 signal_history 且报告落入隔离 reports_dir
        db_after = Database(self.db_path)
        try:
            self.assertGreaterEqual(len(db_after.list_signal_history()), 2)
        finally:
            db_after.close()
        self.assertTrue((self.reports_dir / "latest_signal_report.md").exists())

    # 23. LocalOriginGuardMiddleware 跨站拦截与设置/看板敏感信息脱敏
    def test_server_csrf_origin_guard_and_webhook_proxy_masking(self) -> None:
        db = Database(self.db_path)
        try:
            _seed_minimal_market(db)
        finally:
            db.close()

        self.app = create_app(db_path=self.db_path, env_path=self.env_path, reports_dir=self.reports_dir)
        self.client = TestClient(self.app)

        # 外部 Origin / Referer / 非本机 Host 拦截为 403；GET 不拦截
        self.assertEqual(self.client.get("/api/settings", headers={"Origin": "https://evil.example"}).status_code, 200)
        self.assertEqual(
            self.client.post(
                "/api/settings",
                json={"horizon": "mid"},
                headers={"Origin": "https://evil.example"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/settings",
                json={"horizon": "mid"},
                headers={"Referer": "https://attacker.example/csrf.html"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/settings",
                json={"horizon": "mid"},
                headers={"Host": "evil.example:8765"},
            ).status_code,
            403,
        )

        # 本机 Origin 放行并验证 webhook + proxy 脱敏与掩码回传不覆盖
        secret_hook = "dingtalk://dt_tok_sensitive_999?secret=SEC_VERY_SECRET_123"
        secret_proxy = "http://admin_user:super_secret_pwd@127.0.0.1:7897"
        r_save = self.client.post(
            "/api/settings",
            json={"webhook_url": secret_hook, "proxy_url": secret_proxy, "t7_rule": "steam_midnight", "fee_cap_cny": 100.0},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        self.assertEqual(r_save.status_code, 200)
        s_json = r_save.json()
        self.assertNotIn("webhook_url", s_json)
        self.assertTrue(s_json["has_webhook"])
        self.assertIn("****", s_json["masked_webhook_url"])
        self.assertNotIn("dt_tok_sensitive_999", r_save.text)
        self.assertNotIn("SEC_VERY_SECRET_123", r_save.text)
        self.assertEqual(s_json["proxy_url"], "http://admin_user:****@127.0.0.1:7897")
        self.assertNotIn("super_secret_pwd", r_save.text)

        # 掩码回传不得覆盖数据库原值
        r_mask_post = self.client.post(
            "/api/settings",
            json={
                "webhook_url": s_json["masked_webhook_url"],
                "proxy_url": s_json["proxy_url"],
                "horizon": "short",
            },
        )
        self.assertEqual(r_mask_post.status_code, 200)
        db_check = Database(self.db_path)
        try:
            raw_settings = db_check.get_settings()
            self.assertEqual(raw_settings["webhook_url"], secret_hook)
            self.assertEqual(raw_settings["proxy_url"], secret_proxy)
        finally:
            db_check.close()

        # /api/dashboard 的 settings 剔除 webhook_url 与 proxy_url
        r_dash = self.client.get("/api/dashboard")
        self.assertEqual(r_dash.status_code, 200)
        dash_settings = r_dash.json()["settings"]
        self.assertNotIn("webhook_url", dash_settings)
        self.assertNotIn("proxy_url", dash_settings)
        self.assertTrue(dash_settings["has_webhook"])
        self.assertEqual(dash_settings["fee_cap_cny"], 100.0)

    # 24. SSE /api/events 实时推送与批量删/改分组接口
    def test_server_sse_events_and_batch_watchlist_endpoints(self) -> None:
        db = Database(self.db_path)
        try:
            id1, id2 = _seed_minimal_market(db)
        finally:
            db.close()

        self.app = create_app(db_path=self.db_path, env_path=self.env_path, reports_dir=self.reports_dir)
        self.client = TestClient(self.app)

        # 1) SSE /api/events：先阻塞读取首帧 connected（确保订阅者已注册），再广播 data_updated 并关闭订阅流
        server_ctx = self.app.state.server_ctx
        with self.client.stream("GET", "/api/events") as sse_resp:
            self.assertEqual(sse_resp.status_code, 200)
            self.assertIn("text/event-stream", sse_resp.headers.get("content-type", ""))
            chunks = sse_resp.iter_text()
            first_chunk = next(chunks, "")
            self.assertIn("event: connected", first_chunk)
            self.assertIn("db_write_version", first_chunk)

            server_ctx.broadcast_event("test_push", new_alerts_count=2)
            server_ctx.close_sse_subscribers()
            rest_text = "".join(chunks)

        self.assertIn("event: data_updated", rest_text)
        self.assertIn("test_push", rest_text)

        # 2) batch-group 参数校验与正常更新
        self.assertEqual(self.client.post("/api/items/batch-group", json={"item_ids": [], "group_name": "G"}).status_code, 400)
        self.assertEqual(self.client.post("/api/items/batch-group", json={"item_ids": [id1], "group_name": ""}).status_code, 400)

        r_grp = self.client.post(
            "/api/items/batch-group",
            json={"item_ids": [id1, id2], "group_name": "V3核心池"},
        )
        self.assertEqual(r_grp.status_code, 200)
        self.assertEqual(r_grp.json()["updated_count"], 2)

        # 3) batch-delete 参数校验与正常删除
        self.assertEqual(self.client.post("/api/items/batch-delete", json={"item_ids": ["bad"]}).status_code, 400)
        r_del = self.client.post("/api/items/batch-delete", json={"item_ids": [id1, id2]})
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.json()["deleted_count"], 2)
        self.assertEqual(self.client.get(f"/api/items/{id1}").status_code, 404)

    # 25. Launcher 健康 app 标识、.env 端口优先级与 /api/admin/shutdown 优雅停机
    def test_launcher_app_health_check_and_graceful_shutdown(self) -> None:
        # 1) 端口解析优先级：explicit_port > .env CS2_ALPHA_PORT > 8765
        self.env_path.write_text("CS2_ALPHA_PORT=9876\n", encoding="utf-8")
        self.assertEqual(launcher.resolve_default_port(None, env_path=self.env_path), 9876)
        self.assertEqual(launcher.resolve_default_port(8899, env_path=self.env_path), 8899)

        # 2) get_running_health 校验 ok==True 且 app=="cs2_alpha"
        with mock.patch(
            "cs2_alpha.launcher.requests.get",
            return_value=mock.Mock(status_code=200, json=lambda: {"ok": True, "app": "other_app"}),
        ):
            self.assertIsNone(launcher.get_running_health("127.0.0.1", 8765))

        with mock.patch(
            "cs2_alpha.launcher.requests.get",
            return_value=mock.Mock(status_code=200, json=lambda: {"ok": True, "app": "cs2_alpha", "version": "2.0.0"}),
        ):
            h = launcher.get_running_health("127.0.0.1", 8765)
            self.assertIsNotNone(h)
            self.assertEqual(h["app"], "cs2_alpha")

        # 3) /api/admin/shutdown 安全触发 shutdown_callback
        db = Database(self.db_path)
        try:
            _seed_minimal_market(db)
        finally:
            db.close()

        self.app = create_app(db_path=self.db_path, env_path=self.env_path, reports_dir=self.reports_dir)
        shutdown_called = {"flag": False}
        self.app.state.shutdown_callback = lambda: shutdown_called.update({"flag": True})
        self.client = TestClient(self.app)

        r_shut = self.client.post("/api/admin/shutdown")
        self.assertEqual(r_shut.status_code, 200)
        self.assertTrue(r_shut.json()["ok"])
        self.assertTrue(r_shut.json()["shutting_down"])
        self.assertTrue(shutdown_called["flag"])

        # 4) restart_if_stale_or_requested 优先走优雅停机，无需强杀 PID
        with (
            mock.patch(
                "cs2_alpha.launcher.get_running_health",
                return_value={"ok": True, "app": "cs2_alpha", "code_mtime_ns": 100, "pid": 55555},
            ),
            mock.patch("cs2_alpha.launcher.compute_local_code_mtime_ns", return_value=200),
            mock.patch("cs2_alpha.launcher._request_graceful_shutdown", return_value=True) as mock_gs,
            mock.patch("cs2_alpha.launcher._is_port_bindable", return_value=True),
            mock.patch("cs2_alpha.launcher._terminate_stale_python_pid") as mock_kill,
        ):
            self.assertTrue(launcher.restart_if_stale_or_requested("127.0.0.1", 8765))
            mock_gs.assert_called_once_with("127.0.0.1", 8765)
            mock_kill.assert_not_called()

    # 26. CLI V3 新增子命令（holding close / position / refresh --mode / radar / compare / test-webhook）与密钥脱敏
    def test_cli_v3_subcommands_and_secret_sanitization(self) -> None:
        db = Database(self.db_path)
        try:
            id1, id2 = _seed_minimal_market(db)
            hid = db.upsert_watchlist_item(
                pool="holding",
                group_name="持仓测试",
                label_cn="M4A1 消音型 | 印花集 (崭新出厂)",
                market_hash_name="M4A1-S | Printstream (Factory New)",
                cost_price=100.0,
                purchased_at=int(time.time()) - 9 * 86400,
                quantity=2,
            )
            db.save_kline(
                "M4A1-S | Printstream (Factory New)",
                "YOUPIN",
                "day",
                _make_daily_points([100.0 + i * 0.4 for i in range(40)], start_ts=int(time.time()) - 40 * 86400),
            )
            db.save_price_snapshot(
                "M4A1-S | Printstream (Factory New)",
                _make_platforms(yp_sell=120.0, yp_bid=117.0),
            )
        finally:
            db.close()

        common_args = ["--db-path", str(self.db_path), "--env-path", str(self.env_path)]
        secret_key = "sk-cli-v3-secret-99887766"

        def _run_cli(argv: List[str]) -> tuple[int, str, str]:
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc = cli.main(argv + common_args)
            return rc, out_buf.getvalue(), err_buf.getvalue()

        # 1) position：严格校验真实金额/凯利比例/回撤/净利/分批挂单/风控说明渲染（杜绝键名错配导致 None / -- / ¥— / —%）
        rc_pos, out_pos, _ = _run_cli(["position", "--item-id", str(id1), "--budget", "5000", "--max-risk", "5"])
        self.assertEqual(rc_pos, 0)
        self.assertIn("Half-Kelly", out_pos)
        self.assertIn("推荐买入数量", out_pos)
        for bad_tok in ("None", "--", "¥—", "—%"):
            self.assertNotIn(bad_tok, out_pos)
        self.assertIn("预计投入资金: ¥", out_pos)
        self.assertIn("全凯利=", out_pos)
        self.assertIn("半凯利=", out_pos)
        self.assertIn("CRO单品35%上限=¥", out_pos)
        self.assertIn("单笔风险上限=¥", out_pos)
        self.assertIn("T+7最坏回撤=", out_pos)
        self.assertIn("T1预期净利=¥", out_pos)
        self.assertIn("T2预期净利=¥", out_pos)
        self.assertIn("风控说明:", out_pos)
        self.assertRegex(out_pos, r"预计投入资金:\s*¥\d+(?:\.\d+)?")
        self.assertRegex(out_pos, r"全凯利=\d+(?:\.\d+)?%\s*\|\s*半凯利=\d+(?:\.\d+)?%")
        self.assertRegex(out_pos, r"T\+7最坏回撤=¥-?\d+(?:\.\d+)?")
        self.assertRegex(out_pos, r"T1预期净利=¥-?\d+(?:\.\d+)?\s*\|\s*T2预期净利=¥-?\d+(?:\.\d+)?")

        # 对非超买标的执行 position，额外验证分批挂求购建议金额字段完整无 None/--/¥—/—%
        rc_pos2, out_pos2, _ = _run_cli(["position", "--item-id", str(id2), "--budget", "5000", "--max-risk", "5"])
        self.assertEqual(rc_pos2, 0)
        for bad_tok in ("None", "--", "¥—", "—%"):
            self.assertNotIn(bad_tok, out_pos2)
        if "分批挂求购建议:" in out_pos2:
            self.assertRegex(out_pos2, r"@\s*¥\d+(?:\.\d+)?\s*（小计\s*¥\d+(?:\.\d+)?）")

        # 2) radar
        rc_rad, out_rad, _ = _run_cli(["radar", "--horizon", "swing"])
        self.assertEqual(rc_rad, 0)
        self.assertIn("悠悠 vs BUFF 折价榜", out_rad)
        self.assertIn("BOLL 极致收口榜", out_rad)

        # 3) compare
        rc_cmp, out_cmp, _ = _run_cli(["compare", "--ids", f"{id1},{id2}", "--days", "30"])
        self.assertEqual(rc_cmp, 0)
        self.assertIn("同屏横向 PK 对比", out_cmp)

        # 4) holding close（部分平仓 1 件）
        rc_cls, out_cls, _ = _run_cli(
            ["holding", "close", "--item-id", str(hid), "--sell-price", "125.0", "--qty", "1", "--note", "部分止盈"]
        )
        self.assertEqual(rc_cls, 0)
        self.assertIn("平仓结算完成", out_cls)
        self.assertIn("剩余持仓 1 件", out_cls)

        # 5) test-webhook（max_retries=0）
        with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text="ok")) as post_mock:
            rc_wh, out_wh, _ = _run_cli(["test-webhook", "--url", "feishu://cli_hook_tok"])
        self.assertEqual(rc_wh, 0)
        self.assertIn("成功", out_wh)
        self.assertEqual(post_mock.call_count, 1)

        # 6) refresh --mode prices 与鉴权报错密钥脱敏
        self.env_path.write_text(f"STEAMDT_API_KEY={secret_key}\n", encoding="utf-8")
        with mock.patch.object(
            SteamDTClient,
            "refresh_watchlist_items",
            return_value={
                "refreshed": 2,
                "total_targets": 2,
                "quota_exceeded": False,
                "errors": [],
                "refresh_mode": "prices_only",
            },
        ) as ref_mock:
            rc_ref, out_ref, _ = _run_cli(["refresh", "--mode", "prices"])
        self.assertEqual(rc_ref, 0)
        ref_mock.assert_called_once_with(item_ids=None, refresh_mode="prices_only")
        self.assertIn("prices_only", out_ref)

        with mock.patch.object(
            SteamDTClient,
            "refresh_watchlist_items",
            side_effect=SteamDTAuthError(f"invalid token {secret_key}"),
        ):
            rc_err, out_err, err_err = _run_cli(["refresh", "--mode", "full"])
        self.assertEqual(rc_err, 1)
        self.assertNotIn(secret_key, out_err + err_err)
        self.assertIn("****", err_err)


if __name__ == "__main__":
    unittest.main()
