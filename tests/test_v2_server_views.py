"""V2.0 M3/M5 测试：快照趋势、多渠道测试通知、PK对比、异动雷达、大盘弹窗与 V2.0 报告对齐。"""

from __future__ import annotations

import gc
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import requests
from starlette.testclient import TestClient

from cs2_alpha.alerts import mask_webhook_url
from cs2_alpha.data.db import BASE_DIR, Database
from cs2_alpha.launcher import is_cs2_alpha_running
from cs2_alpha.strategy import signal_engine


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


def _make_platforms(
    *,
    yp_sell: float = 100.0,
    yp_bid: float = 98.0,
    buff_sell: float = 102.0,
    yp_id: str = "4001",
    bf_id: str = "5001",
) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": yp_id,
            "sellPrice": yp_sell,
            "sellCount": 250,
            "biddingPrice": yp_bid,
            "biddingCount": 46,
            "updateTime": 1798478000,
        },
        {
            "platform": "BUFF",
            "platformItemId": bf_id,
            "sellPrice": buff_sell,
            "sellCount": 140,
            "biddingPrice": round(buff_sell * 0.95, 2),
            "biddingCount": 25,
            "updateTime": 1798478000,
        },
        {
            "platform": "C5",
            "platformItemId": "6001",
            "sellPrice": round(buff_sell * 1.01, 2),
            "sellCount": 80,
            "biddingPrice": round(buff_sell * 1.30, 2),
            "biddingCount": 10,
            "updateTime": 1798478000,
        },
    ]


def _count_unescaped_pipes(line: str) -> int:
    return sum(1 for m in re.finditer(r"(\\*)\|", line) if len(m.group(1)) % 2 == 0)


def _extract_markdown_tables(md: str) -> List[List[str]]:
    tables: List[List[str]] = []
    cur: List[str] = []
    for raw_line in md.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cur.append(stripped)
        else:
            if cur:
                tables.append(cur)
                cur = []
    if cur:
        tables.append(cur)
    return tables


class TestV2ServerViews(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "v2_views.db"
        self.env_path = self.tmp_dir / ".env"
        self.secret_key = "sk-v2-views-secret-99887766"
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
            # 构造 40 天日 K 起点；大盘仅最后 20 天（验证北京时间日历日对齐与大盘首个可见日归一化 0.0%）
            self.item_start_ts = 1794000000
            broad_start_ts = self.item_start_ts + 20 * 86400
            broad_closes = [700.0 + i * 2.0 for i in range(20)]
            db.save_broad(
                "index",
                {
                    "broadMarketIndex": broad_closes[-1],
                    "updateTime": broad_start_ts + 19 * 86400,
                    "diffYesterday": 2.0,
                    "diffYesterdayRatio": 0.27,
                    "historyMarketIndexList": [
                        [broad_start_ts + 19 * 86400 - 7200, broad_closes[-1] - 3.0],
                        [broad_start_ts + 19 * 86400, broad_closes[-1]],
                    ],
                },
            )
            db.save_broad(
                "kline_day",
                {
                    "granularity": "day",
                    "points": _make_daily_points(broad_closes, start_ts=broad_start_ts),
                    "summary": {},
                },
            )

            # 预置皮肤元数据（含纯收藏品与武器箱各一）
            db.upsert_skin_metadata(
                [
                    {
                        "base_name_en": "AK-47 | Green Laminate",
                        "base_name_cn": "AK-47 | 绿色层压板",
                        "rarity_name": "保密",
                        "rarity_color": "#d32ce6",
                        "collections": [{"id": "col-train", "name": "2021列车收藏品"}],
                        "crates": [],
                        "is_collection_only": True,
                    },
                    {
                        "base_name_en": "USP-S | Monster Mashup",
                        "base_name_cn": "USP消音版 | 怪兽大乱斗",
                        "rarity_name": "保密",
                        "rarity_color": "#d32ce6",
                        "collections": [],
                        "crates": [{"id": "crate-broken-fang", "name": "狂牙武器箱"}],
                        "is_collection_only": False,
                    },
                ]
            )

            # 标的 1：稳步上涨 + 悠悠相对 BUFF 明显折价
            c1 = [100.0 + i * 0.6 for i in range(40)]
            self.id1 = db.upsert_watchlist_item(
                pool="watch",
                group_name="A组",
                label_cn="AK-47 | 绿色层压板 (崭新出厂)",
                market_hash_name="AK-47 | Green Laminate (Factory New)",
            )
            db.save_kline("AK-47 | Green Laminate (Factory New)", "YOUPIN", "day", _make_daily_points(c1, start_ts=self.item_start_ts))
            db.save_price_snapshot(
                "AK-47 | Green Laminate (Factory New)",
                _make_platforms(yp_sell=c1[-1], yp_bid=c1[-1] * 0.985, buff_sell=c1[-1] * 1.08),
                avg_7d={"avgPrice": round(c1[-1] * 0.88, 2), "dataList": []},
                captured_at=1798000000,
            )

            # 标的 2：布林收口极窄 + 悠悠相对 BUFF 溢价
            c2 = [200.0 + (0.2 if i % 2 == 0 else -0.2) for i in range(40)]
            self.id2 = db.upsert_watchlist_item(
                pool="watch",
                group_name="A组",
                label_cn="USP消音版 | 小绿怪 (崭新出厂)",
                market_hash_name="USP-S | Monster Mashup (Factory New)",
            )
            db.save_kline("USP-S | Monster Mashup (Factory New)", "YOUPIN", "day", _make_daily_points(c2, start_ts=self.item_start_ts))
            db.save_price_snapshot(
                "USP-S | Monster Mashup (Factory New)",
                _make_platforms(yp_sell=200.0, yp_bid=196.0, buff_sell=195.0),
                avg_7d={"avgPrice": 199.5, "dataList": []},
                captured_at=1798000000,
            )

            # 标的 3：数据不足（仅 1 根 K 线），验证 compare / radar 降级
            self.id3 = db.upsert_watchlist_item(
                pool="watch",
                group_name="B组",
                label_cn="缺失K线测试标的",
                market_hash_name="Item | Insufficient (Factory New)",
            )

            # 标的 4 & 5：凑足 5 个 ID 验证 compare >4 校验
            self.id4 = db.upsert_watchlist_item(
                pool="watch", group_name="B组", label_cn="标的4", market_hash_name="Desert Eagle | Light Rail (Factory New)"
            )
            self.id5 = db.upsert_watchlist_item(
                pool="watch", group_name="B组", label_cn="标的5", market_hash_name="FAMAS | Valence (Factory New)"
            )
        finally:
            db.close()

        from cs2_alpha.server import create_app

        self.app = create_app(db_path=self.db_path, env_path=self.env_path)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        if getattr(self, "app", None) is not None:
            getattr(self.app.state, "close_resources", lambda: None)()
        if getattr(self, "client", None) is not None:
            self.client.close()
        self.client = None
        self.app = None
        gc.collect()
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
        self._tmp.cleanup()

    def test_item_snapshots_dual_routes_cleaning_and_trend(self) -> None:
        # 404 / 400 校验
        for url in ("/api/item/999999/snapshots", "/api/items/999999/snapshots", "/api/item/0/snapshots"):
            self.assertEqual(self.client.get(url).status_code, 404)
        for bad_lim in ("0", "366", "abc", "1.5"):
            self.assertEqual(self.client.get(f"/api/item/{self.id1}/snapshots?limit={bad_lim}").status_code, 400)

        # 单条快照：has_trend=False
        r_single1 = self.client.get(f"/api/item/{self.id1}/snapshots")
        r_single2 = self.client.get(f"/api/items/{self.id1}/snapshots")
        self.assertEqual(r_single1.status_code, 200)
        self.assertEqual(r_single2.status_code, 200)
        self.assertEqual(r_single1.json(), r_single2.json())
        d1 = r_single1.json()
        self.assertEqual(d1["count"], 1)
        self.assertFalse(d1["has_trend"])
        self.assertIn("仅有一条", d1["hint"].replace("仅有 1 条", "仅有一条"))

        # 写入第 2 条（含异常 youpin_bid > youpin_sell 脏数据）与第 3 条（时间更早）验证升序排列与清洗
        db = Database(self.db_path)
        try:
            db.save_price_snapshot(
                "AK-47 | Green Laminate (Factory New)",
                _make_platforms(yp_sell=130.0, yp_bid=160.0),  # 异常求购价 > 在售价
                captured_at=1798007200,
            )
            db.save_price_snapshot(
                "AK-47 | Green Laminate (Factory New)",
                _make_platforms(yp_sell=118.0, yp_bid=115.0),
                captured_at=1797990000,
            )
        finally:
            db.close()

        r_multi = self.client.get(f"/api/items/{self.id1}/snapshots?limit=10")
        self.assertEqual(r_multi.status_code, 200)
        dm = r_multi.json()
        self.assertEqual(dm["count"], 3)
        self.assertTrue(dm["has_trend"])
        snaps = dm["snapshots"]
        self.assertEqual([s["captured_at"] for s in snaps], [1797990000, 1798000000, 1798007200])
        self.assertEqual(snaps[0]["youpin_bid"], 115.0)
        self.assertIsNone(snaps[2]["youpin_bid"])

    def test_test_webhook_endpoint_behavior(self) -> None:
        # 空或非法协议返回 400
        self.assertEqual(self.client.post("/api/alerts/test_webhook", json={}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/alerts/test_webhook", json={"webhook_url": "ftp://bad.example.com"}).status_code, 400
        )

        # 有效短协议直调 requests.post，且绝不写入 alerts_log
        ok_resp = mock.Mock(status_code=200, text="ok")
        with mock.patch("requests.post", return_value=ok_resp) as post_mock:
            r_ok = self.client.post("/api/alerts/test_webhook", json={"webhook_url": "feishu://test_tok"})
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(r_ok.json()["ok"])
        self.assertEqual(r_ok.json()["channel"], "feishu")
        self.assertEqual(r_ok.json()["status_code"], 200)
        post_mock.assert_called_once()
        self.assertEqual(
            post_mock.call_args[0][0],
            "https://open.feishu.cn/open-apis/bot/v2/hook/test_tok",
        )
        db_check = Database(self.db_path)
        try:
            self.assertEqual(len(db_check.list_alerts()), 0)
        finally:
            db_check.close()

        # 上游 HTTP 502 与超时异常均返回 HTTP 200 + ok=False
        with mock.patch("requests.post", return_value=mock.Mock(status_code=502, text="bad gateway")):
            r_502 = self.client.post("/api/alerts/test_webhook", json={"webhook_url": "bark://bk1"})
        self.assertEqual(r_502.status_code, 200)
        self.assertFalse(r_502.json()["ok"])
        self.assertEqual(r_502.json()["channel"], "bark")
        self.assertEqual(r_502.json()["status_code"], 502)

        with mock.patch("requests.post", side_effect=requests.Timeout("timed out")):
            r_to = self.client.post("/api/alerts/test_webhook", json={"webhook_url": "https://hooks.example.com/a"})
        self.assertEqual(r_to.status_code, 200)
        self.assertFalse(r_to.json()["ok"])
        self.assertEqual(r_to.json()["channel"], "json")
        self.assertIsNone(r_to.json()["status_code"])

    def test_settings_v2_channels_partial_update_scheduler_status_and_broad(self) -> None:
        # 1) 支持 8 大渠道短协议与 V2.0 新配置项，且非法间隔/非法协议返回 400
        self.assertEqual(
            self.client.post("/api/settings", json={"webhook_url": "ftp://bad.example.com"}).status_code, 400
        )
        self.assertEqual(
            self.client.post("/api/settings", json={"auto_refresh_interval_min": 45}).status_code, 400
        )

        for scheme_url, secret_frag in (
            ("feishu://fs1", "fs1"),
            ("sct://SCT1", "SCT1"),
            ("bark://bk1", "bk1"),
            ("tgram://123:ABC/-1001", "123:ABC"),
        ):
            r_scheme = self.client.post("/api/settings", json={"webhook_url": scheme_url})
            self.assertEqual(r_scheme.status_code, 200)
            s_body = r_scheme.json()
            self.assertNotIn("webhook_url", s_body)
            self.assertTrue(s_body["has_webhook"])
            self.assertEqual(s_body["masked_webhook_url"], mask_webhook_url(scheme_url))
            self.assertNotIn(secret_frag, r_scheme.text)

        r_full = self.client.post(
            "/api/settings",
            json={
                "api_key": self.secret_key,
                "auto_refresh_enabled": True,
                "auto_refresh_interval_min": 120,
                "proxy_url": "http://127.0.0.1:17897",
                "webhook_url": "feishu://fs_saved",
            },
        )
        self.assertEqual(r_full.status_code, 200)
        self.assertNotIn(self.secret_key, r_full.text)
        self.assertNotIn("fs_saved", r_full.text)

        # 部分字段更新（仅改 horizon）不得覆盖已保存的 webhook_url / proxy_url / auto_refresh_*，且响应不泄露明文 token
        r_partial = self.client.post("/api/settings", json={"horizon": "short"})
        self.assertEqual(r_partial.status_code, 200)
        sp = r_partial.json()
        self.assertEqual(sp["horizon"], "short")
        self.assertNotIn("webhook_url", sp)
        self.assertTrue(sp["has_webhook"])
        self.assertEqual(sp["masked_webhook_url"], mask_webhook_url("feishu://fs_saved"))
        self.assertNotIn("fs_saved", r_partial.text)
        self.assertEqual(sp["proxy_url"], "http://127.0.0.1:17897")
        self.assertTrue(sp["auto_refresh_enabled"])
        self.assertEqual(sp["auto_refresh_interval_min"], 120)
        self.assertTrue(sp["has_api_key"])
        self.assertNotIn(self.secret_key, r_partial.text)

        # 2) GET /api/scheduler/status
        r_sched = self.client.get("/api/scheduler/status")
        self.assertEqual(r_sched.status_code, 200)
        st = r_sched.json()
        for k in (
            "enabled",
            "interval_min",
            "running",
            "paused_due_to_quota",
            "has_api_key",
            "last_run_at",
            "next_run_at",
            "last_result",
            "last_error",
        ):
            self.assertIn(k, st)
        self.assertTrue(st["enabled"])
        self.assertEqual(st["interval_min"], 120)
        self.assertTrue(st["has_api_key"])
        self.assertNotIn(self.secret_key, r_sched.text)

        # 3) GET /api/broad
        r_broad = self.client.get("/api/broad")
        self.assertEqual(r_broad.status_code, 200)
        bd = r_broad.json()
        self.assertIn("broad", bd)
        self.assertIn("kline_day", bd)
        self.assertIn("intraday_24h", bd)
        self.assertEqual(len(bd["kline_day"]["points"]), 20)
        self.assertEqual(len(bd["kline_day"]["ma5"]), 20)
        self.assertEqual(len(bd["kline_day"]["rsi14"]), 20)

    def test_compare_and_radar_endpoints(self) -> None:
        # 1) /api/compare 参数校验
        for bad_q in (
            "",
            f"ids={self.id1}",
            f"ids={self.id1},{self.id1}",
            f"ids={self.id1},{self.id2},{self.id3},{self.id4},{self.id5}",
            f"ids={self.id1},abc",
            f"ids={self.id1},{self.id2}&days=15",
        ):
            self.assertEqual(self.client.get(f"/api/compare?{bad_q}").status_code, 400)

        self.assertEqual(self.client.get(f"/api/compare?ids={self.id1},999999").status_code, 404)

        # 正常对比（含大盘 20 日对齐到 30 日轴 + 缺失 K 线标的 id3 降级）
        r_cmp = self.client.get(f"/api/compare?ids={self.id1},{self.id2},{self.id3}&days=30&horizon=swing")
        self.assertEqual(r_cmp.status_code, 200)
        cmp_data = r_cmp.json()
        self.assertEqual(cmp_data["days"], 30)
        self.assertEqual(cmp_data["horizon"], "swing")
        dates = cmp_data["dates"]
        broad_series = cmp_data["broad_series"]
        self.assertEqual(len(dates), 30)
        self.assertEqual(len(broad_series), 30)
        # 前 10 天无大盘数据应为 None，第 11 天（首个可见大盘日）归一化为 0.0%
        self.assertTrue(all(v is None for v in broad_series[:10]))
        self.assertEqual(broad_series[10], 0.0)
        self.assertGreater(broad_series[-1], 0.0)

        by_id = {it["id"]: it for it in cmp_data["items"]}
        self.assertEqual(by_id[self.id1]["returns"][0], 0.0)
        self.assertGreater(by_id[self.id1]["period_return_pct"], 0.0)
        self.assertTrue(by_id[self.id3]["data_insufficient"])
        self.assertTrue(all(v is None for v in by_id[self.id3]["returns"]))
        self.assertIsNone(by_id[self.id3]["period_return_pct"])

        # 2) /api/radar 四大榜单排序与字段完整性
        r_radar = self.client.get("/api/radar?horizon=swing")
        self.assertEqual(r_radar.status_code, 200)
        rd = r_radar.json()
        for key in ("youpin_vs_buff_discount", "boll_squeeze", "nearest_buy_zone", "avg7_deviation"):
            self.assertIn(key, rd)
            self.assertGreaterEqual(len(rd[key]), 2)
            # data_insufficient 标的 id3 不应混入异动榜
            self.assertNotIn(self.id3, [row["id"] for row in rd[key]])

        # id1 相对 BUFF 折价率更低（更负），应排在 id2 前面
        self.assertEqual(rd["youpin_vs_buff_discount"][0]["id"], self.id1)
        # id2 横盘极窄振幅，BOLL 带宽应小于 id1，排在第一
        self.assertEqual(rd["boll_squeeze"][0]["id"], self.id2)
        # 校验偏离 7D 均价按绝对值降序
        devs = [row["abs_vs_avg7_pct"] for row in rd["avg7_deviation"]]
        self.assertEqual(devs, sorted(devs, reverse=True))
        # nearest_buy_zone 按距离买点上沿绝对值升序
        dists = [row["abs_dist_to_buy_high_pct"] for row in rd["nearest_buy_zone"]]
        self.assertEqual(dists, sorted(dists))

    def test_v2_render_signal_report_md_and_export_without_secret_leak(self) -> None:
        self.client.post("/api/settings", json={"api_key": self.secret_key})
        # 新增一条含 | 的持仓条目，保证 3 张表格全部非空且管道数严格等于 [4, 13, 10]
        self.client.post(
            "/api/items/import",
            json={
                "items": [
                    {
                        "pool": "holding",
                        "label_cn": "AK-47 | 绿色层压板 | 持仓测试 (崭新出厂)",
                        "market_hash_name": "AK-47 | Green Laminate (Factory New)",
                        "cost_price": 100.0,
                        "quantity": 1,
                        "purchased_at": 1797900000,
                    }
                ],
                "auto_fetch": False,
            },
        )

        # 直接调用 render_signal_report_md + GET /api/export/report 双重校验
        db = Database(self.db_path)
        try:
            analysis = signal_engine.analyze_market_snapshot(db, horizon="swing", fee_rate=0.02, now_ts=1798000000)
        finally:
            db.close()
        md_direct = signal_engine.render_signal_report_md(analysis)
        r_exp = self.client.get("/api/export/report")
        self.assertEqual(r_exp.status_code, 200)
        md_http = r_exp.text

        for md in (md_direct, md_http):
            self.assertNotIn(self.secret_key, md)
            self.assertIn("低吸/现价盈亏比", md)
            self.assertIn("收藏品/武器箱属性", md)
            self.assertIn("2021列车收藏品", md)
            self.assertIn("狂牙武器箱", md)
            self.assertIn("结构变点阶段", md)
            self.assertIn("差异化止损与双盈亏比", md)

            tables = _extract_markdown_tables(md)
            self.assertEqual(len(tables), 3)
            expected_pipes = [4, 16, 10]
            for idx, (tbl_lines, exp_p) in enumerate(zip(tables, expected_pipes)):
                self.assertEqual(_count_unescaped_pipes(tbl_lines[0]), exp_p, f"表 {idx} 表头列数异常")
                for row_idx, row in enumerate(tbl_lines):
                    self.assertEqual(_count_unescaped_pipes(row), exp_p, f"表 {idx} 第 {row_idx} 行列错位: {row}")


if __name__ == "__main__":
    unittest.main()
