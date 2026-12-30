"""ItemResolver 与 cs2_alpha.cli 命令行黑盒测试（严格临时目录隔离）。"""

from __future__ import annotations

import contextlib
import gc
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from cs2_alpha import cli
from cs2_alpha.data.db import BASE_DIR, Database
from cs2_alpha.data.resolver import ItemResolver, parse_candidate_line
from cs2_alpha.data.steamdt_client import SteamDTAuthError, SteamDTClient, SteamDTQuotaError
from cs2_alpha.launcher import is_cs2_alpha_running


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


def _make_platforms(yp_sell: float = 185.0, yp_bid: float = 180.0) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "1001",
            "sellPrice": yp_sell,
            "sellCount": 260,
            "biddingPrice": yp_bid,
            "biddingCount": 40,
            "updateTime": 1798478000,
        },
        {
            "platform": "BUFF",
            "platformItemId": "1002",
            "sellPrice": round(yp_sell * 1.02, 2),
            "sellCount": 140,
            "biddingPrice": round(yp_sell * 0.96, 2),
            "biddingCount": 25,
            "updateTime": 1798478000,
        },
        {
            "platform": "C5",
            "platformItemId": "1003",
            "sellPrice": round(yp_sell * 1.03, 2),
            "sellCount": 70,
            "biddingPrice": round(yp_sell * 1.4, 2),
            "biddingCount": 10,
            "updateTime": 1798478000,
        },
    ]


class TestItemResolver(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db = Database(self.tmp_dir / "resolver.db")
        self.env_path = self.tmp_dir / ".env"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"STEAMDT_API_KEY": "", "YOUPIN_FEE_RATE": "", "WEBHOOK_URL": ""},
            clear=False,
        )
        self.env_patch.start()
        self.client = SteamDTClient(self.db, env_path=self.env_path)
        self.resolver = ItemResolver(self.db, self.client)

        # 补充额外词典条目用于测试磨损多候选、暗金/纪念品排除与特殊款式
        self.db.upsert_catalog_items(
            [
                {"name": "AK-47 | 红线 (久经沙场)", "marketHashName": "AK-47 | Redline (Field-Tested)"},
                {"name": "StatTrak™ AK-47 | 红线 (久经沙场)", "marketHashName": "StatTrak™ AK-47 | Redline (Field-Tested)"},
                {"name": "AK-47 | 红线 (略有磨损)", "marketHashName": "AK-47 | Redline (Minimal Wear)"},
                {"name": "AWP | 二西莫夫 (久经沙场)", "marketHashName": "AWP | Asiimov (Field-Tested)"},
                {"name": "AWP | 二西莫夫 (破损不堪)", "marketHashName": "AWP | Asiimov (Well-Worn)"},
                {"name": "AWP | 二西莫夫 (战痕累累)", "marketHashName": "AWP | Asiimov (Battle-Scarred)"},
                {"name": "纪念品 MAC-10 | 核子花园 (崭新出厂)", "marketHashName": "Souvenir MAC-10 | Nuclear Garden (Factory New)"},
                {"name": "蝴蝶刀 | 多普勒 (崭新出厂)", "marketHashName": "★ Butterfly Knife | Doppler (Factory New)"},
                {"name": "AK-47 | 表面淬火 (久经沙场)", "marketHashName": "AK-47 | Case Hardened (Field-Tested)"},
            ]
        )

    def tearDown(self) -> None:
        self.env_patch.stop()
        try:
            self.db.close()
        finally:
            self._tmp.cleanup()

    def test_standard_and_cn_nickname_and_wear_matching(self) -> None:
        # 1) 常规款 + 英文缩写磨损
        r1 = self.resolver.resolve_line("[法玛斯] 法玛斯 雅典娜之眼 FN 参考价 65")
        self.assertEqual(r1["status"], "matched")
        self.assertEqual(r1["match"]["marketHashName"], "FAMAS | Eye of Athena (Factory New)")
        self.assertEqual(r1["parsed"]["group_name"], "法玛斯")
        self.assertEqual(r1["parsed"]["note_ref_price"], 65.0)

        # 2) 中文俗称匹配（小绿怪 / 沙鹰 轻轨 / 红轮胎）
        r2 = self.resolver.resolve_line("USP 小绿怪 崭新")
        self.assertEqual(r2["status"], "matched")
        self.assertEqual(r2["match"]["marketHashName"], "USP-S | Monster Mashup (Factory New)")

        r3 = self.resolver.resolve_line("沙鹰 轻轨 崭新出厂")
        self.assertEqual(r3["status"], "matched")
        self.assertEqual(r3["match"]["marketHashName"], "Desert Eagle | Light Rail (Factory New)")

        # 3) 磨损自动匹配（略磨 / MW -> Minimal Wear）
        r4 = self.resolver.resolve_line("M4A4 炼狱之火 略磨")
        self.assertEqual(r4["status"], "matched")
        self.assertEqual(r4["match"]["marketHashName"], "M4A4 | Hellish (Minimal Wear)")
        self.assertEqual(r4["parsed"]["wear_en"], "Minimal Wear")

    def test_special_style_parsing_and_matching(self) -> None:
        cases = [
            ("蝴蝶刀 多普勒 P2 崭新", "p2", "★ Butterfly Knife | Doppler (Factory New)"),
            ("蝴蝶刀 多普勒 P4 崭新", "p4", "★ Butterfly Knife | Doppler (Factory New)"),
            ("蝴蝶刀 多普勒 红宝石 崭新", "ruby", "★ Butterfly Knife | Doppler (Factory New)"),
            ("AK-47 表面淬火 T1 久经", "t1", "AK-47 | Case Hardened (Field-Tested)"),
            ("AK-47 表面淬火 T4 久经", "t4", "AK-47 | Case Hardened (Field-Tested)"),
        ]
        for text, expected_style, expected_mhn in cases:
            with self.subTest(text=text):
                parsed = parse_candidate_line(text)
                self.assertEqual(parsed["special_style"], expected_style)
                res = self.resolver.resolve_line(text)
                self.assertEqual(res["status"], "matched")
                self.assertEqual(res["parsed"]["special_style"], expected_style)
                self.assertEqual(res["match"]["marketHashName"], expected_mhn)

        # 校验其余 P1/P3/T2/T3/宝石词条解析
        for text, expected_style in [
            ("多普勒 P1 崭新", "p1"),
            ("多普勒 P3 崭新", "p3"),
            ("伽玛多普勒 绿宝石 崭新", "emerald"),
            ("多普勒 蓝宝石 崭新", "sapphire"),
            ("多普勒 黑珍珠 崭新", "blackpearl"),
            ("表面淬火 单蓝 久经", "singleblue"),
            ("表面淬火 T2 久经", "t2"),
            ("表面淬火 T3 久经", "t3"),
        ]:
            self.assertEqual(parse_candidate_line(text)["special_style"], expected_style)

    def test_excludes_stattrak_and_souvenir_by_default_and_allows_explicit(self) -> None:
        # 未注明暗金：绝不返回 StatTrak™
        r_plain = self.resolver.resolve_line("AK-47 红线 久经")
        self.assertEqual(r_plain["status"], "matched")
        self.assertEqual(r_plain["match"]["marketHashName"], "AK-47 | Redline (Field-Tested)")
        self.assertNotIn("StatTrak", r_plain["match"]["marketHashName"])

        # 未注明纪念品：绝不返回 Souvenir
        r_plain_sv = self.resolver.resolve_line("MAC-10 核子花园 崭新")
        self.assertEqual(r_plain_sv["status"], "matched")
        self.assertEqual(r_plain_sv["match"]["marketHashName"], "MAC-10 | Nuclear Garden (Factory New)")
        self.assertFalse(r_plain_sv["match"]["marketHashName"].startswith("Souvenir "))

        # 显式注明暗金 / StatTrak™：允许匹配暗金款
        for q in ("暗金 AK-47 红线 久经", "StatTrak AK-47 红线 FT"):
            r_st = self.resolver.resolve_line(q)
            self.assertEqual(r_st["status"], "matched")
            self.assertEqual(r_st["match"]["marketHashName"], "StatTrak™ AK-47 | Redline (Field-Tested)")

        # 显式注明纪念品 / Souvenir：允许匹配纪念品款
        for q in ("纪念品 MAC-10 核子花园 崭新", "Souvenir MAC-10 Nuclear Garden FN"):
            r_sv = self.resolver.resolve_line(q)
            self.assertEqual(r_sv["status"], "matched")
            self.assertEqual(r_sv["match"]["marketHashName"], "Souvenir MAC-10 | Nuclear Garden (Factory New)")

    def test_ambiguous_candidates_do_not_guess_blindly(self) -> None:
        # 未指定磨损且词典含 3 个不同磨损的 AWP | Asiimov -> 必须返回 ambiguous，match=None
        res = self.resolver.resolve_line("AWP 二西莫夫")
        self.assertEqual(res["status"], "ambiguous")
        self.assertIsNone(res["match"])
        self.assertGreaterEqual(len(res["candidates"]), 3)

        # 一旦明确指定磨损，即可精确锁定唯一结果
        res_ft = self.resolver.resolve_line("AWP 二西莫夫 久经")
        self.assertEqual(res_ft["status"], "matched")
        self.assertEqual(res_ft["match"]["marketHashName"], "AWP | Asiimov (Field-Tested)")

        # 批量解析支持分号/换行混排
        batch = self.resolver.resolve_batch("AWP 二西莫夫; USP 小绿怪 崭新\n不存在的神秘皮肤 崭新")
        self.assertEqual([b["status"] for b in batch], ["ambiguous", "matched", "not_found"])

    def test_resolve_batch_quota_circuit_breaker(self) -> None:
        self.client.save_api_key_to_env("sk-resolver-quota-test-1234")
        raw_text = "未知神秘皮肤甲 崭新\n未知神秘皮肤乙 略磨\nUSP 小绿怪 崭新"
        with mock.patch.object(
            self.client,
            "search_items_via_remote_mcp",
            side_effect=SteamDTQuotaError("配额上限已达"),
        ) as remote_mock:
            results = self.resolver.resolve_batch(raw_text, default_group="自选")

        self.assertTrue(self.resolver.quota_exceeded)
        # 第 1 条未命中本地词典的条目触发 SteamDTQuotaError 后，第 2 条绝对不再调用远程 MCP
        self.assertEqual(remote_mock.call_count, 1)
        self.assertEqual([r["status"] for r in results], ["not_found", "not_found", "matched"])
        # 后续本地词典匹配必须正常完成
        self.assertEqual(results[2]["match"]["marketHashName"], "USP-S | Monster Mashup (Factory New)")


class TestCLIWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "cli_test.db"
        self.env_path = self.tmp_dir / ".env"
        self.secret_key = "sk-cli-secret-99887766"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"STEAMDT_API_KEY": "", "YOUPIN_FEE_RATE": "", "WEBHOOK_URL": ""},
            clear=False,
        )
        self.env_patch.start()
        self.root_db_mtime = (
            (BASE_DIR / "data" / "cs2_alpha.db").stat().st_mtime_ns
            if (BASE_DIR / "data" / "cs2_alpha.db").exists()
            else None
        )

    def tearDown(self) -> None:
        self.env_patch.stop()
        # 确认测试全程未触碰项目根目录 .env 与默认 data/cs2_alpha.db
        if (
            not is_cs2_alpha_running("127.0.0.1", 8765, timeout=0.3)
            and self.root_db_mtime is not None
            and (BASE_DIR / "data" / "cs2_alpha.db").exists()
        ):
            self.assertEqual((BASE_DIR / "data" / "cs2_alpha.db").stat().st_mtime_ns, self.root_db_mtime)
        gc.collect()
        self._tmp.cleanup()

    def _run_cli(self, argv: List[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        full_argv = ["--db-path", str(self.db_path), "--env-path", str(self.env_path)] + argv
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(full_argv)
        return code, out.getvalue(), err.getvalue()

    def test_seed_is_idempotent_on_temp_db(self) -> None:
        code1, out1, _ = self._run_cli(["seed"])
        self.assertEqual(code1, 0)
        self.assertIn("观察池条目: 11", out1)

        db = Database(self.db_path)
        try:
            self.assertEqual(len(db.list_watchlist(pool="watch")), 11)

            # 再次运行应幂等跳过，不报错也不重复插入
            code2, out2, _ = self._run_cli(["seed"])
            self.assertEqual(code2, 0)
            self.assertIn("幂等跳过", out2)
            self.assertEqual(len(db.list_watchlist(pool="watch")), 11)
        finally:
            db.close()

    def test_import_unique_vs_ambiguous_never_guesses(self) -> None:
        db = Database(self.db_path)
        try:
            db.upsert_catalog_items(
                [
                    {"name": "AWP | 二西莫夫 (久经沙场)", "marketHashName": "AWP | Asiimov (Field-Tested)"},
                    {"name": "AWP | 二西莫夫 (破损不堪)", "marketHashName": "AWP | Asiimov (Well-Worn)"},
                ]
            )

            # 传入 1 个唯一匹配 + 1 个多候选，开启 --auto-unique 也绝不盲猜入库多候选
            code, out, _ = self._run_cli(
                [
                    "import",
                    "--text",
                    "USP 小绿怪 崭新; AWP 二西莫夫",
                    "--group",
                    "测试自选",
                    "--auto-unique",
                ]
            )
            self.assertEqual(code, 0)
            self.assertIn("已入库", out)
            self.assertIn("待确认·多候选", out)

            rows = db.list_watchlist(pool="watch")
            mhns = [r["market_hash_name"] for r in rows]
            self.assertEqual(mhns, ["USP-S | Monster Mashup (Factory New)"])

            # 测试 --file 导入，带 specialStyle
            db.upsert_catalog_items(
                [{"name": "蝴蝶刀 | 多普勒 (崭新出厂)", "marketHashName": "★ Butterfly Knife | Doppler (Factory New)"}]
            )
            import_file = self.tmp_dir / "batch.txt"
            import_file.write_text("蝴蝶刀 多普勒 P2 崭新\n", encoding="utf-8")
            code_f, out_f, _ = self._run_cli(["import", "--file", str(import_file), "--pool", "watch"])
            self.assertEqual(code_f, 0)
            self.assertIn("款式:p2", out_f)
        finally:
            db.close()

    def test_analyze_medium_horizon_and_export_without_secret_leak(self) -> None:
        code_s, _, _ = self._run_cli(["seed"])
        self.assertEqual(code_s, 0)

        # 在临时 .env 写入敏感 API Key，验证分析与导出绝不泄露明文
        tmp_db = Database(self.db_path)
        try:
            client = SteamDTClient(tmp_db, env_path=self.env_path)
            client.save_api_key_to_env(self.secret_key)
        finally:
            tmp_db.close()

        report_path = self.tmp_dir / "reports" / "signal_report.md"
        code_a, out_a, err_a = self._run_cli(
            ["analyze", "--horizon", "medium", "--fee-rate", "0.02", "--export", str(report_path)]
        )
        self.assertEqual(code_a, 0)
        self.assertIn("中线", out_a)
        self.assertIn("CS2 大盘环境五态评估", out_a)
        self.assertNotIn(self.secret_key, out_a)
        self.assertNotIn(self.secret_key, err_a)

        self.assertTrue(report_path.exists())
        md = report_path.read_text(encoding="utf-8")
        self.assertIn("CS2 饰品量化投研与买卖信号报告", md)
        self.assertIn("中线", md)
        self.assertIn("观察池横向 PK 排名", md)
        self.assertNotIn(self.secret_key, md)

    def test_holding_add_list_update_and_alerts_mark_read(self) -> None:
        db = Database(self.db_path)
        try:
            watch_id = db.upsert_watchlist_item(
                pool="watch",
                group_name="测试组",
                label_cn="Tec-9 | 核子剧毒 (崭新出厂)",
                market_hash_name="Tec-9 | Toxic (Factory New)",
            )
            closes = [180.0 + (i % 5) for i in range(60)]
            db.save_kline("Tec-9 | Toxic (Factory New)", "YOUPIN", "day", _make_daily_points(closes))
            db.save_price_snapshot("Tec-9 | Toxic (Factory New)", _make_platforms(yp_sell=185.0, yp_bid=180.0))
            db.save_broad("index", {"broadMarketIndex": 750.0, "updateTime": 1798478000, "historyMarketIndexList": []})
            db.save_broad("kline_day", {"granularity": "day", "points": _make_daily_points([730 + i for i in range(25)]), "summary": {}})

            # 非法成本应返回错误退出码
            code_bad, _, err_bad = self._run_cli(["holding", "add", "--item-id", str(watch_id), "--cost", "0"])
            self.assertNotEqual(code_bad, 0)
            self.assertIn("大于 0", err_bad)

            # 正常转入持仓（8天前买入 -> 已解锁，且现价触发自定义 alert_low/alert_high）
            code_add, out_add, _ = self._run_cli(
                [
                    "holding",
                    "add",
                    "--item-id",
                    str(watch_id),
                    "--cost",
                    "170",
                    "--qty",
                    "2",
                    "--days-ago",
                    "8",
                    "--note",
                    "波段建仓",
                ]
            )
            self.assertEqual(code_add, 0)
            self.assertIn("持仓已录入", out_add)

            holdings = db.list_watchlist(pool="holding")
            self.assertEqual(len(holdings), 1)
            hid = holdings[0]["id"]

            # 更新成本与提醒上下轨（185 >= 180 将触发 price_above_high）
            code_upd, out_upd, _ = self._run_cli(
                [
                    "holding",
                    "update",
                    "--item-id",
                    str(hid),
                    "--cost",
                    "168",
                    "--qty",
                    "3",
                    "--alert-low",
                    "150",
                    "--alert-high",
                    "180",
                ]
            )
            self.assertEqual(code_upd, 0)
            self.assertIn("持仓已更新", out_upd)
            updated_h = db.get_watchlist_item(hid)
            self.assertEqual(updated_h["cost_price"], 168.0)
            self.assertEqual(updated_h["quantity"], 3)
            self.assertEqual(updated_h["alert_low"], 150.0)
            self.assertEqual(updated_h["alert_high"], 180.0)

            # 列出持仓
            code_list, out_list, _ = self._run_cli(["holding", "list"])
            self.assertEqual(code_list, 0)
            self.assertIn("已解锁可交易", out_list)
            self.assertIn("¥168.00 ×3", out_list)

            # 扫描提醒并标为已读
            code_al, out_al, _ = self._run_cli(["alerts", "--mark-read"])
            self.assertEqual(code_al, 0)
            self.assertIn("已将全部未读提醒标记为已读", out_al)
            alerts_after = db.list_alerts()
            self.assertGreaterEqual(len(alerts_after), 1)
            self.assertTrue(all(a["is_read"] == 1 for a in alerts_after))
        finally:
            db.close()

    def test_refresh_without_key_and_graceful_exit_on_quota_error(self) -> None:
        # 1) 未配置 API Key 返回非 0
        code_nokey, _, err_nokey = self._run_cli(["refresh"])
        self.assertNotEqual(code_nokey, 0)
        self.assertIn("STEAMDT_API_KEY", err_nokey)

        # 2) 配置临时 Key 后，mock 触发 SteamDTQuotaError，验证优雅退出（exit=2）且无明文密钥泄露
        db = Database(self.db_path)
        try:
            db.upsert_watchlist_item(
                pool="watch",
                group_name="测试",
                label_cn="测试饰品A",
                market_hash_name="AK-47 | Green Laminate (Factory New)",
            )
            client = SteamDTClient(db, env_path=self.env_path)
            client.save_api_key_to_env(self.secret_key)

            with mock.patch.object(
                SteamDTClient,
                "_request_json",
                side_effect=SteamDTQuotaError("配额达到上限"),
            ):
                code_q, out_q, err_q = self._run_cli(["refresh"])

            self.assertEqual(code_q, 2)
            self.assertIn("配额", out_q + err_q)
            self.assertNotIn(self.secret_key, out_q)
            self.assertNotIn(self.secret_key, err_q)
        finally:
            db.close()

    def test_refresh_exits_1_and_aborts_on_auth_error(self) -> None:
        db = Database(self.db_path)
        try:
            for idx, (cn, mhn) in enumerate(
                [
                    ("测试饰品A", "AK-47 | Green Laminate (Factory New)"),
                    ("测试饰品B", "AWP | Asiimov (Field-Tested)"),
                    ("测试饰品C", "USP-S | Printstream (Factory New)"),
                ],
                start=1,
            ):
                db.upsert_watchlist_item(pool="watch", group_name=f"组{idx}", label_cn=cn, market_hash_name=mhn)

            client = SteamDTClient(db, env_path=self.env_path)
            client.save_api_key_to_env(self.secret_key)

            # 场景 1：大盘阶段鉴权失败 -> 退出码 1，立即中止
            broad_calls: List[str] = []

            def fake_broad_auth_fail(method: str, path: str, **kwargs: Any) -> Any:
                broad_calls.append(path)
                raise SteamDTAuthError("SteamDT API_KEY 凭证无效")

            with mock.patch.object(SteamDTClient, "_request_json", side_effect=fake_broad_auth_fail):
                code1, out1, err1 = self._run_cli(["refresh"])

            self.assertEqual(code1, 1)
            self.assertEqual(broad_calls, ["/open/cs2/broad/v1/index"])
            self.assertIn("鉴权失败", err1)
            self.assertNotIn(self.secret_key, out1 + err1)

            # 场景 2：逐条刷新第 2 款饰品鉴权失败 -> 退出码 1，第 3 款不发请求且不泄露明文密钥
            kline_calls: List[str] = []
            avg_calls: List[str] = []
            sample_pts = [[1790000000 + i * 86400, 100.0, 101.0, 102.0, 99.0] for i in range(15)]

            def fake_item_auth_fail(method: str, path: str, **kwargs: Any) -> Any:
                if path == "/open/cs2/broad/v1/index":
                    return {
                        "broadMarketIndex": 750.0,
                        "updateTime": 1798478000,
                        "diffYesterday": 1.0,
                        "diffYesterdayRatio": 0.1,
                        "historyMarketIndexList": [[1798470000, 749.0], [1798478000, 750.0]],
                    }
                if path == "/open/cs2/broad/v1/kline":
                    return sample_pts
                if path == "/open/cs2/v1/price/single":
                    return _make_platforms()
                if path == "/open/cs2/item/v1/kline":
                    mhn = (kwargs.get("json_body") or {}).get("marketHashName", "")
                    kline_calls.append(mhn)
                    if len(kline_calls) == 1:
                        return sample_pts
                    raise SteamDTAuthError("无效 app-Key")
                if path == "/open/cs2/v1/price/avg":
                    avg_calls.append((kwargs.get("params") or {}).get("marketHashName", ""))
                    return {"avgPrice": 100.0, "dataList": []}
                return {}

            with mock.patch.object(SteamDTClient, "_request_json", side_effect=fake_item_auth_fail):
                code2, out2, err2 = self._run_cli(["refresh"])

            self.assertEqual(code2, 1)
            self.assertEqual(len(kline_calls), 2)
            self.assertEqual(len(avg_calls), 1)
            self.assertIn("鉴权失败", err2)
            self.assertNotIn(self.secret_key, out2 + err2)
        finally:
            db.close()

    def test_import_graceful_chinese_notice_on_quota_circuit_breaker(self) -> None:
        db = Database(self.db_path)
        try:
            client = SteamDTClient(db, env_path=self.env_path)
            client.save_api_key_to_env(self.secret_key)

            with mock.patch.object(
                SteamDTClient,
                "search_items_via_remote_mcp",
                side_effect=SteamDTQuotaError("429 quota exceeded"),
            ) as remote_mock:
                code, out, err = self._run_cli(
                    [
                        "import",
                        "--text",
                        "未知神秘皮肤甲 崭新; 未知神秘皮肤乙 略磨; USP 小绿怪 崭新",
                        "--group",
                        "配额熔断组",
                    ]
                )

            self.assertEqual(code, 0)
            self.assertEqual(remote_mock.call_count, 1)
            self.assertIn("配额上限", out)
            self.assertIn("已立即中止后续远程检索", out)
            self.assertIn("已入库", out)
            self.assertNotIn(self.secret_key, out)
            self.assertNotIn(self.secret_key, err)
            rows = db.list_watchlist(pool="watch")
            self.assertEqual([r["market_hash_name"] for r in rows], ["USP-S | Monster Mashup (Factory New)"])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
