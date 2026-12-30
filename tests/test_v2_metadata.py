"""V2.0 M1 测试：ByMykel/CSGO-API 元数据同步、代理/镜像/离线降级、目录保护与交易直达链接。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import requests

from cs2_alpha.data import csgo_api_metadata as meta_mod
from cs2_alpha.data import resolver as resolver_mod
from cs2_alpha.data.db import Database
from cs2_alpha.data.steamdt_client import SteamDTClient
from cs2_alpha.strategy import signal_engine


def _sample_bymykel_payloads() -> Dict[str, Any]:
    """构造覆盖纯收藏品、武器箱、多普勒 Phase 2 与内置俗称保护的合成 ByMykel 数据集。"""
    collections_cn = [
        {
            "id": "collection-train-2021",
            "name": "2021列车收藏品",
            "image": "https://img.example.com/col_train.png",
            "contains": [{"id": "skin-ak-green-laminate"}],
        },
        {
            "id": "collection-gamma",
            "name": "伽玛收藏品",
            "image": "https://img.example.com/col_gamma.png",
            "contains": [{"id": "skin-butterfly-doppler-p2"}],
        },
    ]
    crates_cn = [
        {
            "id": "crate-fracture",
            "name": "裂空武器箱",
            "type": "Weapon Case",
            "first_sale_date": "2020-08-06",
            "image": "https://img.example.com/crate_fracture.png",
            "contains": [{"id": "skin-usp-monster-mashup"}],
            "contains_rare": [],
        },
        {
            "id": "crate-gamma",
            "name": "伽玛武器箱",
            "type": "Weapon Case",
            "first_sale_date": "2016-06-15",
            "image": "https://img.example.com/crate_gamma.png",
            "contains": [],
            "contains_rare": [{"id": "skin-butterfly-doppler-p2"}],
        },
    ]
    skins_en = [
        {
            "id": "skin-ak-green-laminate",
            "name": "AK-47 | Green Laminate",
            "image": "https://img.example.com/ak_green.png",
            "rarity": {"name": "Classified", "color": "#d32ce6"},
            "collections": [{"id": "collection-train-2021", "name": "The 2021 Train Collection"}],
            "crates": [],
            "stattrak": False,
            "souvenir": False,
            "min_float": 0.0,
            "max_float": 0.8,
            "wears": [
                {"id": "SFUI_InvTooltip_Wear_Amount_0", "name": "Factory New"},
                {"id": "SFUI_InvTooltip_Wear_Amount_1", "name": "Minimal Wear"},
            ],
        },
        {
            "id": "skin-usp-monster-mashup",
            "name": "USP-S | Monster Mashup",
            "image": "https://img.example.com/usp_monster.png",
            "rarity": {"name": "Classified", "color": "#d32ce6"},
            "collections": [],
            "crates": [{"id": "crate-fracture", "name": "Fracture Case"}],
            "stattrak": True,
            "souvenir": False,
            "min_float": 0.0,
            "max_float": 0.7,
            "wears": [
                {"id": "SFUI_InvTooltip_Wear_Amount_0", "name": "Factory New"},
            ],
        },
        {
            "id": "skin-butterfly-doppler-p2",
            "name": "★ Butterfly Knife | Doppler",
            "image": "https://img.example.com/bfk_doppler.png",
            "rarity": {"name": "Covert", "color": "#eb4b4b"},
            "collections": [],
            "crates": [],
            "stattrak": True,
            "souvenir": False,
            "min_float": 0.0,
            "max_float": 0.08,
            "wears": [
                {"id": "SFUI_InvTooltip_Wear_Amount_0", "name": "Factory New"},
            ],
        },
        {
            "id": "skin-awp-dragon-lore",
            "name": "AWP | Dragon Lore",
            "image": "https://img.example.com/dlore.png",
            "rarity": {"name": "Covert", "color": "#eb4b4b"},
            "collections": [{"id": "collection-cobblestone", "name": "The Cobblestone Collection"}],
            "crates": [],
            "stattrak": False,
            "souvenir": True,
            "min_float": 0.0,
            "max_float": 0.7,
            "wears": [
                {"id": "SFUI_InvTooltip_Wear_Amount_0", "name": "Factory New"},
            ],
        },
    ]
    skins_cn = [
        {
            "id": "skin-ak-green-laminate",
            "name": "AK-47 | 绿色层压板",
            "image": "https://img.example.com/ak_green.png",
            "rarity": {"name": "保密", "color": "#d32ce6"},
            "wears": [
                {"id": "SFUI_InvTooltip_Wear_Amount_0", "name": "崭新出厂"},
                {"id": "SFUI_InvTooltip_Wear_Amount_1", "name": "略有磨损"},
            ],
        },
        {
            "id": "skin-usp-monster-mashup",
            "name": "USP 消音版 | 怪兽大乱斗",
            "image": "https://img.example.com/usp_monster.png",
            "rarity": {"name": "保密", "color": "#d32ce6"},
            "wears": [
                {"id": "SFUI_InvTooltip_Wear_Amount_0", "name": "崭新出厂"},
            ],
        },
        {
            "id": "skin-butterfly-doppler-p2",
            "name": "★ 蝴蝶刀 | 多普勒",
            "image": "https://img.example.com/bfk_doppler.png",
            "rarity": {"name": "隐秘", "color": "#eb4b4b"},
            "wears": [
                {"id": "SFUI_InvTooltip_Wear_Amount_0", "name": "崭新出厂"},
            ],
        },
        {
            "id": "skin-awp-dragon-lore",
            "name": "AWP | 巨龙传说",
            "image": "https://img.example.com/dlore.png",
            "rarity": {"name": "隐秘", "color": "#eb4b4b"},
            "wears": [
                {"id": "SFUI_InvTooltip_Wear_Amount_0", "name": "崭新出厂"},
            ],
        },
    ]
    return {
        "en/skins.json": skins_en,
        "zh-CN/skins.json": skins_cn,
        "zh-CN/collections.json": collections_cn,
        "zh-CN/crates.json": crates_cn,
    }


def _fake_json_response(payload: Any) -> mock.Mock:
    resp = mock.Mock()
    resp.status_code = 200
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


class TestV2Metadata(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db = Database(self.tmp_dir / "v2_meta.db")
        self.cache_path = self.tmp_dir / "csgo_api_meta_cache.json"
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("CSGO_API_PROXY", "HTTPS_PROXY", "https_proxy")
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

    def test_extract_base_name_and_fallback_matching(self) -> None:
        cases = [
            ("AK-47 | Green Laminate (Factory New)", "AK-47 | Green Laminate"),
            ("StatTrak™ USP-S | Monster Mashup (Minimal Wear)", "USP-S | Monster Mashup"),
            ("StatTrak AK-47 | Redline (Field-Tested)", "AK-47 | Redline"),
            ("Souvenir AWP | Dragon Lore (Well-Worn)", "AWP | Dragon Lore"),
            ("★ Butterfly Knife | Doppler (Factory New)", "★ Butterfly Knife | Doppler"),
            ("★ StatTrak™ Butterfly Knife | Doppler (Battle-Scarred)", "★ Butterfly Knife | Doppler"),
            ("StatTrak™ ★ Karambit | Fade (Factory New)", "★ Karambit | Fade"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(meta_mod.extract_base_name_en(raw), expected)

        self.assertEqual(meta_mod.normalize_lookup_key("  AK-47  |  Green   Laminate "), "ak-47 | green laminate")

        # 写入不含 ★ 与不含 (Phase 2) 后缀 / 含 ★ 的元数据验证多级回退命中
        self.db.upsert_skin_metadata(
            [
                {
                    "base_name_en": "★ Butterfly Knife | Doppler",
                    "base_name_cn": "★ 蝴蝶刀 | 多普勒",
                    "rarity_name": "隐秘",
                    "rarity_color": "#eb4b4b",
                    "crates": [{"id": "crate-chroma", "name": "幻彩武器箱"}],
                },
                {
                    "base_name_en": "Sport Gloves | Pandora's Box",
                    "base_name_cn": "运动手套 | 潘多拉之盒",
                    "rarity_name": "非凡",
                    "rarity_color": "#eb4b4b",
                    "crates": [{"id": "crate-glove", "name": "手套武器箱"}],
                },
            ]
        )

        # 带 (Phase 2) 后缀与 StatTrak™ 的刀皮回退匹配
        m_doppler = meta_mod.get_skin_meta_for_mhn(
            self.db, "★ StatTrak™ Butterfly Knife | Doppler (Phase 2) (Factory New)"
        )
        self.assertIsNotNone(m_doppler)
        assert m_doppler is not None
        self.assertEqual(m_doppler["base_name_en"], "★ Butterfly Knife | Doppler")
        self.assertFalse(m_doppler["is_collection_only"])

        # 带 ★ 但库中无 ★ 的手套去星号回退匹配
        m_glove = meta_mod.get_skin_meta_for_mhn(
            self.db, "★ Sport Gloves | Pandora's Box (Field-Tested)"
        )
        self.assertIsNotNone(m_glove)
        assert m_glove is not None
        self.assertEqual(m_glove["base_name_cn"], "运动手套 | 潘多拉之盒")

        # 未命中返回 None 不抛异常
        self.assertIsNone(meta_mod.get_skin_meta_for_mhn(self.db, "Unknown | Skin (Factory New)"))

    def test_proxy_priority_retry_mirror_and_offline_fallback(self) -> None:
        # 1) 代理优先级：入参 > db.get_meta > env > DEFAULT_PROXY_URL；"" / "none" 禁用
        self.assertEqual(meta_mod._resolve_proxy_url(self.db, None), meta_mod.DEFAULT_PROXY_URL)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM meta WHERE key = 'proxy_url'")
        self.assertEqual(meta_mod._resolve_proxy_url(self.db, None), meta_mod.DEFAULT_PROXY_URL)
        with mock.patch.dict(os.environ, {"CSGO_API_PROXY": "http://127.0.0.1:8888"}):
            self.assertEqual(meta_mod._resolve_proxy_url(self.db, None), "http://127.0.0.1:8888")
            self.db.set_meta("proxy_url", "http://127.0.0.1:9999")
            self.assertEqual(meta_mod._resolve_proxy_url(self.db, None), "http://127.0.0.1:9999")
            self.assertEqual(meta_mod._resolve_proxy_url(self.db, "http://127.0.0.1:7777"), "http://127.0.0.1:7777")
            self.assertIsNone(meta_mod._resolve_proxy_url(self.db, ""))
            self.assertIsNone(meta_mod._resolve_proxy_url(self.db, "none"))
        self.db.set_meta("proxy_url", "http://127.0.0.1:7897")

        # 2) force_network=False 无本地缓存时零外网请求且优雅返回 offline_empty
        with mock.patch("requests.get") as get_mock:
            res_empty = meta_mod.sync_csgo_api_metadata(self.db, cache_path=self.cache_path, force_network=False)
            self.assertEqual(get_mock.call_count, 0)
        self.assertFalse(res_empty["ok"])
        self.assertEqual(res_empty["source"], "offline_empty")
        self.assertEqual(res_empty["synced_count"], 0)

        # 3) ProxyError 时自动直连重试一次，并支持 GitHub Raw 失败切换 jsDelivr 镜像
        payloads = _sample_bymykel_payloads()
        observed_calls: List[Dict[str, Any]] = []

        def fake_get_proxy_and_mirror(url: str, **kwargs: Any) -> mock.Mock:
            proxies = kwargs.get("proxies")
            observed_calls.append({"url": url, "proxies": proxies})
            # 对 en/skins.json 模拟 GitHub Raw 遇到 ProxyError 且直连仍 502，最终切 jsDelivr 成功
            if url.startswith(meta_mod.GITHUB_RAW_BASE) and url.endswith("en/skins.json"):
                if proxies is not None:
                    raise requests.exceptions.ProxyError("proxy down")
                raise requests.HTTPError("raw 502")
            # 对 zh-CN/skins.json 模拟 ProxyError 后直连 GitHub Raw 成功
            if url.startswith(meta_mod.GITHUB_RAW_BASE) and url.endswith("zh-CN/skins.json"):
                if proxies is not None:
                    raise requests.exceptions.ProxyError("proxy down")
                return _fake_json_response(payloads["zh-CN/skins.json"])
            for suffix, body in payloads.items():
                if url.endswith(suffix):
                    return _fake_json_response(body)
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch("requests.get", side_effect=fake_get_proxy_and_mirror):
            res_sync = meta_mod.sync_csgo_api_metadata(
                self.db,
                cache_path=self.cache_path,
                proxy_url="http://127.0.0.1:7897",
                force_network=True,
            )

        self.assertTrue(res_sync["ok"])
        self.assertEqual(res_sync["source"], "github_raw+jsdelivr_cdn")
        self.assertEqual(res_sync["synced_count"], 4)
        self.assertTrue(self.cache_path.exists())
        # 验证 ProxyError 后确实发起了 proxies=None 的直连重试，且切到了 jsDelivr
        zh_calls = [c for c in observed_calls if c["url"].endswith("zh-CN/skins.json")]
        self.assertEqual(len(zh_calls), 2)
        self.assertIsNotNone(zh_calls[0]["proxies"])
        self.assertIsNone(zh_calls[1]["proxies"])
        self.assertTrue(
            any(c["url"].startswith(meta_mod.JSDELIVR_CDN_BASE) and c["url"].endswith("en/skins.json") for c in observed_calls)
        )

        # 4) 全断网时降级加载本地 csgo_api_meta_cache.json（新 DB 实例）
        db_offline = Database(self.tmp_dir / "offline_fallback.db")
        try:
            with mock.patch("requests.get", side_effect=requests.ConnectionError("network unreachable")):
                res_fb = meta_mod.sync_csgo_api_metadata(
                    db_offline, cache_path=self.cache_path, force_network=True
                )
            self.assertTrue(res_fb["ok"])
            self.assertEqual(res_fb["source"], "local_cache_fallback")
            self.assertEqual(res_fb["synced_count"], 4)
            self.assertEqual(db_offline.get_skin_metadata_count(), 4)
        finally:
            db_offline.close()

        # 5) force_network=False 且缓存存在时零外网请求静默导入
        db_silent = Database(self.tmp_dir / "silent.db")
        try:
            with mock.patch("requests.get") as get_mock2:
                res_silent = meta_mod.sync_csgo_api_metadata(
                    db_silent, cache_path=self.cache_path, force_network=False
                )
                self.assertEqual(get_mock2.call_count, 0)
            self.assertTrue(res_silent["ok"])
            self.assertEqual(res_silent["source"], "local_cache")
            self.assertEqual(res_silent["synced_count"], 4)
        finally:
            db_silent.close()

    def test_skin_metadata_and_preserve_existing_cn_nickname(self) -> None:
        # 预先写入社区俗称 "USP消音版 | 小绿怪 (崭新出厂)" 与一条仅有英文原名的条目
        self.db.upsert_catalog_items(
            [
                {
                    "marketHashName": "USP-S | Monster Mashup (Factory New)",
                    "name": "USP消音版 | 小绿怪 (崭新出厂)",
                },
                {
                    "marketHashName": "AWP | Dragon Lore (Factory New)",
                    "name": "AWP | Dragon Lore (Factory New)",
                },
            ],
            preserve_existing_cn=False,
        )

        payloads = _sample_bymykel_payloads()

        def fake_get_all(url: str, **kwargs: Any) -> mock.Mock:
            for suffix, body in payloads.items():
                if url.endswith(suffix):
                    return _fake_json_response(body)
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch("requests.get", side_effect=fake_get_all):
            res = meta_mod.sync_csgo_api_metadata(
                self.db, cache_path=self.cache_path, proxy_url="none", force_network=True
            )
        self.assertTrue(res["ok"])
        self.assertGreater(res["catalog_count"], 0)

        # 1) 验证 skin_metadata 表中纯收藏品 vs 武器箱标记与中文名称回填
        ak_meta = meta_mod.get_skin_meta_for_mhn(self.db, "AK-47 | Green Laminate (Factory New)")
        self.assertIsNotNone(ak_meta)
        assert ak_meta is not None
        self.assertTrue(ak_meta["is_collection_only"])
        self.assertEqual(ak_meta["collections"][0]["name"], "2021列车收藏品")
        self.assertEqual(ak_meta["container_badge"], "纯收藏品·稀缺/炼金材料")

        bfk_meta = meta_mod.get_skin_meta_for_mhn(self.db, "★ Butterfly Knife | Doppler (Factory New)")
        self.assertIsNotNone(bfk_meta)
        assert bfk_meta is not None
        self.assertFalse(bfk_meta["is_collection_only"])
        self.assertEqual(bfk_meta["crates"][0]["name"], "伽玛武器箱")
        self.assertEqual(bfk_meta["collections"][0]["name"], "伽玛收藏品")

        # 2) 验证 preserve_existing_cn=True 保护 "小绿怪" 不被官方译名 "怪兽大乱斗" 覆盖，
        #    同时原英文同名条目 "AWP | Dragon Lore (Factory New)" 必须被补全为中文译名
        with self.db.connect() as conn:
            row_usp = conn.execute(
                "SELECT cn_name FROM items_catalog WHERE market_hash_name = ?",
                ("USP-S | Monster Mashup (Factory New)",),
            ).fetchone()
            row_dl = conn.execute(
                "SELECT cn_name FROM items_catalog WHERE market_hash_name = ?",
                ("AWP | Dragon Lore (Factory New)",),
            ).fetchone()
        self.assertIsNotNone(row_usp)
        self.assertIn("小绿怪", row_usp["cn_name"])
        self.assertNotIn("怪兽大乱斗", row_usp["cn_name"])
        self.assertIsNotNone(row_dl)
        self.assertIn("巨龙传说", row_dl["cn_name"])

    def test_item_resolver_offline_with_local_cache_and_bymykel_cn_name(self) -> None:
        # 写入本地缓存文件并导入全量目录
        cache_data = {
            "version": 1,
            "synced_at": 1798485000,
            "source": "github_raw",
            "items": {
                "AK-47 | Vulcan": {
                    "base_name_en": "AK-47 | Vulcan",
                    "base_name_cn": "AK-47 | 火神",
                    "image_url": "https://img.example.com/vulcan.png",
                    "rarity_name": "隐秘",
                    "rarity_color": "#eb4b4b",
                    "collections": [],
                    "crates": [{"id": "crate-huntsman", "name": "猎杀者武器箱"}],
                    "is_collection_only": False,
                    "min_float": 0.0,
                    "max_float": 0.9,
                }
            },
        }
        self.cache_path.write_text(json.dumps(cache_data, ensure_ascii=False), encoding="utf-8")
        # 预先写入一条 ByMykel 风格的中文皮肤目录项
        self.db.upsert_catalog_items(
            [
                {"marketHashName": "AWP | Atheris (Factory New)", "name": "AWP | 树蝰 (崭新出厂)"},
                {"marketHashName": "AWP | Atheris (Field-Tested)", "name": "AWP | 树蝰 (久经沙场)"},
            ],
            preserve_existing_cn=True,
        )

        client = SteamDTClient(self.db, env_path=self.tmp_dir / ".env")
        with mock.patch.object(resolver_mod, "DEFAULT_META_CACHE_PATH", self.cache_path), mock.patch(
            "requests.get"
        ) as get_mock, mock.patch("requests.post") as post_mock:
            res = resolver_mod.ItemResolver(self.db, client)
            out = res.resolve_line("AWP 树蝰 崭新")
            self.assertEqual(get_mock.call_count, 0)
            self.assertEqual(post_mock.call_count, 0)

        self.assertGreater(self.db.get_skin_metadata_count(), 0)
        self.assertEqual(out["status"], "matched")
        self.assertEqual(out["match"]["marketHashName"], "AWP | Atheris (Factory New)")

    def test_build_platform_links_with_and_without_item_ids(self) -> None:
        mhn = "AK-47 | Green Laminate (Factory New)"
        # 分支 1：有有效 platformItemId
        links_with_id = meta_mod.build_platform_links(
            mhn,
            [
                {"platform": "YOUPIN", "platformItemId": "104521"},
                {"platform": "BUFF", "platformItemId": "781234"},
            ],
        )
        self.assertEqual(
            links_with_id["youpin"],
            "https://www.youpin898.com/market/goods-list?listType=10&templateId=104521&gameId=730",
        )
        self.assertEqual(
            links_with_id["buff"],
            "https://buff.163.com/goods/781234?from=market#tab=selling",
        )
        self.assertEqual(
            links_with_id["steam"],
            "https://steamcommunity.com/market/listings/730/AK-47%20%7C%20Green%20Laminate%20%28Factory%20New%29",
        )
        self.assertEqual(
            links_with_id["csfloat"],
            "https://csfloat.com/search?market_hash_name=AK-47%20%7C%20Green%20Laminate%20%28Factory%20New%29",
        )

        # 分支 2：无 platformItemId 或无效 ID ("0" / 非数字) 回退搜索链接
        links_no_id = meta_mod.build_platform_links(
            mhn,
            [
                {"platform": "YOUPIN", "platformItemId": "abc"},
                {"platform": "BUFF", "platformItemId": "0"},
            ],
        )
        self.assertEqual(
            links_no_id["youpin"],
            "https://www.youpin898.com/market/csgo?search=AK-47%20%7C%20Green%20Laminate%20%28Factory%20New%29",
        )
        self.assertEqual(
            links_no_id["buff"],
            "https://buff.163.com/market/csgo#tab=selling&search=AK-47%20%7C%20Green%20Laminate%20%28Factory%20New%29",
        )
        self.assertIn("steamcommunity.com/market/listings/730/", links_no_id["steam"])
        self.assertIn("csfloat.com/search?market_hash_name=", links_no_id["csfloat"])

    def test_collection_vs_crate_injected_into_debate(self) -> None:
        # 1) 单测直接调用 _build_debate 验证纯收藏品与武器箱分支
        base_kwargs: Dict[str, Any] = {
            "current_price": 100.0,
            "broad": {"chg_7d_pct": 1.0},
            "ma_info": {"latest": {"bias_ma20_pct": 1.5}, "alignment": "多头排列"},
            "macd_info": {"latest": {"cross_state": "金叉", "hist": 0.4}},
            "rsi_val": 54.0,
            "boll_info": {"latest": {"bandwidth_pct": 12.0, "pct_b": 55.0}},
            "pivots": {"ret_7d_pct": 2.5, "ret_30d_pct": 6.0, "pos_1y_pct": 40.0, "s60": {"drawdown_pct": -4.0}},
            "market_snap": {"youpin_sell_cnt": 220, "youpin_bid_cnt": 45, "youpin_spread_pct": 2.0, "total_cn_sell_cnt": 450},
            "levels": {
                "buy_low": 96.0,
                "buy_high": 99.0,
                "t1_price": 112.0,
                "t1_net_pct": 12.0,
                "net_rr_ratio": 1.5,
                "stop_loss": 90.0,
                "stop_loss_net_pct": -9.5,
                "fee_rate": 0.02,
                "spot_breakeven_price": 102.04,
            },
            "prob_cone": {"available": False},
            "backtest_t7": {"trades_count": 0},
            "vs_note_pct": None,
            "risk_veto": {"warnings": [], "verdict": "通过"},
        }

        col_meta = {
            "is_collection_only": True,
            "collections": [{"id": "c1", "name": "2021列车收藏品"}],
            "crates": [],
        }
        debate_col = signal_engine._build_debate(**base_kwargs, skin_meta=col_meta)
        bull_txt = "\n".join(debate_col["bull_case"])
        bear_txt = "\n".join(debate_col["bear_case"])
        self.assertIn("供给稀缺属性", bull_txt)
        self.assertIn("2021列车收藏品", bull_txt)
        self.assertNotIn("供给释放属性", bear_txt)

        crate_meta = {
            "is_collection_only": False,
            "collections": [],
            "crates": [{"id": "cr1", "name": "裂空武器箱"}],
        }
        debate_crate = signal_engine._build_debate(**base_kwargs, skin_meta=crate_meta)
        self.assertNotIn("供给稀缺属性", "\n".join(debate_crate["bull_case"]))
        self.assertIn("供给释放属性", "\n".join(debate_crate["bear_case"]))
        self.assertIn("裂空武器箱", "\n".join(debate_crate["bear_case"]))

        # 2) 端到端通过 analyze_market_snapshot 验证数据库读取 skin_metadata 并注入结果
        self.db.upsert_skin_metadata(
            [
                {
                    "base_name_en": "AK-47 | Green Laminate",
                    "base_name_cn": "AK-47 | 绿色层压板",
                    "rarity_name": "保密",
                    "rarity_color": "#d32ce6",
                    "collections": [{"id": "c1", "name": "2021列车收藏品"}],
                    "crates": [],
                    "is_collection_only": True,
                }
            ]
        )
        closes = [100.0 + (i % 5) * 0.6 for i in range(60)]
        pts = [
            {
                "timestamp": 1790000000 + i * 86400,
                "open": c,
                "close": c,
                "high": round(c * 1.01, 2),
                "low": round(c * 0.99, 2),
            }
            for i, c in enumerate(closes)
        ]
        self.db.save_broad("index", {"broadMarketIndex": 720.0, "updateTime": 1796000000})
        self.db.save_broad("kline_day", {"points": pts[:25]})
        self.db.upsert_watchlist_item(
            pool="watch",
            group_name="测试",
            label_cn="AK-47 | 绿色层压板 (崭新出厂)",
            market_hash_name="AK-47 | Green Laminate (Factory New)",
        )
        self.db.save_kline("AK-47 | Green Laminate (Factory New)", "YOUPIN", "day", pts)
        self.db.save_price_snapshot(
            "AK-47 | Green Laminate (Factory New)",
            [
                {
                    "platform": "YOUPIN",
                    "platformItemId": "202101",
                    "sellPrice": 102.0,
                    "sellCount": 250,
                    "biddingPrice": 100.0,
                    "biddingCount": 40,
                }
            ],
        )
        full = signal_engine.analyze_market_snapshot(self.db)
        w0 = full["watchlist"][0]
        self.assertIsNotNone(w0["skin_meta"])
        self.assertTrue(w0["skin_meta"]["is_collection_only"])
        self.assertIn("202101", w0["platform_links"]["youpin"])
        self.assertIn("2021列车收藏品", "\n".join(w0["debate"]["bull_case"]))


if __name__ == "__main__":
    unittest.main()
