"""V2.0 M3 测试：后台定时巡检熔断恢复与 8 大多渠道 Webhook 通知解析/发送。"""

from __future__ import annotations

import asyncio
import gc
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest import mock

import requests
from starlette.testclient import TestClient

from cs2_alpha import alerts as alerts_mod
from cs2_alpha.alerts import AlertManager, detect_webhook_channel, is_supported_webhook_url, resolve_webhook_target, send_webhook_detailed
from cs2_alpha.data.db import Database
from cs2_alpha.data.steamdt_client import SteamDTAuthError, SteamDTClient, SteamDTQuotaError
from cs2_alpha.scheduler import AutoRefreshScheduler
from cs2_alpha.server import create_app


class TestV2Scheduler(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db = Database(self.tmp_dir / "sched.db")
        self.env_path = self.tmp_dir / ".env"
        self.env_patch = mock.patch.dict(os.environ, {"STEAMDT_API_KEY": ""}, clear=False)
        self.env_patch.start()
        self.client = SteamDTClient(self.db, env_path=self.env_path)

    async def asyncTearDown(self) -> None:
        self.env_patch.stop()
        self.db.close()
        self._tmp.cleanup()

    async def test_default_disabled_and_no_api_key_skip(self) -> None:
        settings = self.db.get_settings()
        self.assertFalse(settings["auto_refresh_enabled"])
        self.assertEqual(settings["auto_refresh_interval_min"], 60)

        sched = AutoRefreshScheduler(self.db, self.client)
        status0 = sched.get_status()
        self.assertFalse(status0["enabled"])
        self.assertFalse(status0["running"])
        self.assertFalse(status0["paused_due_to_quota"])
        self.assertFalse(status0["has_api_key"])

        with mock.patch.object(self.client, "refresh_watchlist_items") as refresh_mock:
            res = await sched.run_once()
            self.assertEqual(refresh_mock.call_count, 0)

        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "no_api_key")

    async def test_run_once_success_and_loop_lifecycle(self) -> None:
        self.client.save_api_key_to_env("sk-test-sched-ok-123456")
        self.db.update_settings({"auto_refresh_enabled": True, "auto_refresh_interval_min": 30})
        sched = AutoRefreshScheduler(self.db, self.client, interval_override_sec=0.05)

        fake_analysis = {"analyzed_at": 1798500000, "watchlist": [], "holdings": []}
        with mock.patch.object(
            self.client,
            "refresh_watchlist_items",
            return_value={"refreshed": 2, "total_targets": 2, "quota_exceeded": False, "errors": []},
        ) as refresh_mock, mock.patch(
            "cs2_alpha.scheduler.analyze_market_snapshot", return_value=fake_analysis
        ) as analyze_mock, mock.patch.object(
            AlertManager, "evaluate_alerts", return_value=[{"id": 1}]
        ) as alert_mock:
            res = await sched.run_once()
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["refreshed"], 2)
            self.assertEqual(res["alerts_triggered"], 1)
            self.assertEqual(refresh_mock.call_count, 1)
            self.assertEqual(analyze_mock.call_count, 1)
            self.assertEqual(alert_mock.call_count, 1)

            st = sched.get_status()
            self.assertIsNotNone(st["last_run_at"])
            self.assertIsNone(st["last_error"])

            # 测试后台协程启动 -> 自动触发至少一次 -> 干净停止
            await sched.start()
            self.assertTrue(sched.get_status()["running"])
            await asyncio.sleep(0.14)
            self.assertGreaterEqual(refresh_mock.call_count, 2)
            await sched.stop()
            self.assertFalse(sched.get_status()["running"])

    async def test_scheduler_digest_sent_when_enabled(self) -> None:
        self.client.save_api_key_to_env("sk-test-digest-ok-999999")
        self.db.update_settings(
            {
                "auto_refresh_enabled": True,
                "scheduler_digest_enabled": True,
                "webhook_url": "sct://SCT_DIGEST_TEST_01",
            }
        )
        sched = AutoRefreshScheduler(self.db, self.client)
        fake_analysis = {
            "analyzed_at": 1798598925,
            "broad": {
                "regime_cn": "偏多震荡",
                "index_now": 749.37,
                "diff_yesterday_ratio_pct": 0.42,
                "regime_hint": "可逢低分批关注高评分标的。",
            },
            "holdings": [
                {
                    "id": 26,
                    "label_cn": "沙漠之鹰 | 轻轨 (崭新出厂)",
                    "quantity": 3,
                    "cost_price": 92.0,
                    "current_price": 95.5,
                    "holding": {
                        "quantity": 3,
                        "cost_price": 92.0,
                        "net_pnl_pct": 1.73,
                        "holding_state": "locked_hold",
                        "holding_action_label": "T+7 锁仓观察",
                        "unlock_ts": 1799222400,
                    },
                }
            ],
            "watchlist": [
                {
                    "id": 7,
                    "label_cn": "AK-47 | 绿色层压板 (崭新出厂)",
                    "current_price": 325.0,
                    "total_score": 81.5,
                    "signal_tier": "buy",
                    "signal_label": "建议分批低吸",
                    "data_insufficient": False,
                    "risk_veto": {"triggered": False},
                    "levels": {"buy_low": 303.0, "buy_high": 329.0, "t1_price": 364.0, "stop_loss": 274.0},
                }
            ],
        }
        fake_resp = mock.Mock(status_code=200, text='{"code":0,"message":""}')
        with mock.patch.object(
            self.client,
            "refresh_watchlist_items",
            return_value={"refreshed": 2, "total_targets": 2, "quota_exceeded": False, "errors": []},
        ), mock.patch(
            "cs2_alpha.scheduler.analyze_market_snapshot", return_value=fake_analysis
        ), mock.patch("requests.post", return_value=fake_resp) as post_mock:
            res = await sched.run_once()
            self.assertTrue(res["ok"])
            self.assertTrue(res["digest_sent"])
            post_mock.assert_called_once()
            sent_payload = post_mock.call_args[1]["json"]
            self.assertIn("CS2 定时巡检简报", sent_payload["title"])
            self.assertIn("偏多震荡", sent_payload["desp"])
            self.assertIn("沙漠之鹰 | 轻轨", sent_payload["desp"])
            self.assertIn("AK-47 | 绿色层压板", sent_payload["desp"])
            self.assertIn("★已入低吸区", sent_payload["desp"])

    async def test_quota_error_and_quota_flag_circuit_breaker_and_recovery(self) -> None:
        raw_key = "sk-secret-quota-88889999"
        self.client.save_api_key_to_env(raw_key)
        self.db.update_settings(
            {
                "auto_refresh_enabled": True,
                "webhook_url": "feishu://test_token_001",
            }
        )
        sched = AutoRefreshScheduler(self.db, self.client)

        ok_resp = mock.Mock(status_code=200, text="ok")
        # 1) 抛出 SteamDTQuotaError 立即熔断，写入告警并关闭 auto_refresh_enabled
        with mock.patch.object(
            self.client,
            "refresh_watchlist_items",
            side_effect=SteamDTQuotaError(f"429 quota exceeded for {raw_key}"),
        ) as refresh_mock, mock.patch("requests.post", return_value=ok_resp) as post_mock:
            res1 = await sched.run_once()
            self.assertEqual(refresh_mock.call_count, 1)
            self.assertEqual(post_mock.call_count, 1)

        self.assertFalse(res1["ok"])
        self.assertEqual(res1["status"], "paused")
        self.assertEqual(res1["alert_type"], "scheduler_quota_paused")
        self.assertTrue(res1["webhook_sent"])
        self.assertTrue(sched.paused_due_to_quota)
        self.assertFalse(self.db.get_settings()["auto_refresh_enabled"])
        self.assertNotIn(raw_key, str(sched.get_status()))

        alerts = self.db.list_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["alert_type"], "scheduler_quota_paused")
        self.assertNotIn(raw_key, alerts[0]["detail"])

        # 2) 熔断后再次调用 run_once 绝不重试远程刷新
        with mock.patch.object(self.client, "refresh_watchlist_items") as refresh_mock2:
            res2 = await sched.run_once()
            self.assertEqual(refresh_mock2.call_count, 0)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["status"], "paused")
        self.assertEqual(res2["reason"], "paused_due_to_quota")

        # 3) 重设 auto_refresh_enabled=True 后自动解除熔断恢复
        new_settings = self.db.update_settings({"auto_refresh_enabled": True})
        sched.notify_settings_updated(new_settings)
        self.assertFalse(sched.paused_due_to_quota)
        self.assertIsNone(sched.last_error)

        # 4) 返回值显式 quota_exceeded=True 同样立即熔断
        with mock.patch.object(
            self.client,
            "refresh_watchlist_items",
            return_value={"refreshed": 1, "total_targets": 3, "quota_exceeded": True, "errors": ["今日配额已耗尽"]},
        ) as refresh_mock3, mock.patch("requests.post", return_value=ok_resp):
            res3 = await sched.run_once()
            self.assertEqual(refresh_mock3.call_count, 1)
        self.assertFalse(res3["ok"])
        self.assertEqual(res3["status"], "paused")
        self.assertTrue(res3["quota_exceeded"])
        self.assertTrue(sched.paused_due_to_quota)
        self.assertFalse(self.db.get_settings()["auto_refresh_enabled"])

    async def test_auth_error_circuit_breaker_and_key_masking(self) -> None:
        raw_key = "sk-auth-secret-77776666"
        self.client.save_api_key_to_env(raw_key)
        self.db.update_settings({"auto_refresh_enabled": True})
        sched = AutoRefreshScheduler(self.db, self.client)

        with mock.patch.object(
            self.client,
            "refresh_watchlist_items",
            side_effect=SteamDTAuthError(f"401 invalid api key {raw_key}"),
        ) as refresh_mock:
            res = await sched.run_once()
            self.assertEqual(refresh_mock.call_count, 1)

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "paused")
        self.assertEqual(res["alert_type"], "scheduler_auth_error")
        self.assertTrue(sched.paused_due_to_quota)
        self.assertFalse(self.db.get_settings()["auto_refresh_enabled"])
        self.assertNotIn(raw_key, res["error"])
        self.assertNotIn(raw_key, str(sched.get_status()))

        alerts = self.db.list_alerts()
        self.assertEqual(alerts[0]["alert_type"], "scheduler_auth_error")
        self.assertNotIn(raw_key, alerts[0]["detail"])


class TestV2AlertsMultiChannel(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "alerts.db")

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_eight_channels_standard_and_short_schemes_and_payloads(self) -> None:
        # 16 条用例：8 大渠道 x（标准 HTTPS URL + Apprise 短协议）
        cases: List[Tuple[str, str, str, str, Dict[str, Any]]] = [
            (
                "feishu_std",
                "https://open.feishu.cn/open-apis/bot/v2/hook/fs_tok_1",
                "feishu",
                "https://open.feishu.cn/open-apis/bot/v2/hook/fs_tok_1",
                {"msg_type": "text", "content": {"text": "【测试标题】\n测试正文"}},
            ),
            (
                "feishu_short",
                "feishu://fs_tok_2",
                "feishu",
                "https://open.feishu.cn/open-apis/bot/v2/hook/fs_tok_2",
                {"msg_type": "text", "content": {"text": "【测试标题】\n测试正文"}},
            ),
            (
                "wecom_std",
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wc_key_1",
                "wecom",
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wc_key_1",
                {"msgtype": "markdown", "markdown": {"content": "**测试标题**\n测试正文"}},
            ),
            (
                "wecom_short",
                "wecom://wc_key_2",
                "wecom",
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wc_key_2",
                {"msgtype": "markdown", "markdown": {"content": "**测试标题**\n测试正文"}},
            ),
            (
                "dingtalk_std",
                "https://oapi.dingtalk.com/robot/send?access_token=dt_tok_1",
                "dingtalk",
                "https://oapi.dingtalk.com/robot/send?access_token=dt_tok_1",
                {"msgtype": "markdown", "markdown": {"title": "测试标题", "text": "### 测试标题\n测试正文"}},
            ),
            (
                "dingtalk_short",
                "dingtalk://dt_tok_2",
                "dingtalk",
                "https://oapi.dingtalk.com/robot/send?access_token=dt_tok_2",
                {"msgtype": "markdown", "markdown": {"title": "测试标题", "text": "### 测试标题\n测试正文"}},
            ),
            (
                "sctapi_std",
                "https://sctapi.ftqq.com/SCT12345.send",
                "sctapi",
                "https://sctapi.ftqq.com/SCT12345.send",
                {"title": "测试标题", "desp": "测试正文"},
            ),
            (
                "sctapi_short",
                "sct://SCT67890",
                "sctapi",
                "https://sctapi.ftqq.com/SCT67890.send",
                {"title": "测试标题", "desp": "测试正文"},
            ),
            (
                "pushplus_std",
                "https://www.pushplus.plus/send?token=pp_tok_1",
                "pushplus",
                "https://www.pushplus.plus/send",
                {"token": "pp_tok_1", "title": "测试标题", "content": "测试正文", "template": "markdown"},
            ),
            (
                "pushplus_short",
                "pushplus://pp_tok_2",
                "pushplus",
                "https://www.pushplus.plus/send",
                {"token": "pp_tok_2", "title": "测试标题", "content": "测试正文", "template": "markdown"},
            ),
            (
                "bark_std",
                "https://api.day.app/bk_key_1",
                "bark",
                "https://api.day.app/bk_key_1",
                {"title": "测试标题", "body": "测试正文", "group": "CS2Alpha"},
            ),
            (
                "bark_short_custom_host",
                "bark://bark.custom.example/bk_key_2",
                "bark",
                "https://bark.custom.example/bk_key_2",
                {"title": "测试标题", "body": "测试正文", "group": "CS2Alpha"},
            ),
            (
                "telegram_std",
                "https://api.telegram.org/bot123456:ABC_DEF/sendMessage?chat_id=-100112233",
                "telegram",
                "https://api.telegram.org/bot123456:ABC_DEF/sendMessage",
                {"chat_id": "-100112233", "text": "【测试标题】\n测试正文"},
            ),
            (
                "telegram_short",
                "tgram://987654:XYZ_UVW/-100445566",
                "telegram",
                "https://api.telegram.org/bot987654:XYZ_UVW/sendMessage",
                {"chat_id": "-100445566", "text": "【测试标题】\n测试正文"},
            ),
            (
                "json_std",
                "https://hooks.example.com/v1/notify",
                "json",
                "https://hooks.example.com/v1/notify",
                {
                    "msg_type": "text",
                    "content": {"text": "【测试标题】\n测试正文"},
                    "alert_type": "price_below_low",
                    "title": "测试标题",
                    "detail": "测试正文",
                    "item_id": 7,
                    "created_at": 1798500000,
                },
            ),
            (
                "json_short",
                "json://hooks.example.com/v2/notify",
                "json",
                "https://hooks.example.com/v2/notify",
                {
                    "msg_type": "text",
                    "content": {"text": "【测试标题】\n测试正文"},
                    "alert_type": "price_below_low",
                    "title": "测试标题",
                    "detail": "测试正文",
                    "item_id": 7,
                    "created_at": 1798500000,
                },
            ),
        ]

        extra = {"alert_type": "price_below_low", "item_id": 7, "created_at": 1798500000}
        mgr = AlertManager(self.db)
        domestic_cases = {
            "feishu_std",
            "feishu_short",
            "wecom_std",
            "wecom_short",
            "dingtalk_std",
            "dingtalk_short",
            "sctapi_std",
            "sctapi_short",
            "pushplus_std",
            "pushplus_short",
        }

        for label, raw_url, exp_ch, exp_target, exp_payload in cases:
            with self.subTest(case=label):
                self.assertTrue(is_supported_webhook_url(raw_url))
                self.assertEqual(detect_webhook_channel(raw_url), exp_ch)
                self.assertEqual(resolve_webhook_target(raw_url), (exp_ch, exp_target))

                fake_resp = mock.Mock(status_code=200, text="ok")
                with mock.patch("requests.post", return_value=fake_resp) as post_mock:
                    res = send_webhook_detailed(raw_url, "测试标题", "测试正文", extra=extra)
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["channel"], exp_ch)
                    self.assertEqual(res["target_url"], alerts_mod.mask_webhook_url(exp_target))
                    self.assertEqual(res["status_code"], 200)
                    post_mock.assert_called_once()
                    args, kwargs = post_mock.call_args
                    self.assertEqual(args[0], exp_target)
                    self.assertEqual(kwargs["json"], exp_payload)
                    self.assertEqual(kwargs["timeout"], 8.0)
                    if label in domestic_cases:
                        self.assertEqual(kwargs.get("proxies"), {"http": None, "https": None})
                    else:
                        self.assertNotIn("proxies", kwargs)

                # 同时验证 AlertManager.send_webhook 走同一条直调 requests.post 路径
                with mock.patch("requests.post", return_value=fake_resp) as post_mock2:
                    ok = mgr.send_webhook(
                        raw_url,
                        {"title": "测试标题", "detail": "测试正文", **extra},
                    )
                    self.assertTrue(ok)
                    self.assertEqual(post_mock2.call_count, 1)

    def test_invalid_protocols_rejected_and_http_failure_handled(self) -> None:
        invalid_urls = [
            "",
            "   ",
            "ftp://bad.example.com/hook",
            "file:///etc/passwd",
            "feishu://",
            "wecom://",
            "dingtalk://",
            "sct://",
            "pushplus://",
            "bark://",
            "tgram://only_token_no_chat_id",
            "json://",
            "https://open.feishu.cn/hook\ninjected",
            "not-a-url",
        ]
        mgr = AlertManager(self.db)
        for bad in invalid_urls:
            with self.subTest(bad_url=bad):
                self.assertFalse(is_supported_webhook_url(bad))
                self.assertIsNone(resolve_webhook_target(bad))
                with mock.patch("requests.post") as post_mock:
                    res = send_webhook_detailed(bad, "T", "D")
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["channel"], "unknown")
                    self.assertEqual(post_mock.call_count, 0)
                    self.assertFalse(mgr.send_webhook(bad, {"title": "T", "detail": "D"}))
                    self.assertEqual(post_mock.call_count, 0)

        # 非 2xx HTTP 状态与网络异常均优雅返回 ok=False，不抛异常
        with mock.patch("requests.post", return_value=mock.Mock(status_code=502, text="bad gateway")):
            res_502 = send_webhook_detailed("feishu://tok_502", "T", "D")
            self.assertFalse(res_502["ok"])
            self.assertEqual(res_502["status_code"], 502)
            self.assertIn("502", res_502["message"])

        with mock.patch("requests.post", side_effect=requests.Timeout("connect timed out")):
            res_to = send_webhook_detailed("bark://bk_to", "T", "D")
            self.assertFalse(res_to["ok"])
            self.assertIsNone(res_to["status_code"])
            self.assertIn("异常", res_to["message"])

        # bark://key 默认主机解析 & jsons:// 协议覆盖
        self.assertEqual(
            resolve_webhook_target("bark://only_key"),
            ("bark", "https://api.day.app/only_key"),
        )
        self.assertEqual(
            resolve_webhook_target("jsons://http://custom.example/hook"),
            ("json", "https://custom.example/hook"),
        )
        self.assertEqual(
            alerts_mod.detect_webhook_channel("https://larksuite.com/open-apis/bot/v2/hook/abc"),
            "feishu",
        )

    def test_domestic_proxy_bypass_and_business_error_codes(self) -> None:
        # 飞书国内版 open.feishu.cn 禁用系统代理直连；飞书海外版 open.larksuite.com 保留系统代理
        with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text='{"code":0,"msg":"success"}')) as p_cn:
            res_cn = send_webhook_detailed("https://open.feishu.cn/open-apis/bot/v2/hook/abc", "T", "D")
            self.assertTrue(res_cn["ok"])
            self.assertEqual(p_cn.call_args[1].get("proxies"), {"http": None, "https": None})

        with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text='{"code":0,"msg":"success"}')) as p_intl:
            res_intl = send_webhook_detailed("https://open.larksuite.com/open-apis/bot/v2/hook/abc", "T", "D")
            self.assertTrue(res_intl["ok"])
            self.assertNotIn("proxies", p_intl.call_args[1])

        # HTTP 200 下业务错误码识别与正常成功码放行
        ok_cases = [
            ("sct_ok", "sct://SCT_OK_1", '{"code":0,"message":""}'),
            ("pushplus_ok", "pushplus://PP_OK_1", '{"code":200,"msg":"请求成功"}'),
            ("wecom_ok", "wecom://WC_OK_1", '{"errcode":0,"errmsg":"ok"}'),
        ]
        for label, url, body in ok_cases:
            with self.subTest(ok_case=label):
                with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text=body)):
                    res = send_webhook_detailed(url, "T", "D")
                    self.assertTrue(res["ok"])

        err_cases = [
            ("sct_err", "sct://SCT_BAD", '{"code":40001,"message":"[AUTH]错误的Key"}', "40001"),
            ("wecom_err", "wecom://WC_BAD", '{"errcode":93000,"errmsg":"invalid webhook"}', "93000"),
            ("pushplus_err", "pushplus://PP_BAD", '{"code":900,"msg":"token错误"}', "900"),
            ("feishu_err", "feishu://FS_BAD", '{"code":19021,"msg":"sign match fail"}', "19021"),
            ("tgram_err", "tgram://123:abc/-1001", '{"ok":false,"description":"chat not found"}', "chat not found"),
        ]
        for label, url, body, expected_token in err_cases:
            with self.subTest(err_case=label):
                with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text=body)):
                    res = send_webhook_detailed(url, "T", "D")
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["status_code"], 200)
                    self.assertIn(expected_token, res["message"])


class TestAutoSignalAndDigest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "auto_sig.db"
        self.env_path = self.tmp_dir / ".env"
        self.env_patch = mock.patch.dict(os.environ, {"STEAMDT_API_KEY": ""}, clear=False)
        self.env_patch.start()
        self.db = Database(self.db_path)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.db.close()
        self._tmp.cleanup()

    def test_auto_signal_alerts_switch_batching_filtering_and_dedup(self) -> None:
        id_zone = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="测试组",
            label_cn="AK-47 | 红线",
            market_hash_name="AK-47 | Redline (Field-Tested)",
        )
        id_buy = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="测试组",
            label_cn="M4A1消音版 | 简报",
            market_hash_name="M4A1-S | Briefing (Factory New)",
        )
        id_veto = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="测试组",
            label_cn="低流动性孤品",
            market_hash_name="MAC-10 | Nuclear Garden (Factory New)",
        )
        id_insuff = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="测试组",
            label_cn="K线不足标的",
            market_hash_name="FAMAS | Valence (Factory New)",
        )

        analysis = {
            "broad": {"regime_cn": "震荡", "index_now": 740.0, "diff_yesterday_ratio_pct": 0.1},
            "holdings": [],
            "watchlist": [
                {
                    "id": id_zone,
                    "label_cn": "AK-47 | 红线",
                    "current_price": 95.0,
                    "total_score": 76.0,
                    "signal_tier": "watch",
                    "signal_label": "观望等低吸",
                    "data_insufficient": False,
                    "risk_veto": {"triggered": False},
                    "levels": {"buy_low": 90.0, "buy_high": 100.0, "t1_price": 115.0, "t1_net_pct": 12.6, "stop_loss": 80.0},
                },
                {
                    "id": id_buy,
                    "label_cn": "M4A1消音版 | 简报",
                    "current_price": 110.0,
                    "total_score": 82.0,
                    "signal_tier": "buy",
                    "signal_label": "建议分批低吸",
                    "data_insufficient": False,
                    "risk_veto": {"triggered": False},
                    "levels": {"buy_low": 95.0, "buy_high": 102.0, "t1_price": 125.0, "t1_net_pct": 11.4, "stop_loss": 86.0},
                },
                {
                    "id": id_veto,
                    "label_cn": "低流动性孤品",
                    "current_price": 50.0,
                    "total_score": 45.0,
                    "signal_tier": "watch",
                    "signal_label": "观望",
                    "data_insufficient": False,
                    "risk_veto": {"triggered": True},
                    "levels": {"buy_low": 48.0, "buy_high": 55.0, "t1_price": 65.0, "stop_loss": 40.0},
                },
                {
                    "id": id_insuff,
                    "label_cn": "K线不足标的",
                    "current_price": 20.0,
                    "total_score": 50.0,
                    "signal_tier": "buy",
                    "signal_label": "数据不足",
                    "data_insufficient": True,
                    "risk_veto": {"triggered": False},
                    "levels": {"buy_low": 18.0, "buy_high": 22.0, "t1_price": 26.0, "stop_loss": 15.0},
                },
            ],
        }

        mgr = AlertManager(self.db)
        # 1) 默认关闭时不触发任何自动策略信号
        self.assertFalse(self.db.get_settings()["auto_signal_alerts_enabled"])
        self.assertEqual(mgr.evaluate_alerts(analysis, now_ts=1798600000), [])

        # 2) 开启后仅命中非风控、数据充足的 2 款标的，且合并为 1 条汇总推送
        self.db.update_settings(
            {
                "auto_signal_alerts_enabled": True,
                "webhook_url": "sct://SCT_AUTO_TEST_KEY",
            }
        )
        fake_resp = mock.Mock(status_code=200, text='{"code":0,"message":""}')
        with mock.patch("requests.post", return_value=fake_resp) as post_mock:
            created = mgr.evaluate_alerts(analysis, now_ts=1798600000)
            self.assertEqual(len(created), 2)
            self.assertEqual({a["alert_type"] for a in created}, {"auto_buy_zone", "auto_signal_buy"})
            self.assertTrue(all(a["webhook_sent"] is True for a in created))
            post_mock.assert_called_once()
            sent_json = post_mock.call_args[1]["json"]
            self.assertIn("命中 2 款标的", sent_json["title"])
            self.assertIn("AK-47 | 红线", sent_json["desp"])
            self.assertIn("M4A1消音版 | 简报", sent_json["desp"])

        # 3) 去重窗口内不重复生成告警、不重复发 Webhook
        with mock.patch("requests.post", return_value=fake_resp) as post_mock2:
            created_again = mgr.evaluate_alerts(analysis, now_ts=1798600300)
            self.assertEqual(created_again, [])
            self.assertEqual(post_mock2.call_count, 0)

    def test_api_send_digest_endpoint_and_settings_toggle(self) -> None:
        self.db.close()
        app = create_app(
            db_path=self.db_path,
            env_path=self.env_path,
            reports_dir=self.tmp_dir / "reports",
        )
        client = TestClient(app)
        try:
            # 未配 Webhook 时触发立即发送简报返回 400
            r_no_hook = client.post("/api/alerts/send-digest", json={})
            self.assertEqual(r_no_hook.status_code, 400)

            # 通过设置接口开启新开关并配置 Webhook
            raw_hook = "sct://SCT_API_DIGEST_SECRET_99"
            r_set = client.post(
                "/api/settings",
                json={
                    "auto_signal_alerts_enabled": True,
                    "scheduler_digest_enabled": True,
                    "webhook_url": raw_hook,
                },
            )
            self.assertEqual(r_set.status_code, 200)
            cfg = r_set.json()
            self.assertTrue(cfg["auto_signal_alerts_enabled"])
            self.assertTrue(cfg["scheduler_digest_enabled"])
            self.assertTrue(cfg["has_webhook"])
            self.assertNotIn(raw_hook, str(cfg))

            fake_resp = mock.Mock(status_code=200, text='{"code":0,"message":""}')
            with mock.patch("requests.post", return_value=fake_resp) as post_mock:
                r_dig = client.post("/api/alerts/send-digest", json={})
                self.assertEqual(r_dig.status_code, 200)
                body = r_dig.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["channel"], "sctapi")
                self.assertIsNotNone(body["alert_id"])
                self.assertNotIn("SCT_API_DIGEST_SECRET_99", str(body))
                post_mock.assert_called_once()
        finally:
            getattr(app.state, "close_resources", lambda: None)()
            client.close()
            gc.collect()


if __name__ == "__main__":
    unittest.main()
