"""R1 量化信号引擎、数据清洗、配额中断与 R3 提醒中心黑盒测试。"""

from __future__ import annotations

import inspect
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import requests

from cs2_alpha.alerts import AlertManager
from cs2_alpha.data.db import BASE_DIR, Database
from cs2_alpha.data.steamdt_client import (
    SteamDTClient,
    SteamDTQuotaError,
    _contains_quota_signal,
    normalize_kline_points,
    sanitize_platform_entry,
)
from cs2_alpha.strategy import signal_engine

RAW_1228_PATH = BASE_DIR / "data" / "steamdt_1228_raw.json"


def _make_daily_points(
    closes: List[float],
    *,
    start_ts: int = 1790000000,
    spread_ratio: float = 0.015,
) -> List[Dict[str, Any]]:
    pts: List[Dict[str, Any]] = []
    for idx, c in enumerate(closes):
        o = closes[idx - 1] if idx > 0 else c
        hi = round(max(o, c) * (1.0 + spread_ratio), 4)
        lo = round(min(o, c) * (1.0 - spread_ratio), 4)
        pts.append(
            {
                "timestamp": start_ts + idx * 86400,
                "open": round(o, 4),
                "close": round(c, 4),
                "high": hi,
                "low": lo,
            }
        )
    return pts


def _make_broad_payload(
    closes: List[float],
    *,
    index_now: Optional[float] = None,
    intraday_low: Optional[float] = None,
    start_ts: int = 1795000000,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    pts = _make_daily_points(closes, start_ts=start_ts, spread_ratio=0.006)
    now_val = float(index_now if index_now is not None else closes[-1])
    prev_val = float(closes[-2]) if len(closes) >= 2 else now_val
    last_ts = pts[-1]["timestamp"]
    low_24h = float(intraday_low if intraday_low is not None else now_val * 0.996)
    hist_24h = [
        [last_ts - 7200, round(now_val * 0.998, 2)],
        [last_ts - 3600, round(low_24h, 2)],
        [last_ts, round(now_val, 2)],
    ]
    broad_index = {
        "broadMarketIndex": round(now_val, 2),
        "updateTime": last_ts,
        "diffYesterday": round(now_val - prev_val, 2),
        "diffYesterdayRatio": round((now_val - prev_val) / prev_val * 100.0, 2) if prev_val else 0.0,
        "historyMarketIndexList": hist_24h,
    }
    broad_kline = {
        "granularity": "day",
        "summary": {
            "highestPrice": round(max(p["high"] for p in pts), 2),
            "lowestPrice": round(min(p["low"] for p in pts), 2),
            "averageClosePrice": round(sum(closes) / len(closes), 2),
            "changePercent": round((closes[-1] - closes[0]) / closes[0] * 100.0, 2),
            "startTime": pts[0]["timestamp"],
            "endTime": pts[-1]["timestamp"],
        },
        "points": pts,
    }
    return broad_index, broad_kline


def _make_platforms(
    *,
    yp_sell: float = 100.0,
    yp_sell_cnt: int = 240,
    yp_bid: float = 98.0,
    yp_bid_cnt: int = 45,
    buff_sell: float = 102.0,
    buff_sell_cnt: int = 100,
    c5_sell: float = 103.0,
    c5_sell_cnt: int = 60,
    c5_bid: float = 150.0,
) -> List[Dict[str, Any]]:
    return [
        {
            "platform": "YOUPIN",
            "platformItemId": "1001",
            "sellPrice": yp_sell,
            "sellCount": yp_sell_cnt,
            "biddingPrice": yp_bid,
            "biddingCount": yp_bid_cnt,
            "updateTime": 1798478000,
        },
        {
            "platform": "BUFF",
            "platformItemId": "1002",
            "sellPrice": buff_sell,
            "sellCount": buff_sell_cnt,
            "biddingPrice": round(buff_sell * 0.95, 2),
            "biddingCount": 20,
            "updateTime": 1798478000,
        },
        {
            "platform": "C5",
            "platformItemId": "1003",
            "sellPrice": c5_sell,
            "sellCount": c5_sell_cnt,
            "biddingPrice": c5_bid,
            "biddingCount": 12,
            "updateTime": 1798478000,
        },
    ]


def _count_unescaped_pipes(line: str) -> int:
    """统计 Markdown 表格行中未转义竖线 `|` 的数量（前导连续反斜杠为偶数个）。"""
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


class TestDataSanitizationAndQuota(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "test.db"
        self.env_path = self.tmp_dir / ".env"
        self.db = Database(self.db_path)
        self.env_patch = mock.patch.dict(os.environ, {"STEAMDT_API_KEY": ""}, clear=False)
        self.env_patch.start()
        self.client = SteamDTClient(self.db, env_path=self.env_path)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.db.close()
        self._tmp.cleanup()

    def test_normalize_kline_points_openapi_ms_dedup_sort_envelope(self) -> None:
        # [timestamp, open, close, high, low]；刻意打乱顺序、含毫秒、重复时间戳与错误包络
        raw = [
            [1790086400000, 105.0, 112.0, 108.0, 106.0],  # high < close, low > open
            [1790000000, 100.0, 95.0, 99.0, 96.0],       # high < open, low > close
            [1790000000000, 100.0, 98.0, 101.0, 97.0],   # 重复秒级时间戳应覆盖去重
            [0, 100.0, 100.0, 101.0, 99.0],              # 非法时间戳忽略
            [1790172800, -1.0, 100.0, 101.0, 99.0],      # 非法负价忽略
            ["bad"],
        ]
        pts = normalize_kline_points(raw)
        self.assertEqual(len(pts), 2)
        self.assertEqual([p["timestamp"] for p in pts], [1790000000, 1790086400])
        # 验证 open/close 顺序没有写反，且包络修复正确
        self.assertEqual(pts[0]["open"], 100.0)
        self.assertEqual(pts[0]["close"], 98.0)
        self.assertEqual(pts[0]["high"], 101.0)
        self.assertEqual(pts[0]["low"], 97.0)

        self.assertEqual(pts[1]["open"], 105.0)
        self.assertEqual(pts[1]["close"], 112.0)
        self.assertEqual(pts[1]["high"], 112.0)
        self.assertEqual(pts[1]["low"], 105.0)

    def test_sanitize_platform_entry_strict_gt_and_1228_c5_dirty_data(self) -> None:
        # 严格校验 biddingPrice > sellPrice（如 101 > 100，不允许 5% 容差放行）
        anomalous = sanitize_platform_entry(
            {
                "platform": "c5",
                "sellPrice": 100.0,
                "sellCount": 20,
                "biddingPrice": 101.0,
                "biddingCount": 5,
            }
        )
        self.assertTrue(anomalous["bidAnomalous"])
        self.assertIsNone(anomalous["effectiveBidPrice"])
        self.assertIsNone(anomalous["spreadPct"])

        normal = sanitize_platform_entry(
            {
                "platform": "YOUPIN",
                "sellPrice": 100.0,
                "sellCount": 120,
                "biddingPrice": 97.5,
                "biddingCount": 30,
            }
        )
        self.assertFalse(normal["bidAnomalous"])
        self.assertEqual(normal["effectiveBidPrice"], 97.5)
        self.assertEqual(normal["spreadPct"], 2.5)

        # 读取只读基线 data/steamdt_1228_raw.json 中的真实 C5 脏数据
        raw_1228 = json.loads(RAW_1228_PATH.read_text(encoding="utf-8"))
        c5_checked = 0
        for item in raw_1228["items"]:
            for p in item["prices"]["platforms"]:
                if p.get("platform") == "C5":
                    c5_checked += 1
                    cleaned = sanitize_platform_entry(p)
                    self.assertGreater(p["biddingPrice"], p["sellPrice"])
                    self.assertTrue(cleaned["bidAnomalous"], f"{item['marketHashName']} C5 应标记异常")
                    self.assertIsNone(cleaned["effectiveBidPrice"])
                    self.assertIsNone(cleaned["spreadPct"])
        self.assertEqual(c5_checked, 11)

    def test_refresh_watchlist_aborts_immediately_on_quota_error(self) -> None:
        self.client.save_api_key_to_env("sk-test-quota-123456")
        items = [
            ("测试A", "AK-47 | Redline (Field-Tested)"),
            ("测试B", "AWP | Asiimov (Field-Tested)"),
            ("测试C", "USP-S | Printstream (Factory New)"),
        ]
        for cn, mhn in items:
            self.db.upsert_watchlist_item(pool="watch", group_name="测试", label_cn=cn, market_hash_name=mhn)

        calls: List[tuple[str, str]] = []
        sample_pts = [[1790000000 + i * 86400, 100.0, 101.0, 102.0, 99.0] for i in range(15)]

        def fake_request(method: str, path: str, **kwargs: Any) -> Any:
            calls.append((method, path))
            if path == "/open/cs2/broad/v1/index":
                return {"broadMarketIndex": 750.0, "updateTime": 1798478000, "diffYesterday": 1.0, "diffYesterdayRatio": 0.1, "historyMarketIndexList": [[1798470000, 749.0], [1798478000, 750.0]]}
            if path == "/open/cs2/broad/v1/kline":
                return sample_pts
            if path == "/open/cs2/v1/price/single":
                mhn = (kwargs.get("params") or {}).get("marketHashName", "")
                return _make_platforms()
            if path == "/open/cs2/item/v1/kline":
                body = kwargs.get("json_body") or {}
                if body.get("marketHashName") == "AK-47 | Redline (Field-Tested)":
                    return sample_pts
                raise SteamDTQuotaError("配额上限已达")
            if path == "/open/cs2/v1/price/avg":
                return {"avgPrice": 100.0, "dataList": []}
            return {}

        with mock.patch.object(self.client, "_request_json", side_effect=fake_request):
            res = self.client.refresh_watchlist_items()

        self.assertTrue(res.get("quota_exceeded"))
        self.assertEqual(res.get("refreshed"), 1)
        # 触发配额错误后立即中止：第 2 款失败后，第 3 款的 kline 和 avg 绝对不会被请求
        kline_calls = [c for c in calls if c[1] == "/open/cs2/item/v1/kline"]
        avg_calls = [c for c in calls if c[1] == "/open/cs2/v1/price/avg"]
        self.assertEqual(len(kline_calls), 2)
        self.assertEqual(len(avg_calls), 1)
        # 已成功落库的第 1 款数据应被保留
        cached = self.db.get_kline("AK-47 | Redline (Field-Tested)", platform="YOUPIN", granularity="day")
        self.assertIsNotNone(cached)
        self.assertGreater(len(cached["points"]), 0)

    def test_fetch_raise_on_quota_flag(self) -> None:
        self.client.save_api_key_to_env("sk-test-quota-flag-1234")
        self.db.save_broad("index", {"broadMarketIndex": 700.0}, fetched_at=100)
        with mock.patch.object(self.client, "_request_json", side_effect=SteamDTQuotaError("429")):
            # 默认 False 时允许回退旧缓存
            cached = self.client.fetch_broad_index(ttl_seconds=0)
            self.assertEqual(cached["broadMarketIndex"], 700.0)
            # raise_on_quota=True 时必须向外抛出
            with self.assertRaises(SteamDTQuotaError):
                self.client.fetch_broad_index(ttl_seconds=0, raise_on_quota=True)

    def test_contains_quota_signal_and_remote_mcp_quota_errors(self) -> None:
        positive_cases = [
            "429",
            "HTTP 429 Too Many Requests",
            "触发配额上限",
            "请求频率限流",
            "API Quota Exceeded",
            "Rate Limit Reached",
        ]
        for txt in positive_cases:
            with self.subTest(quota_text=txt):
                self.assertTrue(_contains_quota_signal(txt))

        negative_cases = ["", "ok", "item not found", "connection timeout"]
        for txt in negative_cases:
            with self.subTest(non_quota_text=txt):
                self.assertFalse(_contains_quota_signal(txt))

        self.client.save_api_key_to_env("sk-test-mcp-quota-9999")

        def _fake_resp(*, status_code: int = 200, text: str = "", json_data: Any = None) -> mock.Mock:
            resp = mock.Mock()
            resp.status_code = status_code
            resp.text = text if text else (json.dumps(json_data, ensure_ascii=False) if json_data is not None else "")
            if json_data is not None:
                resp.json.return_value = json_data
            else:
                resp.json.side_effect = ValueError("not json")
            if status_code >= 400:
                resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
            else:
                resp.raise_for_status.return_value = None
            return resp

        quota_responses = [
            ("http_429", _fake_resp(status_code=429, text="Too Many Requests")),
            ("http_403_quota_text", _fake_resp(status_code=403, text="今日请求配额已达上限")),
            (
                "jsonrpc_error_quota",
                _fake_resp(json_data={"jsonrpc": "2.0", "id": 1, "error": {"code": -32001, "message": "Rate limit"}}),
            ),
            (
                "result_is_error_quota",
                _fake_resp(
                    json_data={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {"isError": True, "content": [{"type": "text", "text": "配额上限 429"}]},
                    }
                ),
            ),
            (
                "result_text_json_quota",
                _fake_resp(
                    json_data={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "isError": False,
                            "content": [{"type": "text", "text": json.dumps({"success": False, "errorMsg": "quota exceeded"})}],
                        },
                    }
                ),
            ),
        ]
        for label, fake_r in quota_responses:
            with self.subTest(case=label):
                with mock.patch.object(self.client._session, "post", return_value=fake_r):
                    with self.assertRaises(SteamDTQuotaError):
                        self.client.search_items_via_remote_mcp("AK-47")

        # 非配额类普通 JSON-RPC 错误应返回空列表而不误报 SteamDTQuotaError
        normal_err = _fake_resp(json_data={"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "invalid params"}})
        with mock.patch.object(self.client._session, "post", return_value=normal_err):
            self.assertEqual(self.client.search_items_via_remote_mcp("AK-47"), [])


class TestSignalEngineAndAlerts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db = Database(self.tmp_dir / "engine.db")
        self.env_path = self.tmp_dir / ".env"
        self.env_patch = mock.patch.dict(os.environ, {"STEAMDT_API_KEY": ""}, clear=False)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.db.close()
        self._tmp.cleanup()

    def _seed_single_watch_item(
        self,
        *,
        mhn: str = "AK-47 | Green Laminate (Factory New)",
        label: str = "AK-47 | 绿色层压板 (崭新出厂)",
        closes: Optional[List[float]] = None,
        platforms: Optional[List[Dict[str, Any]]] = None,
        broad_closes: Optional[List[float]] = None,
        broad_index_now: Optional[float] = None,
        broad_intraday_low: Optional[float] = None,
    ) -> int:
        if broad_closes is None:
            broad_closes = [700 + i * 2.0 for i in range(25)]
        bi, bk = _make_broad_payload(
            broad_closes,
            index_now=broad_index_now,
            intraday_low=broad_intraday_low,
        )
        self.db.save_broad("index", bi)
        self.db.save_broad("kline_day", bk)

        item_id = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="测试分组",
            label_cn=label,
            market_hash_name=mhn,
            note_ref_price=100.0,
        )
        if closes is not None:
            pts = _make_daily_points(closes)
            self.db.save_kline(
                mhn,
                platform="YOUPIN",
                granularity="day",
                points=pts,
                summary={
                    "highestPrice": round(max(p["high"] for p in pts), 2),
                    "lowestPrice": round(min(p["low"] for p in pts), 2),
                    "averageClosePrice": round(sum(closes) / len(closes), 2),
                },
            )
        if platforms is not None:
            self.db.save_price_snapshot(
                mhn,
                platforms,
                avg_7d={"avgPrice": round(closes[-1], 2) if closes else 100.0, "dataList": []},
            )
        return item_id

    def _eval_broad_via_engine(
        self,
        broad_closes: List[float],
        *,
        index_now: Optional[float] = None,
        intraday_low: Optional[float] = None,
    ) -> Dict[str, Any]:
        bi, bk = _make_broad_payload(
            broad_closes,
            index_now=index_now,
            intraday_low=intraday_low,
        )
        self.db.save_broad("index", bi)
        self.db.save_broad("kline_day", bk)
        if len(self.db.list_watchlist()) == 0:
            item_closes = [100.0 + (i % 5) for i in range(65)]
            self.db.upsert_watchlist_item(
                pool="watch",
                group_name="锚点",
                label_cn="沙漠之鹰 | 轻轨 (崭新出厂)",
                market_hash_name="Desert Eagle | Light Rail (Factory New)",
            )
            self.db.save_kline(
                "Desert Eagle | Light Rail (Factory New)",
                platform="YOUPIN",
                granularity="day",
                points=_make_daily_points(item_closes),
            )
            self.db.save_price_snapshot("Desert Eagle | Light Rail (Factory New)", _make_platforms())
        res = signal_engine.analyze_market_snapshot(self.db)
        return res["broad"]

    def test_evaluate_broad_regime_five_states_and_fallback(self) -> None:
        self.assertTrue(callable(signal_engine.evaluate_broad_regime))

        # 1) bull_trend: index > ma5 > ma10 > ma20, rsi < 72, drawdown > -2.5%
        bull_closes = [700.0, 702.0, 700.5, 704.0, 701.0, 706.0, 703.0, 709.0, 706.0, 712.0,
                       709.0, 715.0, 712.0, 718.0, 715.0, 721.0, 718.0, 724.0, 721.0, 727.0,
                       724.0, 730.0, 727.0, 733.0, 735.0]
        b1 = self._eval_broad_via_engine(bull_closes)
        self.assertEqual(b1["regime_code"], "bull_trend")
        self.assertAlmostEqual(b1["regime_bias"], 0.7, places=2)
        self.assertAlmostEqual(b1["base_market_score"], 18.0, places=2)

        # 2) pullback_stabilize: index > ma20, ma10 > ma20, drawdown in [-6.0, -0.5]
        pb_closes = [700 + i * 3.0 for i in range(21)] + [762.0, 755.0, 748.0, 746.0]
        b2 = self._eval_broad_via_engine(pb_closes, index_now=746.0, intraday_low=740.0)
        self.assertEqual(b2["regime_code"], "pullback_stabilize")
        self.assertGreater(b2["regime_bias"], 0.0)

        # 3) overheated_top: index > ma20 * 1.10, rsi >= 78, chg_14d >= 15%, intraday rebound < 0.6%
        oh_closes = [600.0 + i * 2.0 for i in range(10)] + [625.0 + (i ** 1.4) * 5.0 for i in range(15)]
        b3 = self._eval_broad_via_engine(oh_closes, index_now=oh_closes[-1], intraday_low=oh_closes[-1] * 0.999)
        self.assertEqual(b3["regime_code"], "overheated_top")
        self.assertAlmostEqual(b3["regime_bias"], -0.2, places=2)
        self.assertAlmostEqual(b3["base_market_score"], 10.5, places=2)

        # 4) sideways_range: -4 <= bias_ma20 <= 4 and abs(chg_7d) <= 4
        sw_closes = [750.0 + ((i % 4) - 1.5) * 2.0 for i in range(25)]
        b4 = self._eval_broad_via_engine(sw_closes, index_now=750.0)
        self.assertEqual(b4["regime_code"], "sideways_range")
        self.assertAlmostEqual(b4["regime_bias"], 0.0, places=2)
        self.assertAlmostEqual(b4["base_market_score"], 12.5, places=2)

        # 5) bear_risk: index < ma20 and (chg_7d < -3 or ma5 < ma10 < ma20)
        bear_closes = [800.0 - i * 4.5 for i in range(25)]
        b5 = self._eval_broad_via_engine(bear_closes)
        self.assertEqual(b5["regime_code"], "bear_risk")
        self.assertAlmostEqual(b5["regime_bias"], -0.8, places=2)
        self.assertAlmostEqual(b5["base_market_score"], 5.5, places=2)

        # 6) 默认兜底分支：样本不足 (< 20 日，ma20 为 None) 不抛异常并走兜底分类
        short_broad = [700.0, 702.0, 704.0, 708.0, 712.0, 718.0, 722.0, 726.0, 730.0]
        b_fb = self._eval_broad_via_engine(short_broad)
        self.assertIn(b_fb["regime_code"], ("pullback_stabilize", "sideways_range", "bear_risk"))
        self.assertIsNotNone(b_fb["base_market_score"])

        # 直接校验 evaluate_broad_regime 可调用性（按其签名绑定）
        sig = inspect.signature(signal_engine.evaluate_broad_regime)
        self.assertGreaterEqual(len(sig.parameters), 2)

    def test_horizon_profiles_and_medium_alias(self) -> None:
        # 构造稳定走高后温和回踩的健康 80 日序列
        closes = [100.0 + (i * 0.4) + (2.5 if i % 6 == 0 else -0.5) for i in range(80)]
        self._seed_single_watch_item(closes=closes, platforms=_make_platforms(yp_sell=closes[-1], yp_bid=closes[-1] * 0.98))

        r_short = signal_engine.analyze_market_snapshot(self.db, horizon="short", fee_rate=0.02)
        r_swing = signal_engine.analyze_market_snapshot(self.db, horizon="swing", fee_rate=0.02)
        r_mid = signal_engine.analyze_market_snapshot(self.db, horizon="mid", fee_rate=0.02)
        r_medium = signal_engine.analyze_market_snapshot(self.db, horizon="medium", fee_rate=0.02)

        w_short = r_short["watchlist"][0]
        w_swing = r_swing["watchlist"][0]
        w_mid = r_mid["watchlist"][0]
        w_medium = r_medium["watchlist"][0]

        # medium 别名必须与 mid 完全等价并规范化为 mid
        self.assertEqual(r_medium["summary"]["horizon"], "mid")
        self.assertEqual(w_medium["levels"]["t1_price"], w_mid["levels"]["t1_price"])
        self.assertEqual(w_medium["levels"]["t2_price"], w_mid["levels"]["t2_price"])
        self.assertEqual(w_medium["levels"]["stop_loss"], w_mid["levels"]["stop_loss"])

        # 三档周期目标位应随周期拉长而递增（至少 mid > short）
        self.assertLess(w_short["levels"]["t1_price"], w_swing["levels"]["t1_price"])
        self.assertLess(w_swing["levels"]["t1_price"], w_mid["levels"]["t1_price"])
        self.assertLess(w_short["levels"]["t2_price"], w_mid["levels"]["t2_price"])
        self.assertGreaterEqual(w_short["levels"]["stop_loss"], w_mid["levels"]["stop_loss"])

    def test_fee_rate_impacts_breakeven_and_net_returns(self) -> None:
        closes = [100.0 + i * 0.25 for i in range(70)]
        self._seed_single_watch_item(closes=closes, platforms=_make_platforms(yp_sell=closes[-1], yp_bid=closes[-1] * 0.98))

        r_zero = signal_engine.analyze_market_snapshot(self.db, horizon="swing", fee_rate=0.0)
        r_low = signal_engine.analyze_market_snapshot(self.db, horizon="swing", fee_rate=0.02)
        r_high = signal_engine.analyze_market_snapshot(self.db, horizon="swing", fee_rate=0.06)

        lv0 = r_zero["watchlist"][0]["levels"]
        lv2 = r_low["watchlist"][0]["levels"]
        lv6 = r_high["watchlist"][0]["levels"]

        self.assertLess(lv0["breakeven_price"], lv2["breakeven_price"])
        self.assertLess(lv2["breakeven_price"], lv6["breakeven_price"])
        # 相同卖价下（或按比例），高费率净收益率应严格低于零费率
        # 验证净收益率公式与 fee_rate 一致
        anchor2 = round((lv2["buy_low"] + lv2["buy_high"]) / 2, 2)
        expected_t1_net_2 = round((lv2["t1_price"] * 0.98 - anchor2) / anchor2 * 100.0, 2)
        self.assertAlmostEqual(lv2["t1_net_pct"], expected_t1_net_2, delta=0.15)
        self.assertLess(lv6["t1_from_spot_net_pct"], lv0["t1_from_spot_net_pct"])

    def test_cro_risk_veto_rules_and_cap_without_upgrade(self) -> None:
        # 规则 1：在售少高控盘 (youpin_sell_cnt < 50 或 total_cn_sell_cnt < 180)
        closes_ok = [100.0 + (i % 5) * 0.8 for i in range(70)]
        self._seed_single_watch_item(
            mhn="Item | LowSupply (Factory New)",
            label="低在售测试",
            closes=closes_ok,
            platforms=_make_platforms(yp_sell=102.0, yp_sell_cnt=30, yp_bid=100.0, yp_bid_cnt=30, buff_sell_cnt=40, c5_sell_cnt=20),
        )
        res1 = signal_engine.analyze_market_snapshot(self.db)
        w1 = res1["watchlist"][0]
        self.assertTrue(w1["risk_veto"]["triggered"])
        codes1 = {r["code"] for r in w1["risk_veto"]["rules_hit"]}
        self.assertIn("low_supply_manipulation", codes1)
        self.assertLessEqual(w1["total_score"], 58.0)
        self.assertIn(w1["signal_tier"], ("watch", "caution", "avoid"))

        # 规则 2：求购断层或价差过宽（含 YOUPIN 自身 biddingPrice > sellPrice 脏数据，禁止读 raw youpin_bid 列）
        db2 = Database(self.tmp_dir / "veto2.db")
        try:
            bi, bk = _make_broad_payload([700 + i * 1.5 for i in range(25)])
            db2.save_broad("index", bi)
            db2.save_broad("kline_day", bk)
            db2.upsert_watchlist_item(pool="watch", group_name="测试", label_cn="脏求购测试", market_hash_name="Item | DirtyBid (Factory New)")
            db2.save_kline("Item | DirtyBid (Factory New)", "YOUPIN", "day", _make_daily_points(closes_ok))
            # YOUPIN 求购 120 > 在售价 100（脏数据！数据库 raw youpin_bid 列是 120，但清洗后必须置 None）
            db2.save_price_snapshot(
                "Item | DirtyBid (Factory New)",
                _make_platforms(yp_sell=100.0, yp_sell_cnt=220, yp_bid=120.0, yp_bid_cnt=35, buff_sell_cnt=120, c5_sell_cnt=80),
            )
            res2 = signal_engine.analyze_market_snapshot(db2)
        finally:
            db2.close()
        w2 = res2["watchlist"][0]
        self.assertTrue(w2["risk_veto"]["triggered"])
        self.assertIn("thin_bid_or_wide_spread", {r["code"] for r in w2["risk_veto"]["rules_hit"]})
        self.assertLessEqual(w2["total_score"], 58.0)

        # 规则 3：RSI >= 73 超买追高否决
        db3 = Database(self.tmp_dir / "veto3.db")
        try:
            db3.save_broad("index", bi)
            db3.save_broad("kline_day", bk)
            hot_closes = [100.0 + i * 0.1 for i in range(50)] + [105.0 + i * 3.5 for i in range(20)]
            db3.upsert_watchlist_item(pool="watch", group_name="测试", label_cn="超买追高测试", market_hash_name="Item | Overbought (Factory New)")
            db3.save_kline("Item | Overbought (Factory New)", "YOUPIN", "day", _make_daily_points(hot_closes))
            db3.save_price_snapshot(
                "Item | Overbought (Factory New)",
                _make_platforms(yp_sell=hot_closes[-1], yp_sell_cnt=300, yp_bid=hot_closes[-1] * 0.98, yp_bid_cnt=50, buff_sell_cnt=150, c5_sell_cnt=100),
            )
            res3 = signal_engine.analyze_market_snapshot(db3)
        finally:
            db3.close()
        w3 = res3["watchlist"][0]
        self.assertTrue(w3["risk_veto"]["triggered"])
        self.assertIn("rsi_overbought_chase", {r["code"] for r in w3["risk_veto"]["rules_hit"]})
        self.assertIn(w3["signal_tier"], ("caution", "avoid"))
        self.assertLessEqual(w3["total_score"], 58.0)

        # 仅封顶不升级测试：构造 raw_score < 35 (avoid) 且仅命中 1 条规则的标的，绝不能升格为 caution 或 watch
        db4 = Database(self.tmp_dir / "veto_no_upgrade.db")
        try:
            bear_bi, bear_bk = _make_broad_payload([820.0 - i * 5.0 for i in range(25)])
            db4.save_broad("index", bear_bi)
            db4.save_broad("kline_day", bear_bk)
            # 持续暴跌 + 仅轻度低在售 (45 < 50，总在售 300 >= 180) + 正常求购价差
            crash_closes = [220.0 - i * 2.0 for i in range(60)] + [100.0 - i * 2.2 for i in range(10)]
            db4.upsert_watchlist_item(pool="watch", group_name="测试", label_cn="原本高危规避", market_hash_name="Item | AlreadyAvoid (Factory New)")
            db4.save_kline("Item | AlreadyAvoid (Factory New)", "YOUPIN", "day", _make_daily_points(crash_closes))
            db4.save_price_snapshot(
                "Item | AlreadyAvoid (Factory New)",
                _make_platforms(yp_sell=crash_closes[-1], yp_sell_cnt=45, yp_bid=crash_closes[-1] * 0.90, yp_bid_cnt=12, buff_sell=crash_closes[-1] * 0.95, buff_sell_cnt=200, c5_sell_cnt=100),
            )
            res4 = signal_engine.analyze_market_snapshot(db4)
        finally:
            db4.close()
        w4 = res4["watchlist"][0]
        self.assertLess(w4["raw_score"], 35.0)
        self.assertEqual(w4["signal_tier"], "avoid")

    def test_empty_and_short_kline_degradation(self) -> None:
        # 1) 完全空 K 线 + 无快照
        id_empty = self._seed_single_watch_item(
            mhn="Item | EmptyKline (Factory New)",
            label="空K线标的",
            closes=None,
            platforms=None,
        )
        # 2) 短序列 (8 根 < 12)
        id_short = self.db.upsert_watchlist_item(
            pool="watch",
            group_name="测试分组",
            label_cn="短K线标的",
            market_hash_name="Item | ShortKline (Factory New)",
        )
        self.db.save_kline("Item | ShortKline (Factory New)", "YOUPIN", "day", _make_daily_points([100, 102, 101, 103, 104, 103, 105, 106]))
        self.db.save_price_snapshot("Item | ShortKline (Factory New)", _make_platforms(yp_sell=106.0, yp_bid=103.0))

        res = signal_engine.analyze_market_snapshot(self.db)
        by_id = {w["id"]: w for w in res["watchlist"]}

        empty_item = by_id[id_empty]
        self.assertTrue(empty_item.get("data_insufficient"))
        self.assertEqual(empty_item["signal_tier"], "watch")
        self.assertEqual(empty_item["total_score"], 0.0)
        self.assertIsNone(empty_item["levels"]["buy_low"])
        self.assertIsNone(empty_item["levels"]["t1_price"])
        self.assertEqual(empty_item["backtest_t7"]["trades_count"], 0)
        self.assertFalse(empty_item["prob_cone"]["available"])

        short_item = by_id[id_short]
        self.assertFalse(short_item["prob_cone"]["available"])
        self.assertEqual(short_item["backtest_t7"]["trades_count"], 0)

    def test_analyze_single_item_daily_basis_granularity_fallback_and_cs_consistency(self) -> None:
        c1 = [100.0 + i * 0.3 for i in range(70)]
        c2 = [200.0 + (i % 7) * 1.5 for i in range(70)]
        c3 = [150.0 - i * 0.2 for i in range(70)]
        id1 = self._seed_single_watch_item(
            mhn="Item | Alpha (Factory New)",
            label="标的甲",
            closes=c1,
            platforms=_make_platforms(yp_sell=c1[-1], yp_bid=c1[-1] * 0.985),
        )
        id2 = self.db.upsert_watchlist_item(pool="watch", group_name="测试分组", label_cn="标的乙", market_hash_name="Item | Beta (Factory New)")
        self.db.save_kline("Item | Beta (Factory New)", "YOUPIN", "day", _make_daily_points(c2))
        self.db.save_price_snapshot("Item | Beta (Factory New)", _make_platforms(yp_sell=c2[-1], yp_bid=c2[-1] * 0.97))

        id3 = self.db.upsert_watchlist_item(pool="watch", group_name="测试分组", label_cn="标的丙", market_hash_name="Item | Gamma (Factory New)")
        self.db.save_kline("Item | Gamma (Factory New)", "YOUPIN", "day", _make_daily_points(c3))
        self.db.save_price_snapshot("Item | Gamma (Factory New)", _make_platforms(yp_sell=c3[-1], yp_bid=c3[-1] * 0.96))

        # 为标的甲额外存入 BUFF 时 K
        hour_pts = _make_daily_points([120.0 + i * 0.1 for i in range(30)], start_ts=1798000000)
        self.db.save_kline("Item | Alpha (Factory New)", "BUFF", "hour", hour_pts)

        full = signal_engine.analyze_market_snapshot(self.db, horizon="swing", fee_rate=0.02)
        full_by_id = {w["id"]: w for w in full["watchlist"]}

        single_day = signal_engine.analyze_single_item(self.db, id1, horizon="swing", fee_rate=0.02, granularity="day", platform="YOUPIN")
        self.assertEqual(single_day["total_score"], full_by_id[id1]["total_score"])
        self.assertEqual(single_day["pk_rank"], full_by_id[id1]["pk_rank"])
        self.assertEqual(single_day["factors"]["final_scores"], full_by_id[id1]["factors"]["final_scores"])
        self.assertEqual(single_day["factors"]["qlib_composite"], full_by_id[id1]["factors"]["qlib_composite"])

        # 切换为 week（无缓存，应回退到 day）—— 评分、点位与截面分必须仍按日 K 基准保持完全一致
        single_week = signal_engine.analyze_single_item(self.db, id1, horizon="swing", fee_rate=0.02, granularity="week", platform="YOUPIN")
        self.assertEqual(single_week["total_score"], single_day["total_score"])
        self.assertEqual(single_week["levels"], single_day["levels"])
        self.assertEqual(single_week["data_source"]["chart_granularity"], "day")

        # 切换为 BUFF hour（有缓存）—— 展示图表为 BUFF hour，但评分与点位仍严格按 YOUPIN day 计算
        single_hour = signal_engine.analyze_single_item(self.db, id1, horizon="swing", fee_rate=0.02, granularity="hour", platform="BUFF")
        self.assertEqual(single_hour["total_score"], single_day["total_score"])
        self.assertEqual(single_hour["levels"], single_day["levels"])
        self.assertEqual(single_hour["data_source"]["chart_granularity"], "hour")
        self.assertEqual(single_hour["data_source"]["chart_platform"], "BUFF")
        self.assertEqual(len(single_hour["kline"]), 30)

        # 不存在的 item_id
        self.assertIsNone(signal_engine.analyze_single_item(self.db, 999999))

        # 报告渲染不含密钥
        report = signal_engine.render_signal_report_md(full)
        self.assertIn("标的甲", report)
        self.assertNotIn("STEAMDT_API_KEY=", report)

    def test_holding_t7_state_machine_and_incomplete_degradation(self) -> None:
        bi, bk = _make_broad_payload([720 + i * 1.5 for i in range(25)])
        self.db.save_broad("index", bi)
        self.db.save_broad("kline_day", bk)

        base_ts = 1798000000
        closes = [100.0 + (i % 4) * 0.5 for i in range(70)]

        def _add_holding(mhn: str, label: str, cost: Optional[float], purchased_at: Optional[int], qty: int, sell_price: float) -> int:
            hid = self.db.upsert_watchlist_item(
                pool="holding",
                group_name="持仓测试",
                label_cn=label,
                market_hash_name=mhn,
                cost_price=cost,
                purchased_at=purchased_at,
                quantity=qty,
            )
            self.db.save_kline(mhn, "YOUPIN", "day", _make_daily_points(closes))
            self.db.save_price_snapshot(mhn, _make_platforms(yp_sell=sell_price, yp_bid=sell_price * 0.98))
            return hid

        id_locked = _add_holding("Hold | Locked (Factory New)", "锁定中", 100.0, base_ts - 2 * 86400, 2, 105.0)
        id_unlocked = _add_holding("Hold | Unlocked (Factory New)", "已解锁持有", 100.0, base_ts - 10 * 86400, 1, 103.0)
        id_tp1 = _add_holding("Hold | TP1 (Factory New)", "触及T1", 100.0, base_ts - 10 * 86400, 1, 118.0)
        id_tp2 = _add_holding("Hold | TP2 (Factory New)", "触及T2", 100.0, base_ts - 10 * 86400, 1, 145.0)
        id_stop = _add_holding("Hold | Stop (Factory New)", "触发止损", 100.0, base_ts - 10 * 86400, 1, 75.0)
        id_inc = _add_holding("Hold | Incomplete (Factory New)", "数据残缺", None, None, 1, 100.0)

        res = signal_engine.analyze_market_snapshot(
            self.db, horizon="swing", fee_rate=0.02, now_ts=base_ts, t7_rule="exact_168h"
        )
        by_id = {h["id"]: h for h in res["holdings"]}

        locked = by_id[id_locked]
        self.assertEqual(locked["holding_state"], "locked_hold")
        self.assertTrue(locked["is_locked"])
        self.assertEqual(locked["t7_rule"], "exact_168h")
        self.assertEqual(locked["lock_remaining_seconds"], 5 * 86400)
        self.assertEqual(locked["lock_remaining_days"], 5.0)
        self.assertEqual(locked["breakeven_price"], round(100.0 / 0.98, 2))
        self.assertAlmostEqual(locked["net_proceeds_unit"], round(105.0 * 0.98, 2), places=2)
        self.assertAlmostEqual(locked["net_pnl_unit"], round(105.0 * 0.98 - 100.0, 2), places=2)
        self.assertAlmostEqual(locked["net_pnl_total"], round((105.0 * 0.98 - 100.0) * 2, 2), places=2)

        self.assertEqual(by_id[id_unlocked]["holding_state"], "unlocked_hold")
        self.assertFalse(by_id[id_unlocked]["is_locked"])
        self.assertEqual(by_id[id_unlocked]["lock_remaining_seconds"], 0)

        self.assertEqual(by_id[id_tp1]["holding_state"], "take_profit_t1")
        self.assertEqual(by_id[id_tp2]["holding_state"], "take_profit_t2")
        self.assertEqual(by_id[id_stop]["holding_state"], "stop_triggered")

        # 补充默认 steam_midnight 规则断言：解锁时间落在买日+7天后太平洋午夜（UTC+8 为第8天 15:00 或 16:00）
        res_default = signal_engine.analyze_market_snapshot(
            self.db, horizon="swing", fee_rate=0.02, now_ts=base_ts
        )
        by_id_default = {h["id"]: h for h in res_default["holdings"]}
        locked_default = by_id_default[id_locked]
        self.assertEqual(locked_default["t7_rule"], "steam_midnight")
        self.assertEqual(
            locked_default["unlock_ts"],
            signal_engine.compute_t7_unlock_ts(base_ts - 2 * 86400, t7_rule="steam_midnight"),
        )
        from datetime import datetime
        unlock_cn = datetime.fromtimestamp(locked_default["unlock_ts"], tz=signal_engine.TZ_CN)
        self.assertIn(unlock_cn.hour, (15, 16))
        self.assertEqual(unlock_cn.minute, 0)
        self.assertGreater(locked_default["unlock_ts"], (base_ts - 2 * 86400) + 7 * 86400)

        inc = by_id[id_inc]
        self.assertEqual(inc["holding_state"], "data_incomplete")
        self.assertFalse(inc["is_locked"])
        self.assertIsNone(inc["breakeven_price"])
        self.assertIsNone(inc["net_pnl_unit"])
        self.assertIsNone(inc["net_pnl_total"])
        self.assertIsNone(inc["net_pnl_pct"])
        self.assertEqual(inc["holding_action_label"], "持仓数据待补全")
        self.assertEqual(inc["suggested_sell_qty"], 0)

    def test_holding_sell_qty_overheat_trim_and_trailing_ma5_alerts(self) -> None:
        base_ts = 1798000000
        unlocked_ts = base_ts - 10 * 86400
        levels = {"t1_price": 115.0, "t2_price": 135.0, "stop_loss": 90.0}

        # 1) T1 减半精确件数：1/2/3/4 件
        for qty, exp_sell, exp_keep in [(1, 1, 0), (2, 1, 1), (3, 2, 1), (4, 2, 2)]:
            st = signal_engine.compute_holding_state(
                {"cost_price": 100.0, "purchased_at": unlocked_ts, "quantity": qty},
                current_price=118.0,
                levels=levels,
                fee_rate=0.02,
                now_ts=base_ts,
            )
            self.assertEqual(st["holding_state"], "take_profit_t1")
            self.assertEqual(st["suggested_sell_qty"], exp_sell)
            self.assertEqual(st["suggested_keep_qty"], exp_keep)

        # 2) RSI > 73 + MACD 红柱缩短触发高位减仓（未触及 T1=115，现价 108 浮盈约 +5.8%）
        st_overheat = signal_engine.compute_holding_state(
            {"cost_price": 100.0, "purchased_at": unlocked_ts, "quantity": 3},
            current_price=108.0,
            levels=levels,
            fee_rate=0.02,
            now_ts=base_ts,
            ma5=106.0,
            rsi14=76.5,
            macd_hist_series=[0.8, 2.5, 1.4],
        )
        self.assertEqual(st_overheat["holding_state"], "overheat_trim")
        self.assertEqual(st_overheat["suggested_sell_qty"], 1)
        self.assertEqual(st_overheat["suggested_keep_qty"], 2)
        self.assertIn("76.5", st_overheat["sell_plan_summary"])

        # 3) 现价跌破 MA5 移动止盈（MA5=112 > 保本 102.04，现价 109 < MA5，仍浮盈 >=5%）
        st_ma5 = signal_engine.compute_holding_state(
            {"cost_price": 100.0, "purchased_at": unlocked_ts, "quantity": 3},
            current_price=109.0,
            levels=levels,
            fee_rate=0.02,
            now_ts=base_ts,
            ma5=112.0,
            rsi14=58.0,
            macd_hist_series=[-0.2, -0.5],
        )
        self.assertEqual(st_ma5["holding_state"], "trailing_stop_ma5")
        self.assertEqual(st_ma5["suggested_sell_qty"], 3)
        self.assertEqual(st_ma5["suggested_keep_qty"], 0)
        self.assertIn("MA5", st_ma5["sell_plan_summary"])

        # 4) AlertManager 对 overheat_trim 与 trailing_stop_ma5 均可触发拆分后的告警并附带件数推送
        self.db.update_settings({"webhook_url": "sct://SCT_DUMMY_HOLDING"})
        fake_analysis = {
            "settings": {"webhook_url": "sct://SCT_DUMMY_HOLDING"},
            "watchlist": [],
            "holdings": [
                {
                    "id": 101,
                    "label_cn": "测试过热件",
                    "current_price": 108.0,
                    "holding": st_overheat,
                },
                {
                    "id": 102,
                    "label_cn": "测试破MA5件",
                    "current_price": 109.0,
                    "holding": st_ma5,
                },
            ],
        }
        mgr = AlertManager(self.db)
        with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text='{"code":0,"message":""}')) as pm:
            created = mgr.evaluate_alerts(fake_analysis, now_ts=base_ts)
            hp_alerts = [
                a for a in created if a["alert_type"] in {"holding_overheat_trim", "holding_trailing_ma5"}
            ]
            self.assertEqual(len(hp_alerts), 2)
            self.assertEqual(
                {a["alert_type"] for a in hp_alerts},
                {"holding_overheat_trim", "holding_trailing_ma5"},
            )
            titles = " | ".join(a["title"] for a in hp_alerts)
            self.assertIn("卖1/留2件", titles)
            self.assertIn("卖3/留0件", titles)
            self.assertGreaterEqual(pm.call_count, 2)

    def test_alert_manager_triggers_dedup_and_webhook_resilience(self) -> None:
        bi, bk = _make_broad_payload([720 + i for i in range(25)])
        self.db.save_broad("index", bi)
        self.db.save_broad("kline_day", bk)
        self.db.update_settings({"webhook_url": "https://example.invalid/webhook"})

        now_ts = 1798000000
        closes = [100.0 + (i % 3) for i in range(70)]

        # 观察池低吸触发 & 高抛触发
        w_low = self.db.upsert_watchlist_item(
            pool="watch", group_name="监控", label_cn="低吸触发", market_hash_name="Alert | Low (Factory New)", alert_low=100.0
        )
        self.db.save_kline("Alert | Low (Factory New)", "YOUPIN", "day", _make_daily_points(closes))
        self.db.save_price_snapshot("Alert | Low (Factory New)", _make_platforms(yp_sell=95.0, yp_bid=93.0))

        w_high = self.db.upsert_watchlist_item(
            pool="watch", group_name="监控", label_cn="高抛触发", market_hash_name="Alert | High (Factory New)", alert_high=110.0
        )
        self.db.save_kline("Alert | High (Factory New)", "YOUPIN", "day", _make_daily_points(closes))
        self.db.save_price_snapshot("Alert | High (Factory New)", _make_platforms(yp_sell=115.0, yp_bid=112.0))

        # 持仓池 T+7 解锁 & 止盈触发
        self.db.upsert_watchlist_item(
            pool="holding",
            group_name="持仓",
            label_cn="解锁止盈",
            market_hash_name="Alert | HoldTP (Factory New)",
            cost_price=100.0,
            purchased_at=now_ts - 8 * 86400,
            quantity=1,
        )
        self.db.save_kline("Alert | HoldTP (Factory New)", "YOUPIN", "day", _make_daily_points(closes))
        self.db.save_price_snapshot("Alert | HoldTP (Factory New)", _make_platforms(yp_sell=125.0, yp_bid=122.0))

        analysis = signal_engine.analyze_market_snapshot(self.db, now_ts=now_ts)
        mgr = AlertManager(self.db)

        # send_webhook 抛超时异常也不得阻塞主流程
        with mock.patch("time.time", return_value=now_ts), mock.patch("time.sleep"), mock.patch(
            "requests.post", side_effect=requests.Timeout("timeout")
        ) as post_mock:
            created1 = mgr.evaluate_alerts(analysis, now_ts=now_ts)
            self.assertGreaterEqual(len(created1), 4)
            types1 = {a["alert_type"] for a in created1}
            self.assertIn("price_below_low", types1)
            self.assertIn("price_above_high", types1)
            self.assertIn("t7_unlocked", types1)
            self.assertIn("holding_t2", types1)
            first_calls = post_mock.call_count
            self.assertGreaterEqual(first_calls, 4)

        # 6 小时内再次扫描必须去重，不新增、不重复推 webhook
        with mock.patch("time.time", return_value=now_ts + 3600), mock.patch("requests.post") as post_mock2:
            created2 = mgr.evaluate_alerts(analysis, now_ts=now_ts + 3600)
            self.assertEqual(len(created2), 0)
            self.assertEqual(post_mock2.call_count, 0)

        # 超过 6 小时后允许再次生成非永久性提醒；t7_unlocked 按 purchased_at 永久单次去重，故返回 >= 3 类（不含重复 t7_unlocked）
        with mock.patch("time.time", return_value=now_ts + 6 * 3600 + 60), mock.patch("time.sleep"), mock.patch(
            "requests.post", side_effect=requests.Timeout("timeout")
        ) as post_mock3:
            created3 = mgr.evaluate_alerts(analysis, now_ts=now_ts + 6 * 3600 + 60)
            types3 = {a["alert_type"] for a in created3}
            self.assertGreaterEqual(len(created3), 3)
            self.assertNotIn("t7_unlocked", types3)
            self.assertIn("price_below_low", types3)
            self.assertIn("price_above_high", types3)
            self.assertIn("holding_t2", types3)
            self.assertGreaterEqual(post_mock3.call_count, 3)

        # send_webhook 校验非法 URL 直接返回 False
        self.assertFalse(mgr.send_webhook("ftp://bad.example.com", {"title": "t", "detail": "d"}))
        summary = mgr.get_alerts_summary()
        self.assertGreater(summary["unread_count"], 0)

    def test_md_cell_and_render_signal_report_md_table_alignment(self) -> None:
        self.assertEqual(signal_engine._md_cell(None), "-")
        self.assertEqual(signal_engine._md_cell("   \r\n "), "-")
        self.assertEqual(signal_engine._md_cell("AK-47 | 绿色层压板"), r"AK-47 \| 绿色层压板")
        # 幂等：已有 \| 不二次转义
        self.assertEqual(signal_engine._md_cell(r"AK-47 \| 绿色层压板"), r"AK-47 \| 绿色层压板")
        # 偶反斜杠边界：\\| 的 | 仍未转义，应补为 \\\|；奇反斜杠 \\\| 保持不变
        self.assertEqual(signal_engine._md_cell(r"a\\|b"), r"a\\\|b")
        self.assertEqual(signal_engine._md_cell(r"a\\\|b"), r"a\\\|b")
        # 换行符转空格避免破坏行结构
        self.assertEqual(signal_engine._md_cell("row1\r\nrow2 | x"), r"row1  row2 \| x")

        closes = [100.0 + i * 0.35 for i in range(70)]
        self._seed_single_watch_item(
            mhn="AK-47 | Green Laminate (Factory New)",
            label="AK-47 | 绿色层压板 (崭新出厂)",
            closes=closes,
            platforms=_make_platforms(yp_sell=closes[-1], yp_bid=closes[-1] * 0.98),
        )
        # 再写入一条含 | 的持仓条目，覆盖持仓池表转义与列对齐
        self.db.upsert_watchlist_item(
            pool="holding",
            group_name="持仓组",
            label_cn="AWP | 二西莫夫 | 战损测试 (久经沙场)",
            market_hash_name="AWP | Asiimov (Field-Tested)",
            cost_price=200.0,
            purchased_at=1798000000 - 3 * 86400,
            quantity=2,
        )
        self.db.save_kline("AWP | Asiimov (Field-Tested)", "YOUPIN", "day", _make_daily_points(closes))
        self.db.save_price_snapshot("AWP | Asiimov (Field-Tested)", _make_platforms(yp_sell=210.0, yp_bid=205.0))

        analysis = signal_engine.analyze_market_snapshot(self.db, horizon="swing", fee_rate=0.02, now_ts=1798000000)
        report = signal_engine.render_signal_report_md(analysis)

        self.assertIn(r"AK-47 \| 绿色层压板 (崭新出厂)", report)
        self.assertIn(r"AWP \| 二西莫夫 \| 战损测试 (久经沙场)", report)
        self.assertNotIn("| #1 | AK-47 | 绿色层压板", report)

        tables = _extract_markdown_tables(report)
        self.assertEqual(len(tables), 3)
        expected_pipes = [4, 16, 10]  # 3列大盘表=4，15列观察池PK表=16，9列持仓池表=10
        for tbl_idx, (table_lines, exp_cnt) in enumerate(zip(tables, expected_pipes)):
            self.assertGreaterEqual(len(table_lines), 3)
            header_cnt = _count_unescaped_pipes(table_lines[0])
            self.assertEqual(header_cnt, exp_cnt, f"表格 {tbl_idx} 表头未转义 | 计数异常")
            for row_idx, row in enumerate(table_lines):
                self.assertEqual(
                    _count_unescaped_pipes(row),
                    header_cnt,
                    f"表格 {tbl_idx} 第 {row_idx} 行列数错位: {row}",
                )

    def test_bull_case_alpha_copy_exact_and_no_negative_zero(self) -> None:
        base_ma = {"latest": {"bias_ma20_pct": 1.2}, "alignment": "多头排列"}
        base_macd = {"latest": {"cross_state": "金叉运行", "hist": 0.45}}
        base_boll = {"latest": {"bandwidth_pct": 8.5, "pct_b": 55.0}}
        base_snap = {"youpin_sell_cnt": 200, "youpin_bid_cnt": 40, "youpin_spread_pct": 1.8, "total_cn_sell_cnt": 400}
        base_levels = {
            "buy_low": 98.0,
            "buy_high": 100.0,
            "t1_price": 112.0,
            "t1_net_pct": 10.0,
            "net_rr_ratio": 2.1,
            "stop_loss": 92.0,
            "stop_loss_net_pct": -7.5,
            "fee_rate": 0.02,
            "spot_breakeven_price": 102.04,
        }
        base_cone = {"available": False}
        base_bt = {"trades_count": 0}
        base_veto = {"warnings": [], "verdict": "通过"}

        cases = [
            ("positive", 5.90, 0.0, "跑赢大盘 +5.9%"),
            ("exact_zero", 2.00, 2.00, "跑赢大盘 +0.0%"),
            ("tiny_negative_rounds_to_zero", 1.00, 1.04, "跑赢大盘 +0.0%"),
            ("negative", -1.35, 1.00, "弱于大盘 -2.4%"),
        ]
        for label, ret_7d, broad_7d, expected_substr in cases:
            with self.subTest(case=label):
                debate = signal_engine._build_debate(
                    current_price=100.0,
                    broad={"chg_7d_pct": broad_7d},
                    ma_info=base_ma,
                    macd_info=base_macd,
                    rsi_val=55.0,
                    boll_info=base_boll,
                    pivots={"ret_7d_pct": ret_7d, "ret_30d_pct": 4.0, "pos_1y_pct": 45.0, "s60": {"drawdown_pct": -2.0}},
                    market_snap=base_snap,
                    levels=base_levels,
                    prob_cone=base_cone,
                    backtest_t7=base_bt,
                    vs_note_pct=None,
                    risk_veto=base_veto,
                )
                bull_joined = "\n".join(debate["bull_case"])
                self.assertIn(expected_substr, bull_joined)
                self.assertNotIn("跑赢/弱于大盘", bull_joined)
                self.assertNotIn("-0.0%", bull_joined)

        # 端到端通过 analyze_market_snapshot + render_signal_report_md 验证一强一弱双标的报告文案
        broad_flat = [700.0] * 25
        outperform_closes = [100.0] * 60 + [100.0 + i * 1.2 for i in range(10)]
        underperform_closes = [120.0] * 60 + [120.0 - i * 1.2 for i in range(10)]
        self._seed_single_watch_item(
            mhn="AK-47 | Green Laminate (Factory New)",
            label="AK-47 | 绿色层压板 (崭新出厂)",
            closes=outperform_closes,
            platforms=_make_platforms(yp_sell=outperform_closes[-1], yp_bid=outperform_closes[-1] * 0.98),
            broad_closes=broad_flat,
        )
        self.db.upsert_watchlist_item(
            pool="watch",
            group_name="测试分组",
            label_cn="USP消音版 | 小绿怪 (崭新出厂)",
            market_hash_name="USP-S | Monster Mashup (Factory New)",
        )
        self.db.save_kline("USP-S | Monster Mashup (Factory New)", "YOUPIN", "day", _make_daily_points(underperform_closes))
        self.db.save_price_snapshot(
            "USP-S | Monster Mashup (Factory New)",
            _make_platforms(yp_sell=underperform_closes[-1], yp_bid=underperform_closes[-1] * 0.98),
        )
        full = signal_engine.analyze_market_snapshot(self.db)
        md = signal_engine.render_signal_report_md(full)
        self.assertIn("跑赢大盘 +", md)
        self.assertIn("弱于大盘 -", md)
        self.assertNotIn("跑赢/弱于大盘", md)
        self.assertNotIn("-0.0%", md)


if __name__ == "__main__":
    unittest.main()
