"""历史 K 线、大盘指数与实时盘口快照缓存仓库 Mixin。"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from cs2_alpha.data.repos._common import (
    BACKUP_SAFE_SETTING_KEYS,
    BUILTIN_MARKET_EVENTS,
    DEFAULT_SETTINGS,
    TZ_CN,
    _FTS_TOKEN_RE,
    _safe_float,
    _safe_int,
)


class MarketRepoMixin:
    """历史 K 线、大盘指数与实时盘口快照缓存仓库 Mixin。"""

    def save_kline(
        self,
        market_hash_name: str,
        platform: str,
        granularity: str,
        points: List[Dict[str, Any]],
        summary: Optional[Dict[str, Any]] = None,
        special_style: str = "",
        fetched_at: Optional[int] = None,
    ) -> None:
        now = int(fetched_at or time.time())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO kline_cache(
                    market_hash_name, platform, granularity, special_style,
                    summary_json, points_json, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(market_hash_name, platform, granularity, special_style) DO UPDATE SET
                    summary_json = CASE WHEN excluded.summary_json != '{}' THEN excluded.summary_json ELSE kline_cache.summary_json END,
                    points_json = excluded.points_json,
                    fetched_at = excluded.fetched_at
                """,
                (
                    market_hash_name,
                    platform.upper(),
                    granularity,
                    special_style or "",
                    json.dumps(summary or {}, ensure_ascii=False),
                    json.dumps(points, ensure_ascii=False),
                    now,
                ),
            )
            self._bump_write_version(conn)

    def get_kline(
        self,
        market_hash_name: str,
        platform: str = "YOUPIN",
        granularity: str = "day",
        special_style: str = "",
    ) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT summary_json, points_json, fetched_at, platform
                FROM kline_cache
                WHERE market_hash_name = ? AND platform = ? AND granularity = ? AND special_style = ?
                """,
                (market_hash_name, platform.upper(), granularity, special_style or ""),
            ).fetchone()
            if not row:
                return None
            return {
                "platform": row["platform"],
                "granularity": granularity,
                "summary": json.loads(row["summary_json"] or "{}"),
                "points": json.loads(row["points_json"] or "[]"),
                "fetched_at": int(row["fetched_at"]),
            }

    def get_klines_batch(
        self,
        items: List[Tuple[str, str]],
        *,
        platform: str = "YOUPIN",
        granularity: str = "day",
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """批量只读获取多个 (market_hash_name, special_style) 的 K 线缓存。"""
        pairs = list(
            dict.fromkeys(
                (str(mhn or "").strip(), str(style or "").strip())
                for mhn, style in (items or [])
                if str(mhn or "").strip()
            )
        )
        if not pairs:
            return {}
        pair_set = set(pairs)
        unique_mhns = list(dict.fromkeys(p[0] for p in pairs))
        plat = platform.upper()
        result: Dict[Tuple[str, str], Dict[str, Any]] = {}

        with self.connect() as conn:
            for idx in range(0, len(unique_mhns), 300):
                chunk = unique_mhns[idx : idx + 300]
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT market_hash_name, special_style, summary_json, points_json, fetched_at, platform
                    FROM kline_cache
                    WHERE platform = ? AND granularity = ? AND market_hash_name IN ({placeholders})
                    """,
                    [plat, granularity] + chunk,
                ).fetchall()
                for r in rows:
                    key = (str(r["market_hash_name"]), str(r["special_style"] or ""))
                    if key in pair_set:
                        result[key] = {
                            "platform": r["platform"],
                            "granularity": granularity,
                            "summary": json.loads(r["summary_json"] or "{}"),
                            "points": json.loads(r["points_json"] or "[]"),
                            "fetched_at": int(r["fetched_at"]),
                        }
        return result

    def save_broad(self, key: str, payload: Dict[str, Any], fetched_at: Optional[int] = None) -> None:
        now = int(fetched_at or time.time())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO broad_cache(key, payload_json, fetched_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET payload_json = excluded.payload_json, fetched_at = excluded.fetched_at
                """,
                (key, json.dumps(payload, ensure_ascii=False), now),
            )
            self._bump_write_version(conn)

    def get_broad(self, key: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT payload_json, fetched_at FROM broad_cache WHERE key = ?", (key,)).fetchone()
            if not row:
                return None
            data = json.loads(row["payload_json"])
            if isinstance(data, dict):
                data.setdefault("_fetched_at", int(row["fetched_at"]))
            return data

    def save_price_snapshot(
        self,
        market_hash_name: str,
        platforms: List[Dict[str, Any]],
        avg_7d: Optional[Dict[str, Any]] = None,
        captured_at: Optional[int] = None,
        special_style: str = "",
    ) -> None:
        now = int(captured_at or time.time())
        style = str(special_style or "").strip()
        pmap = {str(p.get("platform", "")).upper(): p for p in platforms}
        yp = pmap.get("YOUPIN", {})
        bf = pmap.get("BUFF", {})
        c5 = pmap.get("C5", {})

        yp_sell = _safe_float(yp.get("sellPrice"))
        yp_sell_cnt = _safe_int(yp.get("sellCount"))
        yp_bid = _safe_float(yp.get("biddingPrice"))
        yp_bid_cnt = _safe_int(yp.get("biddingCount"))
        bf_sell = _safe_float(bf.get("sellPrice"))
        bf_sell_cnt = _safe_int(bf.get("sellCount"))
        total_cn = (yp_sell_cnt or 0) + (bf_sell_cnt or 0) + (_safe_int(c5.get("sellCount")) or 0)

        with self.connect() as conn:
            prev = conn.execute(
                """
                SELECT id, avg_7d_json, youpin_sell, youpin_sell_cnt, youpin_bid, youpin_bid_cnt, buff_sell, captured_at
                FROM price_snapshots
                WHERE market_hash_name = ? AND special_style = ?
                ORDER BY captured_at DESC, id DESC LIMIT 1
                """,
                (market_hash_name, style),
            ).fetchone()
            avg_json = json.dumps(avg_7d or {}, ensure_ascii=False)
            plat_json = json.dumps(platforms, ensure_ascii=False)

            if prev and (now - int(prev["captured_at"])) < 600:
                same_vals = (
                    prev["youpin_sell"] == yp_sell
                    and prev["youpin_sell_cnt"] == yp_sell_cnt
                    and prev["youpin_bid"] == yp_bid
                    and prev["youpin_bid_cnt"] == yp_bid_cnt
                    and prev["buff_sell"] == bf_sell
                )
                if same_vals:
                    merged_avg = avg_json if avg_7d else prev["avg_7d_json"]
                    conn.execute(
                        "UPDATE price_snapshots SET avg_7d_json = ?, platforms_json = ?, captured_at = ? WHERE id = ?",
                        (merged_avg, plat_json, now, prev["id"]),
                    )
                    self._bump_write_version(conn)
                    return

            if not avg_7d and prev and prev["avg_7d_json"] and prev["avg_7d_json"] != "{}":
                avg_json = prev["avg_7d_json"]

            conn.execute(
                """
                INSERT INTO price_snapshots(
                    market_hash_name, special_style, avg_7d_json, platforms_json,
                    youpin_sell, youpin_sell_cnt, youpin_bid, youpin_bid_cnt,
                    buff_sell, buff_sell_cnt, total_cn_sell_cnt, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    market_hash_name,
                    style,
                    avg_json,
                    plat_json,
                    yp_sell,
                    yp_sell_cnt,
                    yp_bid,
                    yp_bid_cnt,
                    bf_sell,
                    bf_sell_cnt,
                    total_cn,
                    now,
                ),
            )
            self._bump_write_version(conn)

    def update_latest_avg_7d(
        self,
        market_hash_name: str,
        avg_7d: Dict[str, Any],
        special_style: str = "",
    ) -> None:
        if not avg_7d:
            return
        style = str(special_style or "").strip()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT id FROM price_snapshots
                WHERE market_hash_name = ? AND special_style = ?
                ORDER BY captured_at DESC, id DESC LIMIT 1
                """,
                (market_hash_name, style),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE price_snapshots SET avg_7d_json = ? WHERE id = ?",
                    (json.dumps(avg_7d, ensure_ascii=False), row["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO price_snapshots(market_hash_name, special_style, avg_7d_json, platforms_json, captured_at)
                    VALUES (?, ?, ?, '[]', ?)
                    """,
                    (market_hash_name, style, json.dumps(avg_7d, ensure_ascii=False), int(time.time())),
                )
            self._bump_write_version(conn)

    @staticmethod
    def _decode_snapshot_row(row: sqlite3.Row) -> Dict[str, Any]:
        out = dict(row)
        out["platforms"] = json.loads(out.pop("platforms_json") or "[]")
        out["avg_7d"] = json.loads(out.pop("avg_7d_json") or "{}")
        return out

    def get_latest_snapshot(self, market_hash_name: str, special_style: str = "") -> Optional[Dict[str, Any]]:
        style = str(special_style or "").strip()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM price_snapshots
                WHERE market_hash_name = ? AND special_style = ?
                ORDER BY captured_at DESC, id DESC LIMIT 1
                """,
                (market_hash_name, style),
            ).fetchone()
            if not row:
                return None
            return self._decode_snapshot_row(row)

    def get_latest_snapshots_batch(
        self,
        items: List[Tuple[str, str]],
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """批量只读查询多个 (market_hash_name, special_style) 的最新盘口快照。"""
        pairs = list(
            dict.fromkeys(
                (str(mhn or "").strip(), str(style or "").strip())
                for mhn, style in (items or [])
                if str(mhn or "").strip()
            )
        )
        if not pairs:
            return {}
        pair_set = set(pairs)
        unique_mhns = list(dict.fromkeys(p[0] for p in pairs))
        result: Dict[Tuple[str, str], Dict[str, Any]] = {}

        with self.connect() as conn:
            for idx in range(0, len(unique_mhns), 300):
                chunk = unique_mhns[idx : idx + 300]
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT * FROM (
                        SELECT *,
                               ROW_NUMBER() OVER (
                                   PARTITION BY market_hash_name, special_style
                                   ORDER BY captured_at DESC, id DESC
                               ) AS rn
                        FROM price_snapshots
                        WHERE market_hash_name IN ({placeholders})
                    ) WHERE rn = 1
                    """,
                    chunk,
                ).fetchall()
                for r in rows:
                    key = (str(r["market_hash_name"]), str(r["special_style"] or ""))
                    if key in pair_set:
                        decoded = self._decode_snapshot_row(r)
                        decoded.pop("rn", None)
                        result[key] = decoded
        return result

    def get_price_snapshots(
        self,
        market_hash_name: str,
        limit: int = 60,
        special_style: str = "",
    ) -> List[Dict[str, Any]]:
        lim = int(limit)
        if lim <= 0:
            return []
        style = str(special_style or "").strip()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, market_hash_name, special_style, youpin_sell, youpin_sell_cnt,
                       youpin_bid, youpin_bid_cnt, buff_sell, buff_sell_cnt,
                       total_cn_sell_cnt, captured_at
                FROM price_snapshots
                WHERE market_hash_name = ? AND special_style = ?
                ORDER BY captured_at DESC, id DESC
                LIMIT ?
                """,
                (market_hash_name, style, lim),
            ).fetchall()
        rows.reverse()
        result: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            yp_sell = item.get("youpin_sell")
            yp_bid = item.get("youpin_bid")
            if yp_bid is not None and (yp_bid <= 0 or (yp_sell is not None and yp_sell > 0 and yp_bid > yp_sell)):
                item["youpin_bid"] = None
            result.append(item)
        return result

    def get_snapshot_delta(self, market_hash_name: str, special_style: str = "") -> Dict[str, Any]:
        style = str(special_style or "").strip()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT youpin_sell, youpin_sell_cnt, youpin_bid, youpin_bid_cnt, total_cn_sell_cnt, captured_at
                FROM price_snapshots
                WHERE market_hash_name = ? AND special_style = ?
                ORDER BY captured_at DESC, id DESC
                LIMIT 30
                """,
                (market_hash_name, style),
            ).fetchall()
        if len(rows) < 2:
            return {
                "snapshot_count": len(rows),
                "delta_youpin_sell_cnt": None,
                "delta_youpin_bid_cnt": None,
                "delta_total_sell_cnt": None,
                "window_hours": 0.0,
            }
        latest = rows[0]
        base = rows[-1]
        for r in rows[1:]:
            if int(latest["captured_at"]) - int(r["captured_at"]) >= 3600:
                base = r
                break

        def _diff(a: Any, b: Any) -> Optional[int]:
            if a is None or b is None:
                return None
            return int(a) - int(b)

        return {
            "snapshot_count": len(rows),
            "delta_youpin_sell_cnt": _diff(latest["youpin_sell_cnt"], base["youpin_sell_cnt"]),
            "delta_youpin_bid_cnt": _diff(latest["youpin_bid_cnt"], base["youpin_bid_cnt"]),
            "delta_total_sell_cnt": _diff(latest["total_cn_sell_cnt"], base["total_cn_sell_cnt"]),
            "window_hours": round((int(latest["captured_at"]) - int(base["captured_at"])) / 3600.0, 1),
        }

    def cleanup_old_snapshots(self, *, now_ts: Optional[int] = None) -> int:
        """
        清理历史盘口快照以控制库体积：
        - 近 30 天内全量保留；
        - 30~180 天按 (market_hash_name, special_style, UTC+8 日期) 每日仅保留最新 1 条；
        - 删除 180 天前历史快照。
        """
        now = int(now_ts if now_ts is not None else time.time())
        cutoff_30d = now - 30 * 86400
        cutoff_180d = now - 180 * 86400
        deleted = 0
        with self.connect() as conn:
            cur_old = conn.execute(
                "DELETE FROM price_snapshots WHERE captured_at < ?",
                (cutoff_180d,),
            )
            deleted += int(cur_old.rowcount or 0)

            cur_mid = conn.execute(
                """
                DELETE FROM price_snapshots
                WHERE captured_at >= ? AND captured_at < ?
                  AND id NOT IN (
                      SELECT id FROM (
                          SELECT id,
                                 ROW_NUMBER() OVER (
                                     PARTITION BY market_hash_name, special_style, date(captured_at + 28800, 'unixepoch')
                                     ORDER BY captured_at DESC, id DESC
                                 ) AS rn
                          FROM price_snapshots
                          WHERE captured_at >= ? AND captured_at < ?
                      )
                      WHERE rn = 1
                  )
                """,
                (cutoff_180d, cutoff_30d, cutoff_180d, cutoff_30d),
            )
            deleted += int(cur_mid.rowcount or 0)
            if deleted > 0:
                self._bump_write_version(conn)
        return deleted

