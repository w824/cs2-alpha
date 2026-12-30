"""SteamDT 开放平台 OpenAPI + 远程 MCP 双通道数据客户端（限速、线程隔离与三级刷新）。"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from dotenv import dotenv_values, set_key

from cs2_alpha.data.db import BASE_DIR, Database

logger = logging.getLogger(__name__)

OPENAPI_BASE = "https://open.steamdt.com"
REMOTE_MCP_URL = "https://mcp.steamdt.com/mcp"
ENV_PATH = BASE_DIR / ".env"
SEED_1228_PATH = BASE_DIR / "data" / "steamdt_1228_raw.json"
SEED_YOUPIN_BUNDLE_PATH = BASE_DIR / "data" / "steamdt_seed_youpin_bundle.json"

ALLOWED_ENV_SETTINGS = {"YOUPIN_FEE_RATE", "WEBHOOK_URL", "CS2_ALPHA_PORT"}

GRANULARITY_TO_TYPE = {"hour": 1, "day": 2, "week": 3}

# 单品与大盘单次接口的令牌桶最小间隔（秒）
SINGLE_CALL_MIN_INTERVAL_SEC = 1.05
BATCH_PRICE_COOLDOWN_SEC = 62.0
INCREMENTAL_KLINE_AVG_TTL_SEC = 6 * 3600
INCREMENTAL_BROAD_INDEX_TTL_SEC = 120

_RATE_LIMITED_PATHS = {
    "/open/cs2/v1/price/single",
    "/open/cs2/v1/price/avg",
    "/open/cs2/item/v1/kline",
    "/open/cs2/broad/v1/kline",
    "/open/cs2/broad/v1/index",
}

# 内置 11 款默认种子饰品中英词典，确保零外网/未同步 /base 时也能精确映射
BUILTIN_CATALOG: List[Dict[str, str]] = [
    {"name": "Tec-9 | 核子剧毒 (崭新出厂)", "marketHashName": "Tec-9 | Toxic (Factory New)"},
    {"name": "Tec-9 | 遥控 (崭新出厂)", "marketHashName": "Tec-9 | Remote Control (Factory New)"},
    {"name": "MAC-10 | 核子花园 (崭新出厂)", "marketHashName": "MAC-10 | Nuclear Garden (Factory New)"},
    {"name": "法玛斯 | 雅典娜之眼 (崭新出厂)", "marketHashName": "FAMAS | Eye of Athena (Factory New)"},
    {"name": "法玛斯 | 元素轮廓 (崭新出厂)", "marketHashName": "FAMAS | Valence (Factory New)"},
    {"name": "沙漠之鹰 | 轻轨 (崭新出厂)", "marketHashName": "Desert Eagle | Light Rail (Factory New)"},
    {"name": "格洛克18型 | 红色轮胎 (崭新出厂)", "marketHashName": "Glock-18 | Red Tire (Factory New)"},
    {"name": "AK-47 | 绿色层压板 (崭新出厂)", "marketHashName": "AK-47 | Green Laminate (Factory New)"},
    {"name": "USP消音版 | 小绿怪 (崭新出厂)", "marketHashName": "USP-S | Monster Mashup (Factory New)"},
    {"name": "M4A4 | 炼狱之火 (略有磨损)", "marketHashName": "M4A4 | Hellish (Minimal Wear)"},
    {"name": "M4A1消音版 | 简报 (崭新出厂)", "marketHashName": "M4A1-S | Briefing (Factory New)"},
]


class SteamDTQuotaError(RuntimeError):
    """触发接口配额上限。"""


class SteamDTAuthError(RuntimeError):
    """API Key 无效或未配置。"""


def _contains_quota_signal(text: str) -> bool:
    """判断错误/响应文本中是否包含配额上限或 429 限流信号。"""
    if not text:
        return False
    low = str(text).lower()
    keywords = ("429", "配额", "上限", "限流", "quota", "rate limit", "too many requests")
    return any(kw in low for kw in keywords)


def normalize_kline_points(raw_points: Any) -> List[Dict[str, Any]]:
    """
    统一清洗 SteamDT K 线序列。
    兼容两种格式：
    1) OpenAPI 数组格式：[timestamp, open, close, high, low]
    2) MCP 字典格式：{"timestamp": ..., "open": ..., "close": ..., "high": ..., "low": ...}
    强制按时间戳升序去重，并修正 high/low 包络关系；若有效解析率低于 50% 则发出字段漂移告警。
    """
    if not isinstance(raw_points, list):
        return []

    by_ts: Dict[int, Dict[str, float]] = {}
    valid_rows = 0
    for row in raw_points:
        try:
            if isinstance(row, dict):
                ts_raw = row.get("timestamp") or row.get("time") or row.get("t")
                o = float(row["open"])
                c = float(row["close"])
                h = float(row["high"])
                l = float(row["low"])
            elif isinstance(row, (list, tuple)) and len(row) >= 5:
                ts_raw = row[0]
                o = float(row[1])
                c = float(row[2])
                h = float(row[3])
                l = float(row[4])
            else:
                continue

            ts = int(float(ts_raw))
            if ts > 10**11:
                ts //= 1000
            if ts <= 0 or min(o, c, h, l) <= 0:
                continue

            valid_rows += 1
            h_fixed = max(h, o, c)
            l_fixed = min(l, o, c)
            by_ts[ts] = {
                "timestamp": ts,
                "open": round(o, 4),
                "close": round(c, 4),
                "high": round(h_fixed, 4),
                "low": round(l_fixed, 4),
            }
        except (KeyError, TypeError, ValueError):
            continue

    if len(raw_points) >= 3 and (valid_rows / len(raw_points)) < 0.5:
        logger.warning(
            "SteamDT K 线字段可能发生结构漂移：输入 %d 条，仅有效解析 %d 条（有效率 %.1f%%）",
            len(raw_points),
            valid_rows,
            valid_rows / len(raw_points) * 100.0,
        )

    return [by_ts[k] for k in sorted(by_ts.keys())]


def sanitize_platform_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """清洗单平台报价，识别并隔离 C5 等平台 biddingPrice > sellPrice 的异常脏数据。"""
    platform = str(entry.get("platform") or "").upper()
    sell_price = _to_float(entry.get("sellPrice"))
    sell_count = _to_int(entry.get("sellCount"))
    bid_price = _to_float(entry.get("biddingPrice"))
    bid_count = _to_int(entry.get("biddingCount"))
    update_time = _to_int(entry.get("updateTime"))

    bid_anomalous = False
    effective_bid = bid_price
    if bid_price is None or bid_price <= 0:
        effective_bid = None
    elif sell_price is not None and sell_price > 0 and bid_price > sell_price:
        bid_anomalous = True
        effective_bid = None

    spread_pct: Optional[float] = None
    if sell_price and sell_price > 0 and effective_bid and effective_bid > 0:
        spread_pct = round((sell_price - effective_bid) / sell_price * 100.0, 2)

    return {
        "platform": platform,
        "platformItemId": str(entry.get("platformItemId") or ""),
        "sellPrice": sell_price,
        "sellCount": sell_count,
        "biddingPrice": bid_price,
        "effectiveBidPrice": effective_bid,
        "biddingCount": bid_count,
        "bidAnomalous": bid_anomalous,
        "spreadPct": spread_pct,
        "updateTime": update_time,
    }


class SteamDTClient:
    """封装 SteamDT OpenAPI、远程 MCP 及本地 SQLite 缓存（线程隔离 Session 与限速控制）。"""

    def __init__(self, db: Database, env_path: Optional[Path] = None) -> None:
        self.db = db
        self.env_path = env_path or ENV_PATH
        self._local = threading.local()
        self._rate_lock = threading.Lock()
        self._batch_lock = threading.Lock()
        self._last_single_call_ts: float = 0.0
        self._last_batch_price_call: float = self._load_last_batch_price_call_ts()

    def _get_session(self) -> requests.Session:
        """获取当前线程专属的 requests.Session，避免多线程共享连接池竞争。"""
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._local.session = sess
        return sess

    @property
    def _session(self) -> requests.Session:
        """兼容历史测试对 client._session 的直接访问与 mock。"""
        return self._get_session()

    @_session.setter
    def _session(self, value: requests.Session) -> None:
        self._local.session = value

    def _load_last_batch_price_call_ts(self) -> float:
        try:
            raw = self.db.get_meta("last_batch_price_call_ts", "0")
            val = float(raw or 0.0)
            return val if val >= 0.0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _save_last_batch_price_call_ts(self, ts: float) -> None:
        self._last_batch_price_call = ts
        try:
            self.db.set_meta("last_batch_price_call_ts", f"{ts:.3f}")
        except Exception:
            pass

    def _acquire_rate_limit(self, path: str) -> None:
        """对单品及 K 线请求执行 >= 1.05s 间隔令牌桶限速。"""
        if path not in _RATE_LIMITED_PATHS:
            return
        with self._rate_lock:
            now = time.monotonic()
            if self._last_single_call_ts > 0.0:
                elapsed = now - self._last_single_call_ts
                if elapsed < SINGLE_CALL_MIN_INTERVAL_SEC:
                    time.sleep(SINGLE_CALL_MIN_INTERVAL_SEC - elapsed)
            self._last_single_call_ts = time.monotonic()

    def get_api_key(self) -> str:
        env_key = os.getenv("STEAMDT_API_KEY", "").strip()
        if env_key:
            return env_key
        if self.env_path.exists():
            vals = dotenv_values(self.env_path)
            val = str(vals.get("STEAMDT_API_KEY") or "").strip()
            if val:
                return val
        return ""

    def has_api_key(self) -> bool:
        return bool(self.get_api_key())

    def masked_api_key(self) -> str:
        k = self.get_api_key()
        if not k:
            return ""
        if len(k) <= 8:
            return "*" * len(k)
        return f"{k[:4]}****{k[-4:]}"

    def _ensure_env_file(self) -> None:
        if not self.env_path.exists():
            self.env_path.parent.mkdir(parents=True, exist_ok=True)
            example = BASE_DIR / ".env.example"
            content = ""
            if example.exists():
                try:
                    content = example.read_text(encoding="utf-8")
                except OSError:
                    content = ""
            self.env_path.write_text(content, encoding="utf-8")

    def save_api_key_to_env(self, api_key: str) -> str:
        clean = api_key.strip()
        self._ensure_env_file()
        set_key(str(self.env_path), "STEAMDT_API_KEY", clean)
        os.environ["STEAMDT_API_KEY"] = clean
        return self.masked_api_key()

    def save_env_settings(self, updates: Dict[str, Any]) -> None:
        """安全写入 .env 中的 YOUPIN_FEE_RATE / WEBHOOK_URL / CS2_ALPHA_PORT 配置。"""
        if not updates:
            return
        self._ensure_env_file()
        for k, v in updates.items():
            if k not in ALLOWED_ENV_SETTINGS or v is None:
                continue
            clean = str(v).strip()
            set_key(str(self.env_path), k, clean)
            os.environ[k] = clean

    def _headers(self) -> Dict[str, str]:
        key = self.get_api_key()
        if not key:
            raise SteamDTAuthError("未配置 STEAMDT_API_KEY，请在本地 .env 或看板设置中填写。")
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _log_quota_call(
        self,
        endpoint: str,
        *,
        method: str,
        start_mono: float,
        status_code: Optional[int] = None,
        quota_cost: int = 1,
        is_error: bool = False,
        is_quota_error: bool = False,
        error_msg: str = "",
    ) -> None:
        """安全记录接口配额日志（自动屏蔽密钥且绝不抛异常影响主流程）。"""
        try:
            latency_ms = int(round((time.perf_counter() - start_mono) * 1000.0))
            clean_msg = str(error_msg or "")
            key = self.get_api_key()
            if key and key in clean_msg:
                clean_msg = clean_msg.replace(key, "***")
            self.db.record_api_quota_call(
                endpoint=endpoint,
                method=method,
                status_code=status_code,
                latency_ms=latency_ms,
                quota_cost=quota_cost,
                is_error=is_error,
                is_quota_error=is_quota_error,
                error_msg=clean_msg,
            )
        except Exception:
            pass

    def get_batch_cooldown_remaining_sec(self) -> float:
        """返回距离 /price/batch 1 分钟限流窗口结束的剩余冷却秒数。"""
        last_ts = max(self._last_batch_price_call, self._load_last_batch_price_call_ts())
        if last_ts <= 0.0:
            return 0.0
        rem = BATCH_PRICE_COOLDOWN_SEC - (time.time() - last_ts)
        return round(max(0.0, rem), 1)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: int = 20,
    ) -> Any:
        url = f"{OPENAPI_BASE}{path}"
        headers = self._headers()

        retry_proxies: Optional[Dict[str, Any]] = None
        for attempt in range(2):
            self._acquire_rate_limit(path)
            start_mono = time.perf_counter()
            req_kwargs: Dict[str, Any] = {
                "headers": headers,
                "params": params,
                "json": json_body,
                "timeout": timeout,
            }
            if retry_proxies is not None:
                req_kwargs["proxies"] = retry_proxies
            try:
                resp = self._get_session().request(method, url, **req_kwargs)
            except (requests.ConnectionError, requests.Timeout, ConnectionResetError) as exc:
                # 本地网络连接/TLS/超时异常未真正抵达 SteamDT 业务层，quota_cost 记为 0 避免虚增配额消耗
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=None,
                    quota_cost=0,
                    is_error=True,
                    is_quota_error=False,
                    error_msg=str(exc),
                )
                if attempt == 0:
                    # 首次连接/SSL 失败时智能尝试切换通道（无系统代理但配了 proxy_url 则尝试代理；有系统代理则尝试直连）
                    try:
                        import urllib.request

                        sys_proxies = urllib.request.getproxies()
                        db_proxy = str(self.db.get_meta("proxy_url", "") or "").strip()
                        if not sys_proxies and db_proxy and db_proxy.lower() != "none" and "://" in db_proxy:
                            retry_proxies = {"http": db_proxy, "https": db_proxy}
                        elif sys_proxies:
                            retry_proxies = {"http": None, "https": None}
                    except Exception:
                        retry_proxies = None
                    logger.warning("SteamDT 接口 %s 连接异常，0.8s 后执行单次退避重试: %s", path, exc)
                    time.sleep(0.8)
                    continue
                raise

            status = int(getattr(resp, "status_code", 0) or 0)
            raw_text = resp.text if isinstance(getattr(resp, "text", None), str) else ""

            if status == 429:
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=status,
                    quota_cost=1,
                    is_error=True,
                    is_quota_error=True,
                    error_msg="HTTP 429 限流",
                )
                raise SteamDTQuotaError(f"接口 {path} 触发 HTTP 429 限流")

            if status in (401, 403):
                is_q = _contains_quota_signal(raw_text)
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=status,
                    quota_cost=1,
                    is_error=True,
                    is_quota_error=is_q,
                    error_msg=f"HTTP {status}",
                )
                if is_q:
                    raise SteamDTQuotaError(f"接口 {path} 触发配额/限流 ({status})")
                raise SteamDTAuthError(f"SteamDT 接口 {path} 鉴权失败 (HTTP {status})")

            if 500 <= status < 600:
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=status,
                    quota_cost=1,
                    is_error=True,
                    is_quota_error=False,
                    error_msg=f"HTTP {status}",
                )
                if attempt == 0:
                    logger.warning("SteamDT 接口 %s 返回 HTTP %d，0.8s 后执行单次退避重试", path, status)
                    time.sleep(0.8)
                    continue
                resp.raise_for_status()

            if 400 <= status < 500:
                is_q = _contains_quota_signal(raw_text)
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=status,
                    quota_cost=1,
                    is_error=True,
                    is_quota_error=is_q,
                    error_msg=f"HTTP {status}",
                )
                if is_q:
                    raise SteamDTQuotaError(f"接口 {path} 触发限流/配额 ({status})")
                resp.raise_for_status()

            resp.raise_for_status()

            stripped = raw_text.lstrip()
            if stripped and (stripped[:1] == "<" or "<html" in stripped[:200].lower()):
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=status,
                    quota_cost=1,
                    is_error=True,
                    is_quota_error=False,
                    error_msg="HTML 响应而非 JSON",
                )
                raise RuntimeError(f"SteamDT 接口 {path} 返回了 HTML 页面而非 JSON 数据")

            try:
                payload = resp.json()
            except ValueError as exc:
                snippet = stripped[:120]
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=status,
                    quota_cost=1,
                    is_error=True,
                    is_quota_error=False,
                    error_msg=f"JSON 解析失败: {snippet}",
                )
                raise RuntimeError(f"SteamDT 接口 {path} 返回非 JSON 响应: {snippet or exc}") from exc

            if not isinstance(payload, dict):
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=status,
                    quota_cost=1,
                    is_error=True,
                    is_quota_error=False,
                    error_msg="JSON 非对象",
                )
                raise RuntimeError(f"SteamDT 接口 {path} 返回 JSON 结构异常（非对象）")

            if not payload.get("success", False):
                err_msg = str(payload.get("errorMsg") or "")
                err_code = payload.get("errorCode")
                is_q = err_code == 429 or _contains_quota_signal(err_msg)
                self._log_quota_call(
                    path,
                    method=method,
                    start_mono=start_mono,
                    status_code=status,
                    quota_cost=1,
                    is_error=True,
                    is_quota_error=is_q,
                    error_msg=err_msg or f"errorCode={err_code}",
                )
                if err_code in (4001, 401, 403) or "凭证" in err_msg or "app-Key" in err_msg:
                    raise SteamDTAuthError(err_msg or "SteamDT API_KEY 鉴权失败")
                if is_q:
                    raise SteamDTQuotaError(err_msg or f"接口 {path} 达到配额上限")
                raise RuntimeError(f"SteamDT OpenAPI 错误 ({err_code}): {err_msg}")

            self._log_quota_call(
                path,
                method=method,
                start_mono=start_mono,
                status_code=status,
                quota_cost=1,
                is_error=False,
                is_quota_error=False,
                error_msg="",
            )
            return payload.get("data")

        raise RuntimeError(f"SteamDT 接口 {path} 请求失败")

    # ---------- OpenAPI 拉取（带缓存与限流保护） ----------
    def sync_base_catalog_if_allowed(self, force: bool = False) -> Dict[str, Any]:
        """每日限 1 次的全量词典同步；24 小时内自动跳过。"""
        last_sync = int(self.db.get_meta("base_catalog_synced_at", "0") or 0)
        now = int(time.time())
        if not force and last_sync > 0 and (now - last_sync) < 86400:
            return {"synced": False, "reason": "24h_cached", "count": self.db.get_catalog_count()}

        data = self._request_json("GET", "/open/cs2/v1/base", timeout=45)
        if isinstance(data, list) and data:
            cnt = self.db.upsert_catalog_items(data)
            self.db.set_meta("base_catalog_synced_at", str(now))
            return {"synced": True, "count": cnt}
        return {"synced": False, "reason": "empty_response", "count": self.db.get_catalog_count()}

    def fetch_broad_index(
        self,
        ttl_seconds: int = 120,
        raise_on_quota: bool = False,
        raise_on_network_error: bool = False,
    ) -> Dict[str, Any]:
        cached = self.db.get_broad("index")
        now = int(time.time())
        if cached and (now - int(cached.get("_fetched_at", 0))) < ttl_seconds:
            return cached
        if not self.has_api_key():
            if cached:
                return cached
            raise SteamDTAuthError("未配置 STEAMDT_API_KEY 且本地无大盘缓存")
        try:
            data = self._request_json("GET", "/open/cs2/broad/v1/index")
            if isinstance(data, dict):
                self.db.save_broad("index", data, fetched_at=now)
                data["_fetched_at"] = now
                return data
        except SteamDTQuotaError:
            if raise_on_quota or not cached:
                raise
            return cached
        except (requests.RequestException, ConnectionResetError):
            if raise_on_network_error or not cached:
                raise
            return cached
        return cached or {}

    def fetch_broad_kline(
        self,
        granularity: str = "day",
        ttl_seconds: int = 600,
        raise_on_quota: bool = False,
        raise_on_network_error: bool = False,
    ) -> Dict[str, Any]:
        key = f"kline_{granularity}"
        cached = self.db.get_broad(key)
        now = int(time.time())
        if cached and (now - int(cached.get("_fetched_at", 0))) < ttl_seconds:
            return cached
        if not self.has_api_key():
            if cached:
                return cached
            raise SteamDTAuthError("未配置 STEAMDT_API_KEY 且本地无大盘 K 线缓存")
        try:
            k_type = GRANULARITY_TO_TYPE[granularity]
            raw = self._request_json("POST", "/open/cs2/broad/v1/kline", json_body={"type": k_type})
            points = normalize_kline_points(raw)
            payload = {"granularity": granularity, "points": points, "summary": _summarize_points(points)}
            self.db.save_broad(key, payload, fetched_at=now)
            payload["_fetched_at"] = now
            return payload
        except SteamDTQuotaError:
            if raise_on_quota or not cached:
                raise
            return cached
        except (requests.RequestException, ConnectionResetError):
            if raise_on_network_error or not cached:
                raise
            return cached

    def fetch_prices_for_items(self, market_hash_names: List[str]) -> Dict[str, List[Dict[str, Any]]]:
        """自动在 /price/single (60/min) 与 /price/batch (1/min，持久化冷却) 之间智能路由。"""
        unique_names = list(dict.fromkeys([m.strip() for m in market_hash_names if m and m.strip()]))
        if not unique_names:
            return {}
        results: Dict[str, List[Dict[str, Any]]] = {}

        with self._batch_lock:
            now = time.time()
            last_batch_ts = max(self._last_batch_price_call, self._load_last_batch_price_call_ts())
            use_batch = len(unique_names) > 5 and (now - last_batch_ts) >= BATCH_PRICE_COOLDOWN_SEC

            if use_batch:
                chunks = [unique_names[i : i + 100] for i in range(0, len(unique_names), 100)]
                prev_batch_ts = 0.0
                for idx, chunk in enumerate(chunks):
                    if idx > 0 and prev_batch_ts > 0.0:
                        elapsed = time.time() - prev_batch_ts
                        if elapsed < BATCH_PRICE_COOLDOWN_SEC:
                            wait_sec = BATCH_PRICE_COOLDOWN_SEC - elapsed
                            logger.warning(
                                "批量价格请求超过 100 款（共 %d 批），第 %d 批将限速等待 %.1fs",
                                len(chunks),
                                idx + 1,
                                wait_sec,
                            )
                            time.sleep(wait_sec)
                    call_ts = time.time()
                    self._save_last_batch_price_call_ts(call_ts)
                    prev_batch_ts = call_ts
                    data = self._request_json(
                        "POST", "/open/cs2/v1/price/batch", json_body={"marketHashNames": chunk}
                    )
                    if isinstance(data, list):
                        for row in data:
                            mhn = row.get("marketHashName")
                            plist = row.get("dataList") or []
                            if mhn:
                                results[mhn] = plist
                                self.db.save_price_snapshot(mhn, plist)
                return results

        for mhn in unique_names:
            data = self._request_json("GET", "/open/cs2/v1/price/single", params={"marketHashName": mhn})
            plist = data if isinstance(data, list) else []
            results[mhn] = plist
            self.db.save_price_snapshot(mhn, plist)
        return results

    def fetch_avg_price_7d(self, market_hash_name: str) -> Optional[Dict[str, Any]]:
        data = self._request_json("GET", "/open/cs2/v1/price/avg", params={"marketHashName": market_hash_name})
        if isinstance(data, dict):
            avg_payload = dict(data)
            avg_payload["_fetched_at"] = int(time.time())
            self.db.update_latest_avg_7d(market_hash_name, avg_payload)
            return avg_payload
        return None

    def fetch_item_kline(
        self,
        market_hash_name: str,
        granularity: str = "day",
        platform: str = "YOUPIN",
        special_style: str = "",
        ttl_seconds: int = 900,
        raise_on_quota: bool = False,
        raise_on_network_error: bool = False,
    ) -> Dict[str, Any]:
        plat = platform.upper()
        cached = self.db.get_kline(market_hash_name, platform=plat, granularity=granularity, special_style=special_style)
        now = int(time.time())
        if cached and cached["points"] and (now - cached["fetched_at"]) < ttl_seconds:
            return cached

        if not self.has_api_key():
            if cached:
                return cached
            raise SteamDTAuthError("未配置 STEAMDT_API_KEY 且本地无该饰品 K 线缓存")

        body: Dict[str, Any] = {
            "marketHashName": market_hash_name,
            "type": GRANULARITY_TO_TYPE[granularity],
            "platform": plat,
        }
        if special_style:
            body["specialStyle"] = special_style

        try:
            raw = self._request_json("POST", "/open/cs2/item/v1/kline", json_body=body)
            points = normalize_kline_points(raw)
            summary = _summarize_points(points)
            if points:
                self.db.save_kline(
                    market_hash_name,
                    platform=plat,
                    granularity=granularity,
                    points=points,
                    summary=summary,
                    special_style=special_style,
                    fetched_at=now,
                )
            return {
                "platform": plat,
                "granularity": granularity,
                "summary": summary,
                "points": points,
                "fetched_at": now,
            }
        except SteamDTQuotaError:
            if raise_on_quota or not cached:
                raise
            return cached
        except (requests.RequestException, ConnectionResetError):
            if raise_on_network_error or not cached:
                raise
            return cached

    def search_items_via_remote_mcp(self, query: str) -> List[Dict[str, str]]:
        """当本地词典未命中且有 API_KEY 时，调用 SteamDT 官方远程 MCP search_items 进行模糊检索。"""
        if not self.has_api_key() or not query.strip():
            return []
        headers = {
            "Authorization": f"Bearer {self.get_api_key()}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_items", "arguments": {"content": query.strip()}},
        }
        start_mono = time.perf_counter()
        try:
            resp = self._get_session().post(REMOTE_MCP_URL, headers=headers, json=rpc_payload, timeout=15)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code == 429:
                self._log_quota_call(
                    "mcp://search_items",
                    method="POST",
                    start_mono=start_mono,
                    status_code=status_code,
                    is_error=True,
                    is_quota_error=True,
                    error_msg="MCP 429",
                )
                raise SteamDTQuotaError("远程 MCP search_items 触发 HTTP 429 限流")
            if status_code >= 400 and _contains_quota_signal(getattr(resp, "text", "") or ""):
                self._log_quota_call(
                    "mcp://search_items",
                    method="POST",
                    start_mono=start_mono,
                    status_code=status_code,
                    is_error=True,
                    is_quota_error=True,
                    error_msg=f"MCP HTTP {status_code}",
                )
                raise SteamDTQuotaError(f"远程 MCP search_items 触发配额/限流 ({status_code})")
            resp.raise_for_status()
            text = (resp.text or "").strip()
            data_obj: Optional[Dict[str, Any]] = None
            if text.startswith("data:") or "\ndata:" in text:
                for line in text.splitlines():
                    if line.startswith("data:"):
                        candidate = line[5:].strip()
                        if candidate:
                            data_obj = json.loads(candidate)
            else:
                data_obj = resp.json()

            if not data_obj:
                self._log_quota_call(
                    "mcp://search_items",
                    method="POST",
                    start_mono=start_mono,
                    status_code=status_code,
                    is_error=False,
                )
                return []

            rpc_err = data_obj.get("error")
            if rpc_err is not None:
                err_str = json.dumps(rpc_err, ensure_ascii=False) if isinstance(rpc_err, (dict, list)) else str(rpc_err)
                err_code = rpc_err.get("code") if isinstance(rpc_err, dict) else None
                is_q_err = err_code == 429 or _contains_quota_signal(err_str)
                self._log_quota_call(
                    "mcp://search_items",
                    method="POST",
                    start_mono=start_mono,
                    status_code=status_code,
                    is_error=True,
                    is_quota_error=is_q_err,
                    error_msg=err_str,
                )
                if is_q_err:
                    raise SteamDTQuotaError(f"远程 MCP search_items 触发配额上限: {err_str}")
                return []

            result_obj = data_obj.get("result") or {}
            is_error = bool(result_obj.get("isError"))
            content_list = result_obj.get("content") or []
            parsed_items: List[Dict[str, str]] = []
            for block in content_list:
                txt = block.get("text")
                if not txt:
                    continue
                if is_error:
                    if _contains_quota_signal(str(txt)):
                        raise SteamDTQuotaError(f"远程 MCP search_items 返回配额错误: {txt}")
                    continue
                try:
                    obj = json.loads(txt)
                except ValueError:
                    if _contains_quota_signal(str(txt)):
                        raise SteamDTQuotaError(f"远程 MCP search_items 返回配额错误: {txt}")
                    continue
                if isinstance(obj, dict):
                    err_hint = str(obj.get("errorMsg") or obj.get("message") or obj.get("error") or "")
                    if (obj.get("success") is False or obj.get("error") or obj.get("errorCode") == 429) and (
                        obj.get("errorCode") == 429 or _contains_quota_signal(err_hint)
                    ):
                        raise SteamDTQuotaError(f"远程 MCP search_items 返回配额错误: {err_hint or obj}")
                items = obj if isinstance(obj, list) else (obj.get("items") or obj.get("data") or [])
                if not isinstance(items, list):
                    continue
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    mhn = str(it.get("marketHashName") or "").strip()
                    cn = str(it.get("name") or it.get("cnName") or "").strip()
                    if mhn:
                        parsed_items.append({"marketHashName": mhn, "name": cn})
            if parsed_items:
                self.db.upsert_catalog_items(parsed_items)
            self._log_quota_call("mcp://search_items", method="POST", start_mono=start_mono, status_code=status_code, is_error=False)
            return parsed_items
        except SteamDTQuotaError:
            raise
        except Exception as exc:
            self._log_quota_call("mcp://search_items", method="POST", start_mono=start_mono, is_error=True, error_msg=str(exc))
            return []

    def refresh_watchlist_items(
        self,
        item_ids: Optional[List[int]] = None,
        *,
        refresh_mode: str = "full",
        respect_priority: bool = True,
    ) -> Dict[str, Any]:
        """
        三级分级刷新与优先级省流引擎（遇配额上限立即中止后续全部请求并显式返回 quota_exceeded=True）：
        - prices_only: 仅刷新大盘指数与实时盘口（不请求单品 K 线与 7 日均价）；
        - incremental: 大盘指数(120s TTL) + 实时盘口 + 单品日K/7日均价按 6h TTL 智能跳过，达 80% 预算自动跳过低优组 K 线；
        - full: 强制全量刷新大盘、盘口、日K(ttl=0)与7日均价。
        """
        raw_mode = str(refresh_mode or "full").strip().lower()
        if raw_mode in ("prices", "prices_only"):
            mode = "prices_only"
        elif raw_mode == "incremental":
            mode = "incremental"
        else:
            mode = "full"

        errors: List[str] = []
        refreshed = 0
        skipped_kline = 0
        skipped_avg = 0
        priority_skipped_items = 0
        quota_exceeded = False
        network_error = False
        consecutive_net_errors = 0
        max_consecutive_net_errors = 2

        settings = self.db.get_settings()
        daily_budget = max(1, int(settings.get("daily_quota_budget") or 200))
        auto_downgrade = bool(settings.get("quota_auto_downgrade", True))
        priority_groups = {
            g.strip()
            for g in str(settings.get("refresh_priority_groups") or "").split(",")
            if g.strip()
        }
        quota_summary = self.db.get_quota_summary(days=1)
        today_cost = int(quota_summary.get("today_quota_cost") or 0)
        quota_downgraded = bool(
            respect_priority
            and mode == "incremental"
            and auto_downgrade
            and today_cost >= int(daily_budget * 0.8)
        )

        all_items = self.db.list_watchlist()
        if item_ids:
            id_set = set(item_ids)
            targets = [it for it in all_items if it["id"] in id_set]
        else:
            targets = all_items

        def _priority_tier(it: Dict[str, Any]) -> int:
            if it.get("pool") == "holding":
                return 1
            if str(it.get("group_name") or "").strip() in priority_groups:
                return 2
            return 3

        if respect_priority:
            targets = sorted(targets, key=lambda it: (_priority_tier(it), int(it["id"])))

        broad_index_ttl = INCREMENTAL_BROAD_INDEX_TTL_SEC if mode in ("prices_only", "incremental") else 0
        broad_kline_ttl = INCREMENTAL_KLINE_AVG_TTL_SEC if mode == "incremental" else 0

        try:
            self.fetch_broad_index(
                ttl_seconds=broad_index_ttl,
                raise_on_quota=True,
                raise_on_network_error=True,
            )
            consecutive_net_errors = 0
            if mode != "prices_only":
                self.fetch_broad_kline(
                    "day",
                    ttl_seconds=broad_kline_ttl,
                    raise_on_quota=True,
                    raise_on_network_error=True,
                )
                consecutive_net_errors = 0
        except SteamDTAuthError:
            raise
        except SteamDTQuotaError as exc:
            errors.append(str(exc))
            return {
                "refreshed": refreshed,
                "total_targets": len(targets),
                "errors": errors,
                "quota_exceeded": True,
                "network_error": False,
                "refresh_mode": mode,
                "skipped_kline": skipped_kline,
                "skipped_avg": skipped_avg,
            }
        except (requests.RequestException, ConnectionResetError) as exc:
            consecutive_net_errors += 1
            errors.append(f"大盘网络连接异常: {exc}")
        except Exception as exc:
            errors.append(f"大盘刷新受限: {exc}")

        unique_mhns = list(dict.fromkeys(it["market_hash_name"] for it in targets))
        prev_snaps = (
            self.db.get_latest_snapshots_batch([(mhn, "") for mhn in unique_mhns])
            if mode == "incremental"
            else {}
        )
        prev_klines = (
            self.db.get_klines_batch(
                [(it["market_hash_name"], it.get("special_style") or "") for it in targets],
                platform="YOUPIN",
                granularity="day",
            )
            if mode == "incremental"
            else {}
        )

        price_results: Dict[str, List[Dict[str, Any]]] = {}
        try:
            price_results = self.fetch_prices_for_items(unique_mhns)
            if unique_mhns:
                consecutive_net_errors = 0
        except SteamDTAuthError:
            raise
        except SteamDTQuotaError as exc:
            errors.append(str(exc))
            return {
                "refreshed": refreshed,
                "total_targets": len(targets),
                "errors": errors,
                "quota_exceeded": True,
                "network_error": False,
                "refresh_mode": mode,
                "skipped_kline": skipped_kline,
                "skipped_avg": skipped_avg,
            }
        except (requests.RequestException, ConnectionResetError) as exc:
            consecutive_net_errors += 1
            errors.append(f"盘口网络连接异常: {exc}")
            if consecutive_net_errors >= max_consecutive_net_errors:
                network_error = True
                errors.append(
                    "连续多次连接 open.steamdt.com 失败（TLS/网络超时），已触发网络熔断并提前中止后续拉取，请检查网络或代理设置。"
                )
                today_cost_after = int(self.db.get_quota_summary(days=1).get("today_quota_cost") or 0)
                return {
                    "refreshed": refreshed,
                    "total_targets": len(targets),
                    "errors": errors,
                    "quota_exceeded": False,
                    "network_error": True,
                    "refresh_mode": mode,
                    "skipped_kline": skipped_kline,
                    "skipped_avg": skipped_avg,
                    "priority_skipped_items": priority_skipped_items,
                    "quota_downgraded": quota_downgraded,
                    "today_quota_cost": today_cost_after,
                    "daily_quota_budget": daily_budget,
                }
        except Exception as exc:
            errors.append(f"盘口刷新受限: {exc}")

        if mode == "prices_only":
            refreshed = sum(1 for it in targets if it["market_hash_name"] in price_results)
            return {
                "refreshed": refreshed,
                "total_targets": len(targets),
                "errors": errors,
                "quota_exceeded": quota_exceeded,
                "network_error": network_error,
                "refresh_mode": mode,
                "skipped_kline": len(targets),
                "skipped_avg": len(targets),
            }

        now_ts = int(time.time())
        kline_ttl = INCREMENTAL_KLINE_AVG_TTL_SEC if mode == "incremental" else 0

        for it in targets:
            mhn = it["market_hash_name"]
            style = it.get("special_style") or ""
            tier = _priority_tier(it)
            if quota_downgraded and tier >= 3:
                priority_skipped_items += 1
                skipped_kline += 1
                skipped_avg += 1
                if mhn in price_results:
                    refreshed += 1
                continue
            try:
                if mode == "incremental":
                    cached_k = prev_klines.get((mhn, style))
                    if (
                        cached_k
                        and cached_k.get("points")
                        and (now_ts - int(cached_k.get("fetched_at") or 0)) < kline_ttl
                    ):
                        skipped_kline += 1
                    else:
                        self.fetch_item_kline(
                            mhn,
                            granularity="day",
                            platform="YOUPIN",
                            special_style=style,
                            ttl_seconds=kline_ttl,
                            raise_on_quota=True,
                            raise_on_network_error=True,
                        )

                    prev_snap = prev_snaps.get((mhn, ""))
                    prev_avg = (prev_snap or {}).get("avg_7d") or {}
                    avg_ts = _to_int(prev_avg.get("_fetched_at")) if isinstance(prev_avg, dict) else None
                    if avg_ts is None and prev_avg:
                        avg_ts = _to_int((prev_snap or {}).get("captured_at"))
                    if prev_avg and avg_ts is not None and (now_ts - avg_ts) < INCREMENTAL_KLINE_AVG_TTL_SEC:
                        skipped_avg += 1
                    else:
                        self.fetch_avg_price_7d(mhn)
                else:
                    self.fetch_item_kline(
                        mhn,
                        granularity="day",
                        platform="YOUPIN",
                        special_style=style,
                        ttl_seconds=0,
                        raise_on_quota=True,
                        raise_on_network_error=True,
                    )
                    self.fetch_avg_price_7d(mhn)
                consecutive_net_errors = 0
                refreshed += 1
            except SteamDTAuthError:
                raise
            except SteamDTQuotaError as exc:
                quota_exceeded = True
                errors.append(str(exc))
                break
            except (requests.RequestException, ConnectionResetError) as exc:
                consecutive_net_errors += 1
                errors.append(f"{it['label_cn']}: {exc}")
                if consecutive_net_errors >= max_consecutive_net_errors:
                    network_error = True
                    errors.append(
                        "连续多次连接 open.steamdt.com 失败（TLS/网络超时），已触发网络熔断并提前中止剩余拉取，请检查网络或代理设置。"
                    )
                    break
            except Exception as exc:
                errors.append(f"{it['label_cn']}: {exc}")

        today_cost_after = int(self.db.get_quota_summary(days=1).get("today_quota_cost") or 0)
        return {
            "refreshed": refreshed,
            "total_targets": len(targets),
            "errors": errors,
            "quota_exceeded": quota_exceeded,
            "network_error": network_error,
            "refresh_mode": mode,
            "skipped_kline": skipped_kline,
            "skipped_avg": skipped_avg,
            "priority_skipped_items": priority_skipped_items,
            "quota_downgraded": quota_downgraded,
            "today_quota_cost": today_cost_after,
            "daily_quota_budget": daily_budget,
        }

    # ---------- 种子数据 & MCP 数据注入 ----------
    def ensure_builtin_catalog(self) -> None:
        self.db.upsert_catalog_items(BUILTIN_CATALOG)

    def seed_from_1228_json(self, path: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
        """幂等导入 data/steamdt_1228_raw.json 种子数据到 SQLite。"""
        self.ensure_builtin_catalog()
        src = path or SEED_1228_PATH
        if not src.exists():
            return {"seeded": False, "reason": "seed_file_missing"}

        if not force and len(self.db.list_watchlist()) > 0 and self.db.get_broad("kline_day"):
            return {"seeded": False, "reason": "already_initialized", "count": len(self.db.list_watchlist())}

        raw = json.loads(src.read_text(encoding="utf-8"))
        if raw.get("broad_index"):
            self.db.save_broad("index", raw["broad_index"])
        if raw.get("broad_kline_day"):
            bk = raw["broad_kline_day"]
            self.db.save_broad(
                "kline_day",
                {
                    "granularity": "day",
                    "summary": bk.get("summary", {}),
                    "points": normalize_kline_points(bk.get("points", [])),
                },
            )

        imported = 0
        for item in raw.get("items", []):
            mhn = item["marketHashName"]
            label = item["label"]
            self.db.upsert_catalog_items([{"name": label, "marketHashName": mhn}])
            self.db.upsert_watchlist_item(
                pool="watch",
                group_name=item.get("group") or "默认观察",
                label_cn=label,
                market_hash_name=mhn,
                note_ref_price=item.get("note_ref_price"),
            )
            platforms = (item.get("prices") or {}).get("platforms") or []
            if platforms:
                self.db.save_price_snapshot(mhn, platforms)

            kd = item.get("kline_day") or {}
            if kd.get("points"):
                self.db.save_kline(
                    mhn,
                    platform=kd.get("platform", "BUFF"),
                    granularity="day",
                    points=normalize_kline_points(kd["points"]),
                    summary=kd.get("summary", {}),
                )
            kh = item.get("kline_hour_72") or {}
            if kh.get("points"):
                self.db.save_kline(
                    mhn,
                    platform=kh.get("platform", "BUFF"),
                    granularity="hour",
                    points=normalize_kline_points(kh["points"]),
                    summary=kh.get("summary", {}),
                )
            imported += 1

        return {"seeded": True, "imported": imported}

    def seed_local_bundles(
        self,
        force: bool = False,
        *,
        raw_path: Optional[Path] = None,
        youpin_bundle_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """
        幂等导入本地种子数据包：
        1) 导入 data/steamdt_1228_raw.json；
        2) 若存在 data/steamdt_seed_youpin_bundle.json 且尚未注入（或 force=True），调用 ingest_mcp_bundle 补齐 YOUPIN 日K 与 7日均价；
        3) 若 .env 存在 YOUPIN_FEE_RATE / WEBHOOK_URL 且 DB 仍为初始默认值则同步。
        """
        res_1228 = self.seed_from_1228_json(path=raw_path, force=force)

        bundle_src = youpin_bundle_path or SEED_YOUPIN_BUNDLE_PATH
        applied_flag = self.db.get_meta("youpin_seed_bundle_applied", "0")
        youpin_res: Dict[str, Any]
        if bundle_src.exists():
            if force or applied_flag != "1":
                bundle = json.loads(bundle_src.read_text(encoding="utf-8"))
                ingest_res = self.ingest_mcp_bundle(bundle)
                self.db.set_meta("youpin_seed_bundle_applied", "1")
                youpin_res = {"applied": True, **ingest_res}
            else:
                youpin_res = {"applied": False, "reason": "already_applied"}
        else:
            youpin_res = {"applied": False, "reason": "bundle_file_missing"}

        if self.env_path.exists():
            env_vals = dotenv_values(self.env_path)
            updates: Dict[str, Any] = {}
            env_fee = str(env_vals.get("YOUPIN_FEE_RATE") or "").strip()
            if env_fee and self.db.get_meta("fee_rate", "0.02") == "0.02":
                try:
                    f_val = float(env_fee)
                    if 0.0 <= f_val <= 0.25 and abs(f_val - 0.02) > 1e-9:
                        updates["fee_rate"] = f_val
                except ValueError:
                    pass
            env_hook = str(env_vals.get("WEBHOOK_URL") or "").strip()
            if env_hook and (self.db.get_meta("webhook_url", "") or "") == "":
                updates["webhook_url"] = env_hook
            if updates:
                self.db.update_settings(updates)

        return {"seed_1228": res_1228, "seed_youpin": youpin_res}

    def ingest_mcp_bundle(self, bundle: Dict[str, Any]) -> Dict[str, Any]:
        """
        将通过 Antigravity steamdt MCP 拉取的数据包注入 SQLite：
        支持字段：broad_index, broad_kline_day, broad_kline_week, broad_kline_hour,
                 items: [{label, group, marketHashName, specialStyle, note_ref_price,
                          prices, avg_7d, kline_youpin_day, kline_youpin_hour,
                          kline_youpin_week, kline_buff_day}]
        """
        self.ensure_builtin_catalog()
        if bundle.get("broad_index"):
            self.db.save_broad("index", bundle["broad_index"])
        for gran in ("day", "hour", "week"):
            bk = bundle.get(f"broad_kline_{gran}")
            if bk and bk.get("points"):
                self.db.save_broad(
                    f"kline_{gran}",
                    {
                        "granularity": gran,
                        "summary": bk.get("summary", {}),
                        "points": normalize_kline_points(bk["points"]),
                    },
                )

        count = 0
        for it in bundle.get("items", []):
            mhn = str(it.get("marketHashName") or "").strip()
            if not mhn:
                continue
            label = str(it.get("label") or mhn).strip()
            style = str(it.get("specialStyle") or "").strip()
            self.db.upsert_catalog_items([{"name": label, "marketHashName": mhn}])

            if it.get("sync_watch", True):
                self.db.upsert_watchlist_item(
                    pool=str(it.get("pool") or "watch"),
                    group_name=str(it.get("group") or ""),
                    label_cn=label,
                    market_hash_name=mhn,
                    special_style=style,
                    note_ref_price=it.get("note_ref_price"),
                )

            prices_obj = it.get("prices") or {}
            platforms = prices_obj.get("platforms") if isinstance(prices_obj, dict) else prices_obj
            avg_7d = it.get("avg_7d")
            if isinstance(platforms, list) and platforms:
                self.db.save_price_snapshot(mhn, platforms, avg_7d=avg_7d, special_style=style)
            elif isinstance(avg_7d, dict) and avg_7d:
                self.db.update_latest_avg_7d(mhn, avg_7d, special_style=style)

            for key, (plat, gran) in [
                ("kline_youpin_day", ("YOUPIN", "day")),
                ("kline_youpin_hour", ("YOUPIN", "hour")),
                ("kline_youpin_week", ("YOUPIN", "week")),
                ("kline_buff_day", ("BUFF", "day")),
                ("kline_buff_hour", ("BUFF", "hour")),
                ("kline_day", (str((it.get("kline_day") or {}).get("platform") or "YOUPIN"), "day")),
            ]:
                kobj = it.get(key)
                if kobj and kobj.get("points"):
                    self.db.save_kline(
                        mhn,
                        platform=str(kobj.get("platform") or plat).upper(),
                        granularity=gran,
                        points=normalize_kline_points(kobj["points"]),
                        summary=kobj.get("summary", {}),
                        special_style=style,
                    )
            count += 1
        return {"ingested_items": count}


def _summarize_points(points: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not points:
        return {}
    highs = [p["high"] for p in points]
    lows = [p["low"] for p in points]
    closes = [p["close"] for p in points]
    first = closes[0]
    last = closes[-1]
    return {
        "highestPrice": round(max(highs), 2),
        "lowestPrice": round(min(lows), 2),
        "averageClosePrice": round(sum(closes) / len(closes), 2),
        "changePercent": round((last - first) / first * 100.0, 2) if first > 0 else 0.0,
        "startTime": points[0]["timestamp"],
        "endTime": points[-1]["timestamp"],
    }


def _to_float(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_int(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
