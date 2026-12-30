"""R3 Web 服务与 REST API 全量黑盒测试（Starlette TestClient + 临时目录隔离）。"""

from __future__ import annotations

import gc
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from dotenv import dotenv_values
from starlette.testclient import TestClient

from cs2_alpha.data.db import BASE_DIR, Database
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
                "high": round(max(o, c) * 1.018, 4),
                "low": round(min(o, c) * 0.982, 4),
            }
        )
    return pts


def _make_platforms(yp_sell: float = 120.0, yp_bid: float = 117.0) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "2001",
            "sellPrice": yp_sell,
            "sellCount": 240,
            "biddingPrice": yp_bid,
            "biddingCount": 42,
            "updateTime": 1798478000,
        },
        {
            "platform": "BUFF",
            "platformItemId": "2002",
            "sellPrice": round(yp_sell * 1.02, 2),
            "sellCount": 130,
            "biddingPrice": round(yp_sell * 0.96, 2),
            "biddingCount": 22,
            "updateTime": 1798478000,
        },
        {
            "platform": "C5",
            "platformItemId": "2003",
            "sellPrice": round(yp_sell * 1.03, 2),
            "sellCount": 75,
            "biddingPrice": round(yp_sell * 1.35, 2),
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


class TestServerAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "server_test.db"
        self.env_path = self.tmp_dir / ".env"
        self.secret_key = "sk-web-secret-1234567890abcd"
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

        # 预写入最小干净样本，避免测试依赖真实外部数据或耗时 seed
        db = Database(self.db_path)
        try:
            db.save_broad(
                "index",
                {
                    "broadMarketIndex": 745.0,
                    "updateTime": 1798478000,
                    "diffYesterday": 3.5,
                    "diffYesterdayRatio": 0.47,
                    "historyMarketIndexList": [[1798470000, 741.0], [1798478000, 745.0]],
                },
            )
            db.save_broad(
                "kline_day",
                {
                    "granularity": "day",
                    "points": _make_daily_points([710.0 + i * 1.4 for i in range(25)]),
                    "summary": {},
                },
            )
            closes = [100.0 + i * 0.4 + (1.2 if i % 5 == 0 else -0.3) for i in range(70)]
            self.seed_item_id = db.upsert_watchlist_item(
                pool="watch",
                group_name="测试分组",
                label_cn="AK-47 | 绿色层压板 (崭新出厂)",
                market_hash_name="AK-47 | Green Laminate (Factory New)",
                note_ref_price=110.0,
            )
            db.save_kline(
                "AK-47 | Green Laminate (Factory New)",
                "YOUPIN",
                "day",
                _make_daily_points(closes),
            )
            db.save_price_snapshot(
                "AK-47 | Green Laminate (Factory New)",
                _make_platforms(yp_sell=closes[-1], yp_bid=closes[-1] * 0.98),
                avg_7d={"avgPrice": round(closes[-1], 2), "dataList": []},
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

    def test_static_and_health_routes(self) -> None:
        r_health = self.client.get("/api/health")
        self.assertEqual(r_health.status_code, 200)
        health = r_health.json()
        self.assertTrue(health.get("ok"))
        self.assertIn("version", health)
        self.assertGreaterEqual(health.get("item_count", 0), 1)

        r_root = self.client.get("/")
        self.assertEqual(r_root.status_code, 200)
        self.assertIn("text/html", r_root.headers.get("content-type", ""))
        self.assertIn("echarts.min.js", r_root.text)

        r_echarts = self.client.get("/static/vendor/echarts.min.js")
        self.assertEqual(r_echarts.status_code, 200)
        self.assertGreater(len(r_echarts.content), 10000)

        r_appjs = self.client.get("/static/app.js")
        self.assertEqual(r_appjs.status_code, 200)
        self.assertGreater(len(r_appjs.content), 500)

    def test_settings_masking_env_isolation_and_saved_horizon_persistence(self) -> None:
        # 初始无密钥
        r_init = self.client.get("/api/settings")
        self.assertEqual(r_init.status_code, 200)
        s0 = r_init.json()
        self.assertFalse(s0["has_api_key"])
        self.assertEqual(s0["masked_api_key"], "")

        # 保存新密钥与 horizon="mid"
        r_post = self.client.post(
            "/api/settings",
            json={
                "api_key": self.secret_key,
                "fee_rate": 0.025,
                "horizon": "mid",
                "color_scheme": "cn_red_up",
                "show_cone": True,
                "show_boll": True,
                "webhook_url": "",
            },
        )
        self.assertEqual(r_post.status_code, 200)
        self.assertNotIn(self.secret_key, r_post.text)
        s1 = r_post.json()
        self.assertTrue(s1["has_api_key"])
        self.assertEqual(s1["masked_api_key"], f"{self.secret_key[:4]}****{self.secret_key[-4:]}")
        self.assertEqual(s1["horizon"], "mid")
        self.assertAlmostEqual(s1["fee_rate"], 0.025, places=4)

        # 验证密钥仅写入临时 .env
        self.assertTrue(self.env_path.exists())
        env_vals = dotenv_values(self.env_path)
        self.assertEqual(env_vals.get("STEAMDT_API_KEY"), self.secret_key)

        # 再次 GET /api/settings 不泄露明文，且传回掩码不会覆盖真实密钥
        r_get = self.client.get("/api/settings")
        self.assertEqual(r_get.status_code, 200)
        self.assertNotIn(self.secret_key, r_get.text)
        self.assertTrue(r_get.json()["has_api_key"])

        r_post_masked = self.client.post(
            "/api/settings",
            json={"api_key": s1["masked_api_key"], "horizon": "mid"},
        )
        self.assertEqual(r_post_masked.status_code, 200)
        self.assertEqual(dotenv_values(self.env_path).get("STEAMDT_API_KEY"), self.secret_key)

        # 关键回归：保存 horizon="mid" 后，省略 query 参数的 /api/dashboard 与 /api/items/{id} 必须沿用 "mid"
        r_dash_default = self.client.get("/api/dashboard")
        self.assertEqual(r_dash_default.status_code, 200)
        dash_default = r_dash_default.json()
        self.assertEqual(dash_default["settings"]["horizon"], "mid")
        if "horizon" in dash_default:
            self.assertEqual(dash_default["horizon"], "mid")

        r_dash_mid = self.client.get("/api/dashboard?horizon=mid")
        r_dash_swing = self.client.get("/api/dashboard?horizon=swing")
        self.assertEqual(r_dash_mid.status_code, 200)
        self.assertEqual(r_dash_swing.status_code, 200)

        t1_default = dash_default["watchlist"][0]["levels"]["t1_price"]
        t1_mid = r_dash_mid.json()["watchlist"][0]["levels"]["t1_price"]
        t1_swing = r_dash_swing.json()["watchlist"][0]["levels"]["t1_price"]
        self.assertEqual(t1_default, t1_mid)
        self.assertNotEqual(t1_default, t1_swing)

        r_item_default = self.client.get(f"/api/items/{self.seed_item_id}")
        r_item_mid = self.client.get(f"/api/items/{self.seed_item_id}?horizon=mid")
        self.assertEqual(r_item_default.status_code, 200)
        self.assertEqual(r_item_mid.status_code, 200)
        item_default = r_item_default.json()
        if "horizon" in item_default:
            self.assertEqual(item_default["horizon"], "mid")
        self.assertEqual(item_default["levels"]["t1_price"], r_item_mid.json()["levels"]["t1_price"])

    def test_resolve_and_import_watch_and_holding_validation(self) -> None:
        r_res = self.client.post(
            "/api/items/resolve",
            json={"raw_text": "USP 小绿怪 崭新\n法玛斯 雅典娜之眼 崭新", "default_group": "自选"},
        )
        self.assertEqual(r_res.status_code, 200)
        results = r_res.json()["results"]
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["status"], "matched")
        self.assertEqual(results[0]["match"]["marketHashName"], "USP-S | Monster Mashup (Factory New)")

        # 非法持仓 cost_price <= 0 返回 400
        r_bad = self.client.post(
            "/api/items/import",
            json={
                "items": [
                    {
                        "pool": "holding",
                        "label_cn": "USP消音版 | 小绿怪 (崭新出厂)",
                        "market_hash_name": "USP-S | Monster Mashup (Factory New)",
                        "cost_price": 0,
                        "quantity": 1,
                    }
                ],
                "auto_fetch": False,
            },
        )
        self.assertEqual(r_bad.status_code, 400)

        # 正常导入 watch 与 holding
        r_ok = self.client.post(
            "/api/items/import",
            json={
                "items": [
                    {
                        "pool": "watch",
                        "group_name": "主力",
                        "label_cn": "USP消音版 | 小绿怪 (崭新出厂)",
                        "market_hash_name": "USP-S | Monster Mashup (Factory New)",
                        "special_style": "",
                        "note_ref_price": 240.0,
                    },
                    {
                        "pool": "holding",
                        "group_name": "持仓",
                        "label_cn": "沙漠之鹰 | 轻轨 (崭新出厂)",
                        "market_hash_name": "Desert Eagle | Light Rail (Factory New)",
                        "cost_price": 45.5,
                        "quantity": 2,
                    },
                ],
                "auto_fetch": False,
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        imp = r_ok.json()
        self.assertEqual(imp["count"], 2)
        self.assertEqual(len(imp["imported_ids"]), 2)

    def test_item_detail_to_holding_patch_409_and_delete(self) -> None:
        # 404 检查
        self.assertEqual(self.client.get("/api/items/999999").status_code, 404)
        self.assertEqual(
            self.client.post("/api/items/999999/to-holding", json={"cost_price": 100.0, "quantity": 1}).status_code,
            404,
        )
        self.assertEqual(self.client.patch("/api/items/999999", json={"group_name": "X"}).status_code, 404)
        self.assertEqual(self.client.delete("/api/items/999999").status_code, 404)

        # 正常详情结构校验
        r_det = self.client.get(f"/api/items/{self.seed_item_id}")
        self.assertEqual(r_det.status_code, 200)
        det = r_det.json()
        for key in (
            "kline",
            "indicators",
            "prob_cone",
            "backtest_t7",
            "factors",
            "debate",
            "risk_veto",
            "platforms",
            "avg_7d",
            "snapshot_delta",
            "data_source",
            "levels",
        ):
            self.assertIn(key, det)

        # to-holding 非法参数 400
        self.assertEqual(
            self.client.post(
                f"/api/items/{self.seed_item_id}/to-holding",
                json={"cost_price": -5.0, "quantity": 1},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                f"/api/items/{self.seed_item_id}/to-holding",
                json={"cost_price": 100.0, "quantity": 0},
            ).status_code,
            400,
        )

        # 正常转持仓
        r_hold = self.client.post(
            f"/api/items/{self.seed_item_id}/to-holding",
            json={"cost_price": 115.0, "quantity": 2, "user_note": "建仓"},
        )
        self.assertEqual(r_hold.status_code, 200)
        hold_data = r_hold.json()
        hid = hold_data.get("id") or (hold_data.get("item") or {}).get("id")
        self.assertIsNotNone(hid)

        # PATCH 非法值返回 400
        self.assertEqual(self.client.patch(f"/api/items/{hid}", json={"cost_price": 0}).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/items/{hid}", json={"quantity": 0}).status_code, 400)

        # PATCH 正常更新 alert_low / alert_high
        r_patch_ok = self.client.patch(
            f"/api/items/{hid}",
            json={"alert_low": 105.0, "alert_high": 150.0, "user_note": "已设提醒"},
        )
        self.assertEqual(r_patch_ok.status_code, 200)

        # PATCH 撞车 UNIQUE(pool, market_hash_name, special_style) 返回 409
        r_imp2 = self.client.post(
            "/api/items/import",
            json={
                "items": [
                    {
                        "pool": "watch",
                        "group_name": "测试",
                        "label_cn": "AK-47 | 绿色层压板 (崭新出厂) [P2]",
                        "market_hash_name": "AK-47 | Green Laminate (Factory New)",
                        "special_style": "p2",
                    }
                ],
                "auto_fetch": False,
            },
        )
        self.assertEqual(r_imp2.status_code, 200)
        p2_id = r_imp2.json()["imported_ids"][0]
        # 此时 watch 池已有 (watch, AK-47 | Green Laminate (Factory New), "")；把 p2_id 改为 special_style="" 必撞车 409
        r_conflict = self.client.patch(f"/api/items/{p2_id}", json={"special_style": ""})
        self.assertEqual(r_conflict.status_code, 409)

        # DELETE 正常删除后不可再查
        r_del = self.client.delete(f"/api/items/{p2_id}")
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(self.client.get(f"/api/items/{p2_id}").status_code, 404)

    def test_refresh_requires_key_and_stops_on_quota_error(self) -> None:
        # 1) 未配置 API Key -> 400
        r_nokey = self.client.post("/api/refresh", json={})
        self.assertEqual(r_nokey.status_code, 400)

        # 2) 配置临时 Key，再追加两款饰品；第 1 款成功、第 2 款触发 SteamDTQuotaError -> 第 3 款绝不调用
        self.client.post("/api/settings", json={"api_key": self.secret_key})
        r_imp = self.client.post(
            "/api/items/import",
            json={
                "items": [
                    {
                        "pool": "watch",
                        "label_cn": "A",
                        "market_hash_name": "AWP | Asiimov (Field-Tested)",
                    },
                    {
                        "pool": "watch",
                        "label_cn": "B",
                        "market_hash_name": "USP-S | Printstream (Factory New)",
                    },
                ],
                "auto_fetch": False,
            },
        )
        self.assertEqual(r_imp.status_code, 200)

        kline_calls: List[str] = []
        sample_pts = [[1790000000 + i * 86400, 100.0, 101.0, 102.0, 99.0] for i in range(15)]

        def fake_req(method: str, path: str, **kwargs: Any) -> Any:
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
                raise SteamDTQuotaError("配额耗尽")
            if path == "/open/cs2/v1/price/avg":
                return {"avgPrice": 100.0, "dataList": []}
            return {}

        with mock.patch.object(SteamDTClient, "_request_json", side_effect=fake_req):
            r_ref = self.client.post("/api/refresh", json={})

        self.assertEqual(r_ref.status_code, 200)
        body = r_ref.json()
        self.assertTrue(body.get("quota_exceeded"))
        self.assertEqual(body.get("refreshed"), 1)
        self.assertEqual(len(kline_calls), 2)
        self.assertNotIn(self.secret_key, r_ref.text)

    def test_refresh_propagates_auth_error_as_401_and_stops_requests(self) -> None:
        self.client.post("/api/settings", json={"api_key": self.secret_key})
        r_imp = self.client.post(
            "/api/items/import",
            json={
                "items": [
                    {"pool": "watch", "label_cn": "A", "market_hash_name": "AWP | Asiimov (Field-Tested)"},
                    {"pool": "watch", "label_cn": "B", "market_hash_name": "USP-S | Printstream (Factory New)"},
                ],
                "auto_fetch": False,
            },
        )
        self.assertEqual(r_imp.status_code, 200)

        # 场景 1：大盘阶段鉴权失败 -> 返回 401，绝不继续发起后续饰品请求
        broad_calls: List[str] = []

        def fake_broad_auth_fail(method: str, path: str, **kwargs: Any) -> Any:
            broad_calls.append(path)
            raise SteamDTAuthError("SteamDT API_KEY 凭证无效")

        with mock.patch.object(SteamDTClient, "_request_json", side_effect=fake_broad_auth_fail):
            r_auth1 = self.client.post("/api/refresh", json={})
        self.assertEqual(r_auth1.status_code, 401)
        self.assertEqual(broad_calls, ["/open/cs2/broad/v1/index"])
        self.assertIn("鉴权失败", r_auth1.text)
        self.assertNotIn(self.secret_key, r_auth1.text)

        # 场景 2：逐条刷新第 2 款饰品时鉴权失败 -> 返回 401（绝不吞错返回 200），第 3 款绝不请求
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
            r_auth2 = self.client.post("/api/refresh", json={})
        self.assertEqual(r_auth2.status_code, 401)
        self.assertEqual(len(kline_calls), 2)
        self.assertEqual(len(avg_calls), 1)
        self.assertIn("鉴权失败", r_auth2.text)
        self.assertNotIn(self.secret_key, r_auth2.text)

    def test_alerts_and_markdown_export_without_secret_leak(self) -> None:
        # 保存密钥并设置会触发提醒的 alert_high
        self.client.post("/api/settings", json={"api_key": self.secret_key})
        self.client.patch(f"/api/items/{self.seed_item_id}", json={"alert_high": 50.0})

        # 访问 /api/dashboard 自动扫描并入库提醒
        r_dash = self.client.get("/api/dashboard")
        self.assertEqual(r_dash.status_code, 200)

        r_al = self.client.get("/api/alerts")
        self.assertEqual(r_al.status_code, 200)
        al_data = r_al.json()
        self.assertGreaterEqual(al_data["unread_count"], 1)
        self.assertGreaterEqual(len(al_data["items"]), 1)

        r_read = self.client.post("/api/alerts/read")
        self.assertEqual(r_read.status_code, 200)

        r_al2 = self.client.get("/api/alerts")
        self.assertEqual(r_al2.status_code, 200)
        self.assertEqual(r_al2.json()["unread_count"], 0)

        # 导出 Markdown 报告
        r_exp = self.client.get("/api/export/report")
        self.assertEqual(r_exp.status_code, 200)
        self.assertIn("text/markdown", r_exp.headers.get("content-type", ""))
        self.assertIn("CS2 饰品量化投研与买卖信号报告", r_exp.text)
        self.assertIn(r"| #1 | AK-47 \| 绿色层压板", r_exp.text)
        self.assertNotIn("| #1 | AK-47 | 绿色层压板", r_exp.text)
        self.assertNotIn("跑赢/弱于大盘", r_exp.text)
        self.assertNotIn("-0.0%", r_exp.text)
        self.assertNotIn(self.secret_key, r_exp.text)

        tables = _extract_markdown_tables(r_exp.text)
        self.assertGreaterEqual(len(tables), 2)
        for tbl_idx, table_lines in enumerate(tables):
            header_cnt = _count_unescaped_pipes(table_lines[0])
            for row_idx, row in enumerate(table_lines):
                self.assertEqual(
                    _count_unescaped_pipes(row),
                    header_cnt,
                    f"导出报告表格 {tbl_idx} 第 {row_idx} 行未转义 | 计数不一致: {row}",
                )

    def test_resolve_endpoint_quota_circuit_breaker(self) -> None:
        self.client.post("/api/settings", json={"api_key": self.secret_key})
        with mock.patch.object(
            SteamDTClient,
            "search_items_via_remote_mcp",
            side_effect=SteamDTQuotaError("429 quota exceeded"),
        ) as remote_mock:
            r_res = self.client.post(
                "/api/items/resolve",
                json={
                    "raw_text": "未知神秘皮肤甲 崭新\n未知神秘皮肤乙 略磨\nUSP 小绿怪 崭新",
                    "default_group": "自选",
                },
            )

        self.assertEqual(r_res.status_code, 200)
        self.assertNotIn(self.secret_key, r_res.text)
        body = r_res.json()
        self.assertTrue(body.get("quota_exceeded"))
        self.assertEqual(remote_mock.call_count, 1)
        results = body["results"]
        self.assertEqual([r["status"] for r in results], ["not_found", "not_found", "matched"])
        self.assertEqual(results[2]["match"]["marketHashName"], "USP-S | Monster Mashup (Factory New)")


if __name__ == "__main__":
    unittest.main()
