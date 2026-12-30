"""V3.0 M2 数据层与实盘链路回归测试（7 项，零外网请求、零触碰生产库）。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import requests

from cs2_alpha.data import csgo_api_metadata as meta_mod
from cs2_alpha.data import resolver as resolver_mod
from cs2_alpha.data.db import BASE_DIR, Database
from cs2_alpha.data.steamdt_client import (
    SteamDTClient,
    SteamDTQuotaError,
    normalize_kline_points,
)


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


class TestV3DataPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "v3_data.db"
        self.db = Database(self.db_path)
        self.env_path = self.tmp_dir / ".env"
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("STEAMDT_API_KEY", "CSGO_API_PROXY", "HTTPS_PROXY", "https_proxy")
        }
        clean_env["STEAMDT_API_KEY"] = ""
        self.env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        try:
            self.db.close()
        finally:
            self._tmp.cleanup()

    # 1. 赛事纪念包 vs 纯收藏品元数据拆分 + 319 款离线缓存修正
    def test_souvenir_vs_collection_metadata_split_and_319_cache_fix(self) -> None:
        collections_cn = [
            {"id": "col-anubis", "name": "阿努比斯收藏品", "contains": [{"id": "skin-anubis-ak"}]},
            {"id": "col-fracture", "name": "裂空收藏品", "contains": [{"id": "skin-fracture-usp"}]},
        ]
        crates_cn = [
            {
                "id": "crate-4882",
                "name": "阿努比斯收藏包",
                "type": "Collection",
                "contains": [{"id": "skin-anubis-ak"}],
                "contains_rare": [],
            },
            {
                "id": "crate-sv-major",
                "name": "2024上海Major 纪念包",
                "type": "Souvenir",
                "contains": [{"id": "skin-anubis-ak"}],
                "contains_rare": [],
            },
            {
                "id": "crate-fracture",
                "name": "裂空武器箱",
                "type": "Weapon Case",
                "contains": [{"id": "skin-fracture-usp"}],
                "contains_rare": [],
            },
        ]
        skins_en = [
            {
                "id": "skin-anubis-ak",
                "name": "AK-47 | Eye of Horus",
                "collections": [{"id": "col-anubis", "name": "The Anubis Collection"}],
                "crates": [],
                "souvenir": True,
                "wears": [{"id": "w0", "name": "Factory New"}],
            },
            {
                "id": "skin-fracture-usp",
                "name": "USP-S | Monster Mashup",
                "collections": [{"id": "col-fracture", "name": "The Fracture Collection"}],
                "crates": [],
                "souvenir": False,
                "wears": [{"id": "w0", "name": "Factory New"}],
            },
        ]
        skins_cn = [
            {"id": "skin-anubis-ak", "name": "AK-47 | 荷鲁斯之眼", "wears": [{"id": "w0", "name": "崭新出厂"}]},
            {"id": "skin-fracture-usp", "name": "USP 消音版 | 怪兽大乱斗", "wears": [{"id": "w0", "name": "崭新出厂"}]},
        ]

        items_meta, _ = meta_mod._merge_skins_and_build_catalog(skins_en, skins_cn, collections_cn, crates_cn)
        ak = items_meta["AK-47 | Eye of Horus"]
        self.assertEqual(ak["crates"], [])
        self.assertEqual(len(ak["souvenir_packages"]), 2)
        self.assertTrue(ak["is_collection_only"])

        usp = items_meta["USP-S | Monster Mashup"]
        self.assertEqual(len(usp["crates"]), 1)
        self.assertEqual(usp["souvenir_packages"], [])
        self.assertFalse(usp["is_collection_only"])

        # 验证普通版 vs Souvenir 版动态判定
        meta_mod._upsert_skin_metadata_rows(self.db, items_meta, now_ts=1798000000)
        plain_meta = meta_mod.get_skin_meta_for_mhn(self.db, "AK-47 | Eye of Horus (Factory New)")
        self.assertIsNotNone(plain_meta)
        assert plain_meta is not None
        self.assertTrue(plain_meta["is_collection_only"])
        self.assertEqual(plain_meta["crates"], [])
        self.assertEqual(plain_meta["container_badge"], "纯收藏品·稀缺/炼金材料")

        sv_meta = meta_mod.get_skin_meta_for_mhn(self.db, "Souvenir AK-47 | Eye of Horus (Factory New)")
        self.assertIsNotNone(sv_meta)
        assert sv_meta is not None
        self.assertFalse(sv_meta["is_collection_only"])
        self.assertEqual(len(sv_meta["crates"]), 2)
        self.assertTrue(sv_meta["container_badge"].startswith("纪念包:"))

        # 只读加载真实本地缓存（zero network），验证 319 款收藏品修正落地
        if meta_mod.DEFAULT_META_CACHE_PATH.exists():
            db_cache = Database(self.tmp_dir / "cache_check.db")
            try:
                with mock.patch("requests.get") as get_mock:
                    loaded = meta_mod.load_meta_cache_into_db(db_cache, cache_path=meta_mod.DEFAULT_META_CACHE_PATH)
                    self.assertEqual(get_mock.call_count, 0)
                self.assertGreaterEqual(loaded, 1900)
                with db_cache.connect() as conn:
                    col_only_cnt = conn.execute(
                        "SELECT COUNT(*) AS c FROM skin_metadata WHERE is_collection_only = 1"
                    ).fetchone()["c"]
                    sv_split_cnt = conn.execute(
                        "SELECT COUNT(*) AS c FROM skin_metadata WHERE souvenir_packages_json != '[]'"
                    ).fetchone()["c"]
                self.assertEqual(int(col_only_cnt), 759)
                self.assertEqual(int(sv_split_cnt), 319)

                dl_plain = meta_mod.get_skin_meta_for_mhn(db_cache, "AWP | Dragon Lore (Factory New)")
                dl_sv = meta_mod.get_skin_meta_for_mhn(db_cache, "Souvenir AWP | Dragon Lore (Factory New)")
                self.assertIsNotNone(dl_plain)
                self.assertIsNotNone(dl_sv)
                assert dl_plain is not None and dl_sv is not None
                self.assertTrue(dl_plain["is_collection_only"])
                self.assertEqual(dl_plain["container_badge"], "纯收藏品·稀缺/炼金材料")
                self.assertFalse(dl_sv["is_collection_only"])
                self.assertTrue(dl_sv["container_badge"].startswith("纪念包:"))
            finally:
                db_cache.close()

    # 2. 特殊款式盘口快照隔离、K线隔离与链接平台ID回退
    def test_special_style_snapshot_isolation_and_kline_pricing(self) -> None:
        mhn = "★ Butterfly Knife | Doppler (Factory New)"
        gen_platforms = [
            {
                "platform": "YOUPIN",
                "platformItemId": "88001",
                "sellPrice": 3200.0,
                "sellCount": 120,
                "biddingPrice": 3100.0,
                "biddingCount": 20,
            },
            {
                "platform": "BUFF",
                "platformItemId": "99001",
                "sellPrice": 3250.0,
                "sellCount": 90,
                "biddingPrice": 3080.0,
                "biddingCount": 15,
            },
        ]
        self.db.save_price_snapshot(mhn, gen_platforms, captured_at=1798000000, special_style="")
        self.db.save_kline(
            mhn,
            "YOUPIN",
            "day",
            _make_daily_points([3150.0 + i for i in range(20)]),
            special_style="",
        )
        self.db.save_kline(
            mhn,
            "YOUPIN",
            "day",
            _make_daily_points([5800.0 + i * 4 for i in range(20)]),
            special_style="p2",
        )

        # 未写入 p2 专属盘口时，严禁读取到通用底价快照 (3200.0)
        self.assertIsNone(self.db.get_latest_snapshot(mhn, special_style="p2"))
        self.assertEqual(self.db.get_price_snapshots(mhn, special_style="p2"), [])
        batch_snaps = self.db.get_latest_snapshots_batch([(mhn, ""), (mhn, "p2")])
        self.assertIn((mhn, ""), batch_snaps)
        self.assertNotIn((mhn, "p2"), batch_snaps)
        self.assertEqual(batch_snaps[(mhn, "")]["youpin_sell"], 3200.0)

        # 通用快照平台ID仅用于构造直达链接，不含价格字段
        links = meta_mod.build_platform_links(mhn, batch_snaps[(mhn, "")]["platforms"])
        self.assertIn("templateId=88001", links["youpin"])
        self.assertIn("/goods/99001", links["buff"])

        # 验证写入 p2 专属快照、avg_7d 与 delta 均严格与 "" 隔离
        p2_platforms = [
            {
                "platform": "YOUPIN",
                "platformItemId": "88001",
                "sellPrice": 5880.0,
                "sellCount": 8,
                "biddingPrice": 5600.0,
                "biddingCount": 3,
            }
        ]
        self.db.save_price_snapshot(mhn, p2_platforms, captured_at=1798000000, special_style="p2")
        self.db.save_price_snapshot(
            mhn,
            [{**p2_platforms[0], "sellPrice": 5920.0, "sellCount": 6}],
            captured_at=1798007200,
            special_style="p2",
        )
        self.db.update_latest_avg_7d(mhn, {"avgPrice": 5850.0}, special_style="p2")

        gen_latest = self.db.get_latest_snapshot(mhn, special_style="")
        p2_latest = self.db.get_latest_snapshot(mhn, special_style="p2")
        self.assertIsNotNone(gen_latest)
        self.assertIsNotNone(p2_latest)
        assert gen_latest is not None and p2_latest is not None
        self.assertEqual(gen_latest["youpin_sell"], 3200.0)
        self.assertEqual(gen_latest["avg_7d"], {})
        self.assertEqual(p2_latest["youpin_sell"], 5920.0)
        self.assertEqual(p2_latest["avg_7d"]["avgPrice"], 5850.0)

        p2_delta = self.db.get_snapshot_delta(mhn, special_style="p2")
        self.assertEqual(p2_delta["snapshot_count"], 2)
        self.assertEqual(p2_delta["delta_youpin_sell_cnt"], -2)

        kl_batch = self.db.get_klines_batch([(mhn, ""), (mhn, "p2")], platform="YOUPIN", granularity="day")
        self.assertEqual(kl_batch[(mhn, "")]["points"][-1]["close"], 3169.0)
        self.assertEqual(kl_batch[(mhn, "p2")]["points"][-1]["close"], 5876.0)

        # ingest_mcp_bundle 注入 specialStyle="p2" 时保持隔离
        client = SteamDTClient(self.db, env_path=self.env_path)
        client.ingest_mcp_bundle(
            {
                "items": [
                    {
                        "label": "★ 蝴蝶刀 | 多普勒 P2 (崭新出厂)",
                        "marketHashName": mhn,
                        "specialStyle": "p2",
                        "avg_7d": {"avgPrice": 5999.0},
                    }
                ]
            }
        )
        p2_after = self.db.get_latest_snapshot(mhn, special_style="p2")
        gen_after = self.db.get_latest_snapshot(mhn, special_style="")
        assert p2_after is not None and gen_after is not None
        self.assertEqual(p2_after["avg_7d"]["avgPrice"], 5999.0)
        self.assertEqual(gen_after["avg_7d"], {})

    # 3. SteamDT 三级分级刷新与持久化 batch 冷却时间戳
    def test_steamdt_three_tier_refresh_and_persistent_batch_ts(self) -> None:
        client = SteamDTClient(self.db, env_path=self.env_path)
        client.save_api_key_to_env("sk-v3-refresh-mode-test")

        items = [
            ("测试饰品1", "AK-47 | Green Laminate (Factory New)"),
            ("测试饰品2", "AK-47 | Redline (Field-Tested)"),
            ("测试饰品3", "AWP | Asiimov (Field-Tested)"),
            ("测试饰品4", "USP-S | Monster Mashup (Factory New)"),
            ("测试饰品5", "Desert Eagle | Light Rail (Factory New)"),
            ("测试饰品6", "Glock-18 | Red Tire (Factory New)"),
        ]
        for cn, mhn in items:
            self.db.upsert_watchlist_item(pool="watch", group_name="测试", label_cn=cn, market_hash_name=mhn)

        # 预先为第 1、2 项写入 1 小时内的新鲜 K 线与 7 日均价（< 6h TTL）
        now_ts = int(time.time())
        pts = _make_daily_points([100.0 + i for i in range(15)])
        for _, mhn in items[:2]:
            self.db.save_kline(mhn, "YOUPIN", "day", pts, fetched_at=now_ts - 1800)
            self.db.save_price_snapshot(
                mhn,
                [{"platform": "YOUPIN", "sellPrice": 115.0, "sellCount": 100}],
                avg_7d={"avgPrice": 112.0, "_fetched_at": now_ts - 1800},
                captured_at=now_ts - 1800,
            )

        called_paths: List[str] = []

        def fake_req(method: str, path: str, **kwargs: Any) -> Any:
            called_paths.append(path)
            if path == "/open/cs2/broad/v1/index":
                return {"broadMarketIndex": 750.0, "updateTime": now_ts, "historyMarketIndexList": []}
            if path == "/open/cs2/broad/v1/kline":
                return [[now_ts - (10 - i) * 86400, 740.0, 745.0, 750.0, 738.0] for i in range(10)]
            if path == "/open/cs2/v1/price/batch":
                mhns = (kwargs.get("json_body") or {}).get("marketHashNames") or []
                return [
                    {
                        "marketHashName": m,
                        "dataList": [{"platform": "YOUPIN", "sellPrice": 120.0, "sellCount": 80}],
                    }
                    for m in mhns
                ]
            if path == "/open/cs2/v1/price/single":
                m = (kwargs.get("params") or {}).get("marketHashName", "")
                return [{"platform": "YOUPIN", "sellPrice": 120.0, "sellCount": 80, "mhn": m}]
            if path == "/open/cs2/item/v1/kline":
                return [[now_ts - (10 - i) * 86400, 100.0, 102.0, 103.0, 99.0] for i in range(10)]
            if path == "/open/cs2/v1/price/avg":
                return {"avgPrice": 118.0}
            return {}

        with mock.patch.object(client, "_request_json", side_effect=fake_req):
            # A) prices_only：命中 /price/batch，绝不调用单品 K 线/均价/大盘 K 线
            res_prices = client.refresh_watchlist_items(refresh_mode="prices_only")
            self.assertEqual(res_prices["refresh_mode"], "prices_only")
            self.assertEqual(res_prices["refreshed"], 6)
            self.assertIn("/open/cs2/v1/price/batch", called_paths)
            self.assertNotIn("/open/cs2/item/v1/kline", called_paths)
            self.assertNotIn("/open/cs2/v1/price/avg", called_paths)
            self.assertNotIn("/open/cs2/broad/v1/kline", called_paths)

            # 验证 last_batch_price_call_ts 已持久化至 SQLite meta 表，新客户端实例立即感知冷却
            persisted_ts = float(self.db.get_meta("last_batch_price_call_ts", "0") or 0)
            self.assertGreater(persisted_ts, 0.0)
            client_reloaded = SteamDTClient(self.db, env_path=self.env_path)
            self.assertAlmostEqual(client_reloaded._last_batch_price_call, persisted_ts, places=2)

            # B) incremental：仍在 62s batch 冷却期内自动走 /price/single，且跳过前 2 项未过期 K线/均价
            called_paths.clear()
            res_inc = client.refresh_watchlist_items(refresh_mode="incremental")
            self.assertEqual(res_inc["refresh_mode"], "incremental")
            self.assertEqual(res_inc["skipped_kline"], 2)
            self.assertEqual(res_inc["skipped_avg"], 2)
            self.assertNotIn("/open/cs2/v1/price/batch", called_paths)
            self.assertEqual(called_paths.count("/open/cs2/v1/price/single"), 6)
            self.assertEqual(called_paths.count("/open/cs2/item/v1/kline"), 4)
            self.assertEqual(called_paths.count("/open/cs2/v1/price/avg"), 4)

            # C) full：强制刷新全部 6 项 K 线与 7 日均价
            called_paths.clear()
            res_full = client.refresh_watchlist_items(refresh_mode="full")
            self.assertEqual(res_full["refresh_mode"], "full")
            self.assertEqual(res_full["skipped_kline"], 0)
            self.assertEqual(res_full["skipped_avg"], 0)
            self.assertEqual(called_paths.count("/open/cs2/item/v1/kline"), 6)
            self.assertEqual(called_paths.count("/open/cs2/v1/price/avg"), 6)

    # 4. SteamDT 1.05s 限速、5xx单次重试、429禁止重试、HTML保护与字段漂移告警
    def test_steamdt_rate_limit_retry_5xx_never_retry_429_and_html_guard(self) -> None:
        client = SteamDTClient(self.db, env_path=self.env_path)
        client.save_api_key_to_env("sk-v3-ratelimit-test")

        # A) 1.05s 令牌桶限速验证（用可控单调时钟与 sleep mock 验证）
        fake_clock = [100.0]
        sleeps: List[float] = []

        def fake_monotonic() -> float:
            return fake_clock[0]

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            fake_clock[0] += sec

        ok_resp = mock.Mock()
        ok_resp.status_code = 200
        ok_resp.text = '{"success": true, "data": []}'
        ok_resp.json.return_value = {"success": True, "data": []}
        ok_resp.raise_for_status.return_value = None

        with mock.patch("cs2_alpha.data.steamdt_client.time.monotonic", side_effect=fake_monotonic), mock.patch(
            "cs2_alpha.data.steamdt_client.time.sleep", side_effect=fake_sleep
        ), mock.patch.object(client._get_session(), "request", return_value=ok_resp):
            client._request_json("GET", "/open/cs2/v1/price/single", params={"marketHashName": "A"})
            fake_clock[0] += 0.20
            client._request_json("GET", "/open/cs2/v1/price/single", params={"marketHashName": "B"})
        self.assertTrue(any(abs(s - 0.85) < 1e-6 for s in sleeps))

        # B) 5xx 瞬时异常：执行 1 次 0.8s 退避重试后成功
        client._last_single_call_ts = 0.0
        resp_502 = mock.Mock()
        resp_502.status_code = 502
        resp_502.text = "Bad Gateway"
        resp_502.raise_for_status.side_effect = requests.HTTPError("502 Bad Gateway")

        resp_200 = mock.Mock()
        resp_200.status_code = 200
        resp_200.text = '{"success": true, "data": {"ok": 1}}'
        resp_200.json.return_value = {"success": True, "data": {"ok": 1}}
        resp_200.raise_for_status.return_value = None

        retry_sleeps: List[float] = []
        with mock.patch(
            "cs2_alpha.data.steamdt_client.time.sleep", side_effect=lambda s: retry_sleeps.append(s)
        ), mock.patch.object(
            client._get_session(), "request", side_effect=[resp_502, resp_200]
        ) as req_5xx:
            out = client._request_json("GET", "/open/cs2/broad/v1/index")
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(req_5xx.call_count, 2)
        self.assertIn(0.8, retry_sleeps)

        # C) HTTP 429 严禁重试，首次即抛 SteamDTQuotaError
        client._last_single_call_ts = 0.0
        resp_429 = mock.Mock()
        resp_429.status_code = 429
        resp_429.text = "Too Many Requests"
        with mock.patch("cs2_alpha.data.steamdt_client.time.sleep"), mock.patch.object(
            client._get_session(), "request", return_value=resp_429
        ) as req_429:
            with self.assertRaises(SteamDTQuotaError):
                client._request_json("GET", "/open/cs2/broad/v1/index")
        self.assertEqual(req_429.call_count, 1)

        # D) HTML 页面返回保护
        client._last_single_call_ts = 0.0
        resp_html = mock.Mock()
        resp_html.status_code = 200
        resp_html.text = "<!DOCTYPE html><html><body>Cloudflare Challenge</body></html>"
        resp_html.raise_for_status.return_value = None
        with mock.patch("cs2_alpha.data.steamdt_client.time.sleep"), mock.patch.object(
            client._get_session(), "request", return_value=resp_html
        ):
            with self.assertRaises(RuntimeError) as ctx_html:
                client._request_json("GET", "/open/cs2/broad/v1/index")
        self.assertIn("HTML", str(ctx_html.exception))

        # E) normalize_kline_points 字段漂移告警
        with self.assertLogs("cs2_alpha.data.steamdt_client", level="WARNING") as cm:
            pts = normalize_kline_points(
                [
                    {"bad_ts": 1, "c": 10},
                    {"bad_ts": 2, "c": 11},
                    {"bad_ts": 3, "c": 12},
                    {"timestamp": 1790000000, "open": 10, "close": 11, "high": 12, "low": 9},
                ]
            )
        self.assertEqual(len(pts), 1)
        self.assertTrue(any("结构漂移" in msg for msg in cm.output))

    # 5. 中文紧邻磨损解析、尾数武器/年份护栏及 data/cs2_nicknames.json 热加载
    def test_resolver_cjk_adjacent_wear_tail_guard_and_nicknames_json(self) -> None:
        client = SteamDTClient(self.db, env_path=self.env_path)
        self.db.upsert_catalog_items(
            [
                {"name": "★ 蝴蝶刀 | 多普勒 (崭新出厂)", "marketHashName": "★ Butterfly Knife | Doppler (Factory New)"},
                {"name": "AK-47 | 巨龙传说 (崭新出厂)", "marketHashName": "AWP | Dragon Lore (Factory New)"},
            ]
        )
        resolver = resolver_mod.ItemResolver(self.db, client)

        # 中文紧邻磨损与特殊款式
        r_fn = resolver.resolve_line("沙鹰轻轨FN")
        self.assertEqual(r_fn["status"], "matched")
        self.assertEqual(r_fn["parsed"]["wear_en"], "Factory New")
        self.assertEqual(r_fn["match"]["marketHashName"], "Desert Eagle | Light Rail (Factory New)")

        r_p2 = resolver.resolve_line("蝴蝶刀多普勒P2崭新")
        self.assertEqual(r_p2["status"], "matched")
        self.assertEqual(r_p2["parsed"]["special_style"], "p2")
        self.assertEqual(r_p2["parsed"]["wear_en"], "Factory New")

        # 尾数型号与年份护栏 vs 显式参考价标识
        self.assertIsNone(resolver_mod.parse_candidate_line("AK-47 火神 2024")["note_ref_price"])
        self.assertIsNone(resolver_mod.parse_candidate_line("AK47 47")["note_ref_price"])
        self.assertIsNone(resolver_mod.parse_candidate_line("SG 553")["note_ref_price"])
        self.assertIsNone(resolver_mod.parse_candidate_line("P 250")["note_ref_price"])
        self.assertEqual(resolver_mod.parse_candidate_line("AK-47 火神 @ 380")["note_ref_price"], 380.0)
        self.assertEqual(resolver_mod.parse_candidate_line("AK-47 火神 ¥380")["note_ref_price"], 380.0)
        self.assertEqual(resolver_mod.parse_candidate_line("AK-47 火神 380元")["note_ref_price"], 380.0)

        # 生产级 data/cs2_nicknames.json 规模与格式护栏校验
        nick_file = BASE_DIR / "data" / "cs2_nicknames.json"
        self.assertTrue(nick_file.exists())
        nick_raw = json.loads(nick_file.read_text(encoding="utf-8"))
        self.assertIsInstance(nick_raw, dict)
        self.assertGreaterEqual(len(nick_raw), 150)
        for k, v in nick_raw.items():
            self.assertTrue(
                resolver_mod._is_valid_nickname_target(v),
                f"俗称格式不合规: {k} -> {v}",
            )

        # 热加载验证：写入临时 JSON，更新文件内容并推进 mtime_ns
        hot_json = self.tmp_dir / "nick_hot.json"
        hot_json.write_text(json.dumps({"测试俗称甲": "Redline"}, ensure_ascii=False), encoding="utf-8")
        m1 = resolver_mod.get_skin_nicknames(hot_json)
        self.assertEqual(m1["测试俗称甲"], "Redline")

        hot_json.write_text(
            json.dumps(
                {
                    "测试俗称甲": "Vulcan",
                    "测试俗称乙": "AWP | Dragon Lore",
                    "非法无竖线": "AWP Dragon Lore",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        old_stat = hot_json.stat()
        os.utime(hot_json, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))
        m2 = resolver_mod.get_skin_nicknames(hot_json)
        self.assertEqual(m2["测试俗称甲"], "Vulcan")
        self.assertEqual(m2["测试俗称乙"], "AWP | Dragon Lore")
        self.assertNotIn("非法无竖线", m2)

    # 6. SQLite 线程复用、重入事务、三阶段迁移、批量查询与 FTS5 检索
    def test_db_thread_local_reuse_batch_queries_and_fts5_search(self) -> None:
        # A) 同线程复用与嵌套重入事务原子性（内层退出严禁提前提交）
        with self.db.connect() as c1:
            with self.db.connect() as c2:
                self.assertIs(c1, c2)
                self.assertEqual(self.db._local.tx_depth, 2)

        with self.assertRaises(RuntimeError):
            with self.db.connect() as outer:
                outer.execute(
                    "INSERT INTO meta(key, value, updated_at) VALUES ('tx_outer', '1', 1)"
                )
                with self.db.connect() as inner:
                    inner.execute(
                        "INSERT INTO meta(key, value, updated_at) VALUES ('tx_inner', '1', 1)"
                    )
                raise RuntimeError("force outer rollback")

        self.assertIsNone(self.db.get_meta("tx_outer"))
        self.assertIsNone(self.db.get_meta("tx_inner"))

        # B) 多线程复用连接并在 db.close() 时统一关闭
        worker_conn_ids: List[int] = []

        def worker_job() -> None:
            with self.db.connect() as wc1:
                worker_conn_ids.append(id(wc1))
            with self.db.connect() as wc2:
                worker_conn_ids.append(id(wc2))

        t = threading.Thread(target=worker_job)
        t.start()
        t.join(timeout=5.0)
        self.assertEqual(len(worker_conn_ids), 2)
        self.assertEqual(worker_conn_ids[0], worker_conn_ids[1])
        self.assertGreaterEqual(len(self.db._active_conns), 2)

        # C) 模拟旧版无新增列 SQLite 库平滑三阶段迁移
        legacy_path = self.tmp_dir / "legacy_v1.db"
        raw_conn = sqlite3.connect(str(legacy_path))
        raw_conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL);
            CREATE TABLE items_catalog (
                market_hash_name TEXT PRIMARY KEY,
                cn_name TEXT NOT NULL DEFAULT '',
                weapon TEXT NOT NULL DEFAULT '',
                skin_cn TEXT NOT NULL DEFAULT '',
                wear_cn TEXT NOT NULL DEFAULT '',
                is_stattrak INTEGER NOT NULL DEFAULT 0,
                is_souvenir INTEGER NOT NULL DEFAULT 0,
                platforms_json TEXT NOT NULL DEFAULT '[]',
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE price_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_hash_name TEXT NOT NULL,
                avg_7d_json TEXT NOT NULL DEFAULT '{}',
                platforms_json TEXT NOT NULL DEFAULT '[]',
                youpin_sell REAL,
                youpin_sell_cnt INTEGER,
                youpin_bid REAL,
                youpin_bid_cnt INTEGER,
                buff_sell REAL,
                buff_sell_cnt INTEGER,
                total_cn_sell_cnt INTEGER,
                captured_at INTEGER NOT NULL
            );
            CREATE TABLE skin_metadata (
                base_name_en TEXT PRIMARY KEY,
                base_name_cn TEXT NOT NULL DEFAULT '',
                image_url TEXT NOT NULL DEFAULT '',
                rarity_name TEXT NOT NULL DEFAULT '',
                rarity_color TEXT NOT NULL DEFAULT '',
                collections_json TEXT NOT NULL DEFAULT '[]',
                crates_json TEXT NOT NULL DEFAULT '[]',
                is_collection_only INTEGER NOT NULL DEFAULT 0,
                min_float REAL,
                max_float REAL,
                updated_at INTEGER NOT NULL
            );
            INSERT INTO items_catalog(market_hash_name, cn_name, updated_at)
            VALUES ('USP-S | Monster Mashup (Factory New)', 'USP消音版 | 小绿怪 (崭新出厂)', 1790000000);
            """
        )
        raw_conn.commit()
        raw_conn.close()

        migrated_db = Database(legacy_path)
        try:
            with migrated_db.connect() as mconn:
                snap_cols = {r["name"] for r in mconn.execute("PRAGMA table_info(price_snapshots)").fetchall()}
                self.assertIn("special_style", snap_cols)
                idx_rows = mconn.execute("PRAGMA index_list(price_snapshots)").fetchall()
                self.assertTrue(any(r["name"] == "idx_snapshots_item_style_time" for r in idx_rows))
            # FTS5 重建后应可命中旧表已有记录
            hits = migrated_db.search_catalog(["Monster", "Mashup"])
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["market_hash_name"], "USP-S | Monster Mashup (Factory New)")
        finally:
            migrated_db.close()

        # D) 批量只读查询接口与 FTS5 中文/英文检索
        self.db.upsert_catalog_items(
            [
                {"marketHashName": "USP-S | Monster Mashup (Factory New)", "name": "USP消音版 | 小绿怪 (崭新出厂)"},
                {"marketHashName": "AK-47 | Green Laminate (Factory New)", "name": "AK-47 | 绿色层压板 (崭新出厂)"},
            ]
        )
        self.assertEqual(len(self.db.search_catalog(["小绿怪"])), 1)
        self.assertEqual(len(self.db.search_catalog(["Green", "Laminate"])), 1)

        self.db.save_kline("AK-47 | Green Laminate (Factory New)", "YOUPIN", "day", _make_daily_points([100.0, 102.0]))
        self.db.save_price_snapshot(
            "AK-47 | Green Laminate (Factory New)",
            [{"platform": "YOUPIN", "sellPrice": 103.0, "sellCount": 50}],
        )
        self.db.upsert_skin_metadata([{"base_name_en": "AK-47 | Green Laminate", "base_name_cn": "AK-47 | 绿色层压板"}])

        k_batch = self.db.get_klines_batch([("AK-47 | Green Laminate (Factory New)", ""), ("Missing", "")])
        self.assertIn(("AK-47 | Green Laminate (Factory New)", ""), k_batch)
        s_batch = self.db.get_latest_snapshots_batch([("AK-47 | Green Laminate (Factory New)", "")])
        self.assertEqual(s_batch[("AK-47 | Green Laminate (Factory New)", "")]["youpin_sell"], 103.0)
        m_batch = self.db.get_skin_metadata_batch(["ak-47 | green laminate"])
        self.assertEqual(m_batch["ak-47 | green laminate"]["base_name_cn"], "AK-47 | 绿色层压板")

        # E) close() 清空全部句柄并支持之后重建
        self.db.close()
        self.assertEqual(len(self.db._active_conns), 0)

    # 7. 盘口快照 30 天全量 + 30~180 天每日聚合 + 180 天前清理
    def test_db_snapshot_retention_cleanup_30d_180d(self) -> None:
        now_ts = 1800000000
        mhn = "AK-47 | Green Laminate (Factory New)"

        # 近 30 天内（同日多条也必须全保留）
        recent_ts = [now_ts - 2 * 86400, now_ts - 2 * 86400 - 1800, now_ts - 20 * 86400]
        for idx, ts in enumerate(recent_ts):
            self.db.save_price_snapshot(
                mhn,
                [{"platform": "YOUPIN", "sellPrice": 100.0 + idx, "sellCount": 100 + idx}],
                captured_at=ts,
            )

        # 30~180 天区间：同一 UTC+8 日期写入 3 条 "" 与 2 条 "p2"，各自仅保留最新 1 条
        day_mid_base = now_ts - 60 * 86400
        # 确保在同一 UTC+8 日内（取 UTC+8 10:00, 12:00, 14:00）
        day_start_cn = ((day_mid_base + 28800) // 86400) * 86400 - 28800
        mid_plain_ts = [day_start_cn + 10 * 3600, day_start_cn + 12 * 3600, day_start_cn + 14 * 3600]
        for idx, ts in enumerate(mid_plain_ts):
            self.db.save_price_snapshot(
                mhn,
                [{"platform": "YOUPIN", "sellPrice": 80.0 + idx, "sellCount": 80 + idx}],
                captured_at=ts,
                special_style="",
            )
        mid_p2_ts = [day_start_cn + 11 * 3600, day_start_cn + 15 * 3600]
        for idx, ts in enumerate(mid_p2_ts):
            self.db.save_price_snapshot(
                mhn,
                [{"platform": "YOUPIN", "sellPrice": 500.0 + idx, "sellCount": 10 + idx}],
                captured_at=ts,
                special_style="p2",
            )

        # 180 天前（必须全部删除）
        old_ts = [now_ts - 181 * 86400, now_ts - 220 * 86400]
        for idx, ts in enumerate(old_ts):
            self.db.save_price_snapshot(
                mhn,
                [{"platform": "YOUPIN", "sellPrice": 60.0 + idx, "sellCount": 60 + idx}],
                captured_at=ts,
            )

        deleted = self.db.cleanup_old_snapshots(now_ts=now_ts)
        # 删除 2 条 >180d + 2 条 ""(3->1) + 1 条 "p2"(2->1) = 5 条
        self.assertEqual(deleted, 5)

        plain_left = self.db.get_price_snapshots(mhn, limit=50, special_style="")
        p2_left = self.db.get_price_snapshots(mhn, limit=50, special_style="p2")
        self.assertEqual([r["captured_at"] for r in plain_left], [day_start_cn + 14 * 3600] + sorted(recent_ts))
        self.assertEqual([r["captured_at"] for r in p2_left], [day_start_cn + 15 * 3600])


if __name__ == "__main__":
    unittest.main()
