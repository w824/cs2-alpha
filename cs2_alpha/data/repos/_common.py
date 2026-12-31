"""数据库共享常量、默认配置、内置市场事件与类型转换工具。"""

from __future__ import annotations

import math
import re
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

BASE_DIR = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = BASE_DIR / "data" / "cs2_alpha.db"
TZ_CN = timezone(timedelta(hours=8))

DEFAULT_SETTINGS: Dict[str, str] = {
    "fee_rate": "0.02",
    "fee_cap_cny": "0.0",
    "initial_capital": "0.0",
    "t7_rule": "steam_midnight",
    "horizon": "swing",
    "color_scheme": "cn_red_up",
    "show_cone": "true",
    "show_boll": "true",
    "webhook_url": "",
    "base_catalog_synced_at": "0",
    "auto_refresh_enabled": "false",
    "auto_refresh_interval_min": "60",
    "proxy_url": "http://127.0.0.1:7897",
    "daily_quota_budget": "200",
    "refresh_priority_groups": "核心观察,我的持仓",
    "quota_auto_downgrade": "true",
    "show_market_events": "true",
    "alert_sound_enabled": "true",
    "auto_signal_alerts_enabled": "false",
    "scheduler_digest_enabled": "false",
    "ai_provider": "deepseek",
    "ai_base_url": "https://api.deepseek.com/v1",
    "ai_model": "deepseek-chat",
}

BACKUP_SAFE_SETTING_KEYS: Set[str] = {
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
}

BUILTIN_MARKET_EVENTS: List[Dict[str, str]] = [
    {"event_date": "2023-09-27", "title": "CS2 正式版上线", "category": "update", "impact_note": "引擎切换至 Source 2，部分亮面皮肤磨损与质感重塑"},
    {"event_date": "2024-02-06", "title": "千瓦武器箱上线", "category": "update", "impact_note": "推出首款电击枪皮肤与廓尔喀刀，吸纳全市场开箱资金"},
    {"event_date": "2024-03-17", "title": "哥本哈根 Major 开赛", "category": "major", "impact_note": "CS2 时代首届 Major 开幕，贴纸与战衣/纪念品关注度升温"},
    {"event_date": "2024-03-31", "title": "哥本哈根 Major 胶囊75%打折", "category": "major", "impact_note": "印花胶囊例行打折，短线资金常从存量枪皮分流"},
    {"event_date": "2024-06-27", "title": "Steam 2024 夏季促销", "category": "sale", "impact_note": "夏促游戏打折期，部分玩家出货套现引发常规抛压"},
    {"event_date": "2024-10-02", "title": "武库(Armory)与画廊武器箱更新", "category": "update", "impact_note": "武库通行证与新收藏品上线，阶段性冲击老收藏品与饰品流动性"},
    {"event_date": "2024-11-27", "title": "Steam 2024 秋季促销", "category": "sale", "impact_note": "黑五/秋促窗口与上海 Major 重叠，市场交投活跃度波动"},
    {"event_date": "2024-11-30", "title": "上海 Major 开赛", "category": "major", "impact_note": "亚洲首届 Major 开幕，国内买盘情绪与热门主战枪皮联动显著"},
    {"event_date": "2024-12-15", "title": "上海 Major 胶囊打折期", "category": "major", "impact_note": "赛事收官与胶囊促销，注意短线高乖离标的获利回吐"},
    {"event_date": "2024-12-19", "title": "Steam 2024 冬季促销", "category": "sale", "impact_note": "年末冬促打折节点，消费分流及年终回笼资金"},
    {"event_date": "2025-03-31", "title": "春季大更新与狂热武器箱", "category": "update", "impact_note": "新增多款武库收藏品与狂热武器箱，市场热点切换"},
    {"event_date": "2025-06-03", "title": "奥斯汀 Major 开赛", "category": "major", "impact_note": "2025 夏季 Major 开幕，赛事纪念包与主流饰品波动放大"},
    {"event_date": "2025-06-22", "title": "奥斯汀 Major 胶囊打折", "category": "major", "impact_note": "赛后胶囊折扣周期，短线谨防追高"},
    {"event_date": "2025-06-26", "title": "Steam 2025 夏季促销", "category": "sale", "impact_note": "年中夏促资金分流期"},
    {"event_date": "2025-11-24", "title": "布达佩斯 Major 开赛", "category": "major", "impact_note": "2025 年终 Major 开幕，观赛活跃度带动饰品换手率"},
    {"event_date": "2025-12-18", "title": "Steam 2025 冬季促销", "category": "sale", "impact_note": "年末冬促窗口"},
    {"event_date": "2026-06-25", "title": "Steam 2026 夏季促销", "category": "sale", "impact_note": "年中夏促传统流动性格局观察节点"},
    {"event_date": "2026-12-17", "title": "Steam 2026 冬季促销", "category": "sale", "impact_note": "年末冬促传统抛压与低吸观察窗口"},
]

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]+")



def _safe_float(v: Any) -> Optional[float]:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        val = float(v)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _safe_int(v: Any) -> Optional[int]:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None

