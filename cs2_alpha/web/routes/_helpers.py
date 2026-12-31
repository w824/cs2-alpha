"""Web 路由共享辅助函数（参数解析、脱敏、大盘广度与日线工具）。"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse, urlunparse

from starlette.requests import Request
from starlette.responses import JSONResponse

from cs2_alpha.ai_analyst import has_ai_api_key, masked_ai_api_key
from cs2_alpha.alerts import mask_webhook_url
from cs2_alpha.data.db import Database
from cs2_alpha.data.steamdt_client import SteamDTClient
from cs2_alpha.strategy.indicators import calc_ma_system, calc_rsi_full

APP_NAME = "cs2_alpha"
APP_VERSION = "4.0.0"
TZ_CN = timezone(timedelta(hours=8))

_DASHBOARD_SETTINGS_WHITELIST: Tuple[str, ...] = (
    "fee_rate",
    "fee_cap_cny",
    "initial_capital",
    "t7_rule",
    "horizon",
    "color_scheme",
    "show_cone",
    "show_boll",
    "auto_refresh_enabled",
    "auto_refresh_interval_min",
    "daily_quota_budget",
    "refresh_priority_groups",
    "quota_auto_downgrade",
    "show_market_events",
    "alert_sound_enabled",
    "auto_signal_alerts_enabled",
    "scheduler_digest_enabled",
    "ai_provider",
    "ai_base_url",
    "ai_model",
)


def _json_error(status_code: int, message: str, extra: Optional[Dict[str, Any]] = None) -> JSONResponse:
    """构造统一的 JSON 错误响应。"""
    payload: Dict[str, Any] = {"detail": message, "error": message}
    if extra:
        payload.update(extra)
    return JSONResponse(payload, status_code=status_code)

async def _read_json_body(
    request: Request, *, allow_empty: bool = False
) -> tuple[Optional[Dict[str, Any]], Optional[JSONResponse]]:
    """安全解析请求体中的 JSON 对象。"""
    raw = await request.body()
    if not raw or not raw.strip():
        if allow_empty:
            return {}, None
        return None, _json_error(400, "请求体不能为空，请提供有效的 JSON 数据。")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, _json_error(400, "请求体 JSON 格式无效。")
    if not isinstance(data, dict):
        return None, _json_error(400, "请求体必须是 JSON 对象。")
    return data, None

def _parse_float(val: Any, field_name: str, *, allow_none: bool = False) -> tuple[Optional[float], Optional[str]]:
    """校验并转换有限浮点数。"""
    if val is None or val == "":
        if allow_none:
            return None, None
        return None, f"字段 {field_name} 不能为空。"
    if isinstance(val, bool):
        return None, f"字段 {field_name} 必须是有效数字。"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None, f"字段 {field_name} 必须是有效数字。"
    if not math.isfinite(num):
        return None, f"字段 {field_name} 数值非法。"
    return num, None

def _parse_int(val: Any, field_name: str, *, allow_none: bool = False) -> tuple[Optional[int], Optional[str]]:
    """校验并转换严格整数（排除布尔与小数）。"""
    if val is None or val == "":
        if allow_none:
            return None, None
        return None, f"字段 {field_name} 不能为空。"
    if isinstance(val, bool):
        return None, f"字段 {field_name} 必须是整数。"
    try:
        num_f = float(val)
        if not math.isfinite(num_f) or not num_f.is_integer():
            return None, f"字段 {field_name} 必须是整数。"
        return int(num_f), None
    except (TypeError, ValueError):
        return None, f"字段 {field_name} 必须是整数。"

def _parse_item_ids_list(raw_ids: Any, field_name: str = "item_ids") -> tuple[Optional[List[int]], Optional[str]]:
    """校验非空正整数 ID 列表并去重保序。"""
    if not isinstance(raw_ids, list) or not raw_ids:
        return None, f"字段 {field_name} 必须是非空正整数列表。"
    unique_ids: List[int] = []
    seen: Set[int] = set()
    for raw_v in raw_ids:
        iv, err = _parse_int(raw_v, f"{field_name}[]")
        if err or iv is None or iv <= 0:
            return None, f"字段 {field_name} 包含非法 ID：{raw_v}"
        if iv not in seen:
            seen.add(iv)
            unique_ids.append(iv)
    return unique_ids, None

def _parse_ts_seconds(raw_ts: Any) -> Optional[int]:
    """将秒级或毫秒级时间戳统一归一化为秒级整数。"""
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    try:
        ts_val = int(float(raw_ts))
    except (TypeError, ValueError):
        return None
    if ts_val <= 0:
        return None
    if ts_val > 10**11:
        ts_val //= 1000
    return ts_val

def _clean_zero(val: float, digits: int = 2) -> float:
    """四舍五入并消除负零 (-0.0)。"""
    rounded = round(val, digits)
    return 0.0 if rounded == 0.0 else rounded

def _sanitize_secret_text(text: str, client: SteamDTClient) -> str:
    """清除文本中可能残留的明文 STEAMDT_API_KEY。"""
    key = client.get_api_key()
    if key and len(key) >= 4 and key in text:
        return text.replace(key, client.masked_api_key() or "****")
    return text

def _sanitize_proxy_display(proxy_url: str) -> str:
    """若代理地址中携带了认证密码，则进行脱敏处理。"""
    raw = str(proxy_url or "").strip()
    if not raw or "@" not in raw:
        return raw
    try:
        parsed = urlparse(raw)
        if parsed.password:
            user = parsed.username or ""
            host = parsed.hostname or ""
            port = f":{parsed.port}" if parsed.port else ""
            netloc = f"{user}:****@{host}{port}"
            return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    except Exception:
        pass
    return raw

def _build_settings_response(db: Database, client: SteamDTClient) -> Dict[str, Any]:
    """构造系统设置响应体（绝不回显明文 API Key、明文 Webhook URL 或含密码 Proxy URL）。"""
    settings = db.get_settings()
    raw_hook = str(settings.get("webhook_url") or "").strip()
    raw_proxy = str(settings.get("proxy_url") if settings.get("proxy_url") is not None else "")
    return {
        "has_api_key": client.has_api_key(),
        "masked_api_key": client.masked_api_key(),
        "fee_rate": float(settings.get("fee_rate", 0.02)),
        "fee_cap_cny": float(settings.get("fee_cap_cny", 0.0)),
        "initial_capital": float(settings.get("initial_capital", 0.0)),
        "t7_rule": str(settings.get("t7_rule") or "steam_midnight"),
        "horizon": str(settings.get("horizon") or "swing"),
        "color_scheme": str(settings.get("color_scheme") or "cn_red_up"),
        "show_cone": bool(settings.get("show_cone", True)),
        "show_boll": bool(settings.get("show_boll", True)),
        "has_webhook": bool(raw_hook),
        "masked_webhook_url": mask_webhook_url(raw_hook) if raw_hook else "",
        "auto_refresh_enabled": bool(settings.get("auto_refresh_enabled", False)),
        "auto_refresh_interval_min": int(settings.get("auto_refresh_interval_min") or 60),
        "proxy_url": _sanitize_proxy_display(raw_proxy),
        "daily_quota_budget": int(settings.get("daily_quota_budget") or 200),
        "refresh_priority_groups": str(settings.get("refresh_priority_groups") or "核心观察,我的持仓"),
        "quota_auto_downgrade": bool(settings.get("quota_auto_downgrade", True)),
        "show_market_events": bool(settings.get("show_market_events", True)),
        "alert_sound_enabled": bool(settings.get("alert_sound_enabled", True)),
        "auto_signal_alerts_enabled": bool(settings.get("auto_signal_alerts_enabled", False)),
        "scheduler_digest_enabled": bool(settings.get("scheduler_digest_enabled", False)),
        "ai_provider": str(settings.get("ai_provider") or "deepseek"),
        "ai_base_url": str(settings.get("ai_base_url") or ""),
        "ai_model": str(settings.get("ai_model") or ""),
        "has_ai_api_key": has_ai_api_key(client.env_path),
        "masked_ai_api_key": masked_ai_api_key(client.env_path),
    }

def _build_dashboard_settings(db: Database, client: SteamDTClient) -> Dict[str, Any]:
    """构造 /api/dashboard 精简安全设置白名单，彻底剔除 webhook_url 与 proxy_url。"""
    settings = db.get_settings()
    raw_hook = str(settings.get("webhook_url") or "").strip()
    out: Dict[str, Any] = {k: settings.get(k) for k in _DASHBOARD_SETTINGS_WHITELIST}
    out["has_api_key"] = client.has_api_key()
    out["has_webhook"] = bool(raw_hook)
    out["has_ai_api_key"] = has_ai_api_key(client.env_path)
    return out

def _is_masked_api_key(candidate: str, client: SteamDTClient) -> bool:
    """判断传入的 api_key 是否为脱敏掩码占位字符串。"""
    s = candidate.strip()
    if not s:
        return True
    if "****" in s:
        return True
    if set(s) == {"*"}:
        return True
    masked = client.masked_api_key()
    if masked and s == masked:
        return True
    return False

def _is_masked_placeholder(candidate: str, masked_current: str = "") -> bool:
    """判断回传的 webhook_url / proxy_url 是否为含 **** 脱敏掩码占位符。"""
    s = str(candidate or "").strip()
    if not s:
        return False
    if "****" in s:
        return True
    if masked_current and s == masked_current:
        return True
    return False

def _load_daily_kline_for_item(db: Database, mhn: str, special_style: str = "") -> Optional[Dict[str, Any]]:
    """按 YOUPIN -> BUFF -> ALL 优先级读取标的日 K 数据。"""
    for plat in ("YOUPIN", "BUFF", "ALL"):
        kline = db.get_kline(mhn, platform=plat, granularity="day", special_style=special_style)
        if kline and kline.get("points"):
            return kline
    return None

def _compute_broad_breadth(db: Database) -> Dict[str, Any]:
    """轻量计算池内标的 MA20 站上占比与 RSI14 超买广度（零写入副作用）。"""
    rows = db.list_watchlist()
    total = 0
    above_ma20 = 0
    bull_ma = 0
    overbought = 0

    pairs = [(r["market_hash_name"], str(r.get("special_style") or "").strip()) for r in rows]
    yp_map = db.get_klines_batch(pairs, platform="YOUPIN", granularity="day")
    bf_map = db.get_klines_batch(pairs, platform="BUFF", granularity="day")
    all_map = db.get_klines_batch(pairs, platform="ALL", granularity="day")

    for row in rows:
        key = (row["market_hash_name"], str(row.get("special_style") or "").strip())
        kline = yp_map.get(key) or bf_map.get(key) or all_map.get(key)
        pts = (kline or {}).get("points") or []
        closes = [
            float(p["close"])
            for p in pts
            if isinstance(p, dict) and p.get("close") is not None and float(p["close"]) > 0
        ]
        if len(closes) < 2:
            continue
        total += 1
        ma_info = calc_ma_system(closes)
        rsi_val = calc_rsi_full(closes, 14).get("latest")
        ma20_val = (ma_info.get("latest") or {}).get("ma20")
        if ma20_val and closes[-1] > float(ma20_val):
            above_ma20 += 1
        if "多头" in str(ma_info.get("alignment") or ""):
            bull_ma += 1
        if rsi_val is not None and float(rsi_val) >= 70.0:
            overbought += 1

    if total == 0:
        return {
            "total": 0,
            "above_ma20_count": 0,
            "above_ma20_pct": 0.0,
            "bull_ma_count": 0,
            "bull_ma_pct": 0.0,
            "overbought_count": 0,
            "overbought_pct": 0.0,
        }
    return {
        "total": total,
        "above_ma20_count": above_ma20,
        "above_ma20_pct": round(above_ma20 / total * 100.0, 1),
        "bull_ma_count": bull_ma,
        "bull_ma_pct": round(bull_ma / total * 100.0, 1),
        "overbought_count": overbought,
        "overbought_pct": round(overbought / total * 100.0, 1),
    }

def _extract_bj_date_close_map(points: List[Dict[str, Any]], *, max_points: Optional[int] = None) -> Dict[str, float]:
    """将 K 线序列转换为北京时间日历日 YYYY-MM-DD -> 收盘价映射。"""
    valid_pts: List[tuple[int, float]] = []
    for pt in points:
        if not isinstance(pt, dict):
            continue
        ts_val = _parse_ts_seconds(pt.get("timestamp") if pt.get("timestamp") is not None else pt.get("t"))
        close_raw = pt.get("close")
        if ts_val is None or close_raw is None:
            continue
        try:
            close_f = float(close_raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(close_f) or close_f <= 0.0:
            continue
        valid_pts.append((ts_val, close_f))

    valid_pts.sort(key=lambda pair: pair[0])
    if max_points is not None and max_points > 0:
        valid_pts = valid_pts[-max_points:]

    date_map: Dict[str, float] = {}
    for ts_val, close_f in valid_pts:
        date_str = datetime.fromtimestamp(ts_val, tz=TZ_CN).strftime("%Y-%m-%d")
        date_map[date_str] = close_f
    return date_map
