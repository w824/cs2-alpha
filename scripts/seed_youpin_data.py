"""幂等导入 1228 基线与悠悠有品 (YOUPIN) 种子数据包并核验 SQLite 落库状态。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from cs2_alpha.data.db import Database  # noqa: E402
from cs2_alpha.data.steamdt_client import (  # noqa: E402
    SEED_1228_PATH,
    SEED_YOUPIN_BUNDLE_PATH,
    SteamDTClient,
)


def verify_seeded_database(db: Database) -> Dict[str, Any]:
    """核验数据库中的大盘缓存、观察池、悠悠日 K 与 7 日均价状态。"""
    broad_index = db.get_broad("index")
    broad_kline_day = db.get_broad("kline_day")
    watch_items = db.list_watchlist(pool="watch")
    all_items = db.list_watchlist()

    seed_mhns: List[str] = []
    if SEED_YOUPIN_BUNDLE_PATH.exists():
        bundle = json.loads(SEED_YOUPIN_BUNDLE_PATH.read_text(encoding="utf-8"))
        seed_mhns = [
            str(it.get("marketHashName") or "").strip()
            for it in bundle.get("items", [])
            if str(it.get("marketHashName") or "").strip()
        ]
    elif SEED_1228_PATH.exists():
        raw = json.loads(SEED_1228_PATH.read_text(encoding="utf-8"))
        seed_mhns = [
            str(it.get("marketHashName") or "").strip()
            for it in raw.get("items", [])
            if str(it.get("marketHashName") or "").strip()
        ]

    watch_by_mhn = {it["market_hash_name"]: it for it in watch_items}
    item_reports: List[Dict[str, Any]] = []
    youpin_ok_count = 0
    avg7d_ok_count = 0

    for mhn in seed_mhns:
        watch_row = watch_by_mhn.get(mhn)
        style = (watch_row or {}).get("special_style") or ""
        yp_kline = db.get_kline(mhn, platform="YOUPIN", granularity="day", special_style=style)
        bf_kline = db.get_kline(mhn, platform="BUFF", granularity="day", special_style=style)
        snap = db.get_latest_snapshot(mhn)

        yp_points = len((yp_kline or {}).get("points") or [])
        bf_points = len((bf_kline or {}).get("points") or [])
        avg_7d = (snap or {}).get("avg_7d") or {}
        avg_platforms = avg_7d.get("dataList") or []
        has_avg_7d = bool(avg_7d) and len(avg_platforms) > 0

        if yp_points > 0:
            youpin_ok_count += 1
        if has_avg_7d:
            avg7d_ok_count += 1

        item_reports.append(
            {
                "label_cn": (watch_row or {}).get("label_cn") or mhn,
                "market_hash_name": mhn,
                "in_watchlist": watch_row is not None,
                "watchlist_id": (watch_row or {}).get("id"),
                "youpin_day_points": yp_points,
                "buff_day_points": bf_points,
                "avg_7d_price": avg_7d.get("avgPrice"),
                "avg_7d_platform_count": len(avg_platforms),
                "has_avg_7d": has_avg_7d,
                "youpin_sell": (snap or {}).get("youpin_sell"),
            }
        )

    broad_index_val = None
    broad_hist_cnt = 0
    if isinstance(broad_index, dict):
        broad_index_val = broad_index.get("broadMarketIndex")
        if broad_index_val is None:
            broad_index_val = broad_index.get("index")
        broad_hist_cnt = len(broad_index.get("historyMarketIndexList") or [])

    return {
        "db_path": str(db.db_path),
        "catalog_count": db.get_catalog_count(),
        "watchlist_count": len(watch_items),
        "total_pool_count": len(all_items),
        "youpin_seed_bundle_applied": db.get_meta("youpin_seed_bundle_applied", "0"),
        "broad_index_ok": broad_index_val is not None,
        "broad_index_value": broad_index_val,
        "broad_index_history_count": broad_hist_cnt,
        "broad_kline_day_points": len((broad_kline_day or {}).get("points") or []),
        "seed_count": len(seed_mhns),
        "youpin_ok_count": youpin_ok_count,
        "avg7d_ok_count": avg7d_ok_count,
        "items": item_reports,
    }


def print_chinese_summary(seed_res: Dict[str, Any], report: Dict[str, Any]) -> None:
    """输出全中文核验摘要。"""
    s1228 = seed_res.get("seed_1228") or {}
    syp = seed_res.get("seed_youpin") or {}

    print("=" * 72)
    print("CS2 悠悠有品 (YOUPIN) 种子数据导入与核验摘要")
    print("=" * 72)
    print(f"数据库路径: {report['db_path']}")
    print(f"1228 基线导入: {s1228}")
    print(f"悠悠补齐包注入: {syp}")
    print(f"meta[youpin_seed_bundle_applied]: {report['youpin_seed_bundle_applied']}")
    print(
        f"词典条目: {report['catalog_count']} | "
        f"观察池(watch): {report['watchlist_count']} | "
        f"全池条目: {report['total_pool_count']}"
    )
    print(
        f"大盘缓存状态: broad_index={'正常' if report['broad_index_ok'] else '缺失'}"
        f"(最新点位={report['broad_index_value']}, 分时={report['broad_index_history_count']}点), "
        f"broad_kline_day={report['broad_kline_day_points']} 根"
    )
    print(
        f"种子完备度: YOUPIN 日K {report['youpin_ok_count']}/{report['seed_count']} 款 | "
        f"7日均价 avg_7d {report['avg7d_ok_count']}/{report['seed_count']} 款"
    )
    print("-" * 72)
    print(f"{'ID':<4} {'状态':<6} {'YOUPIN日K':<10} {'BUFF日K':<9} {'7日均价(5平台)':<16} {'饰品名称'}")
    print("-" * 72)
    for row in report["items"]:
        wid = str(row["watchlist_id"]) if row["watchlist_id"] is not None else "-"
        status = "在池" if row["in_watchlist"] else "未入池"
        yp_str = f"{row['youpin_day_points']}根"
        bf_str = f"{row['buff_day_points']}根"
        avg_str = (
            f"{row['avg_7d_price']} ({row['avg_7d_platform_count']}平台)"
            if row["has_avg_7d"]
            else "缺失"
        )
        print(f"{wid:<4} {status:<6} {yp_str:<10} {bf_str:<9} {avg_str:<16} {row['label_cn']}")
    print("=" * 72)


def main() -> int:
    parser = argparse.ArgumentParser(description="幂等导入 1228 与悠悠有品种子数据包并核验落库状态")
    parser.add_argument("--force", action="store_true", help="强制重新导入并覆盖缓存（不删改已有持仓结构）")
    args = parser.parse_args()

    db = Database()
    client = SteamDTClient(db)
    seed_res = client.seed_local_bundles(force=args.force)
    report = verify_seeded_database(db)
    print_chinese_summary(seed_res, report)

    all_ok = (
        report["broad_index_ok"]
        and report["broad_kline_day_points"] > 0
        and report["youpin_ok_count"] == report["seed_count"]
        and report["avg7d_ok_count"] == report["seed_count"]
        and all(it["in_watchlist"] and it["youpin_day_points"] == 100 and it["avg_7d_platform_count"] == 5 for it in report["items"])
    )
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
