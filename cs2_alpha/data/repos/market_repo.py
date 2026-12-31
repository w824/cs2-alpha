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

    @staticmethod
    def _compute_snapshot_dynamics_from_rows(rows_desc: List[Dict[str, Any]]) -> Dict[str, Any]:
        """基于倒序盘口快照计算 6h / 24h / 7d 三时间窗百分比变化、跨平台抛压共振与求购承接特征。"""
        def _empty_win() -> Dict[str, Any]:
            return {
                "available": False,
                "window_hours": 0.0,
                "sell_cnt_delta": None,
                "sell_cnt_pct": None,
                "bid_cnt_delta": None,
                "bid_cnt_pct": None,
                "total_sell_cnt_delta": None,
                "total_sell_cnt_pct": None,
                "buff_sell_cnt_delta": None,
                "buff_sell_cnt_pct": None,
                "sell_price_pct": None,
                "bid_price_pct": None,
                "spread_delta_pct": None,
            }

        if not rows_desc:
            return {
                "snapshot_count": 0,
                "short_6h": _empty_win(),
                "day_24h": _empty_win(),
                "swing_7d": _empty_win(),
                "cross_platform_dump": False,
                "bid_rebounding": False,
                "bid_price_resilient": False,
            }

        cleaned: List[Dict[str, Any]] = []
        for raw in rows_desc:
            r = dict(raw)
            yp_sell = _safe_float(r.get("youpin_sell"))
            yp_bid = _safe_float(r.get("youpin_bid"))
            if yp_bid is not None and (yp_bid <= 0 or (yp_sell is not None and yp_sell > 0 and yp_bid > yp_sell)):
                yp_bid = None
            r["_yp_sell"] = yp_sell if (yp_sell is not None and yp_sell > 0) else None
            r["_yp_bid"] = yp_bid
            r["_spread_pct"] = (
                round((yp_sell - yp_bid) / yp_sell * 100.0, 2)
                if (yp_sell and yp_sell > 0 and yp_bid and yp_bid > 0)
                else None
            )
            cleaned.append(r)

        if len(cleaned) < 2:
            return {
                "snapshot_count": len(cleaned),
                "short_6h": _empty_win(),
                "day_24h": _empty_win(),
                "swing_7d": _empty_win(),
                "cross_platform_dump": False,
                "bid_rebounding": False,
                "bid_price_resilient": False,
            }

        latest = cleaned[0]
        latest_ts = int(latest.get("captured_at") or 0)

        def _pick_base(target_sec: int, primary_range: Tuple[int, int], fallback_range: Tuple[int, int]) -> Optional[Dict[str, Any]]:
            p_lo, p_hi = primary_range
            f_lo, f_hi = fallback_range
            primary_cand: Optional[Tuple[int, Dict[str, Any]]] = None
            fallback_cand: Optional[Tuple[int, Dict[str, Any]]] = None
            for row in cleaned[1:]:
                dt = latest_ts - int(row.get("captured_at") or 0)
                if dt <= 0:
                    continue
                dist = abs(dt - target_sec)
                if p_lo <= dt <= p_hi:
                    if primary_cand is None or dist < primary_cand[0]:
                        primary_cand = (dist, row)
                elif f_lo <= dt <= f_hi:
                    if fallback_cand is None or dist < fallback_cand[0]:
                        fallback_cand = (dist, row)
            if primary_cand is not None:
                return primary_cand[1]
            if fallback_cand is not None:
                return fallback_cand[1]
            return None

        def _int_delta(now_v: Any, base_v: Any) -> Optional[int]:
            a, b = _safe_int(now_v), _safe_int(base_v)
            if a is None or b is None:
                return None
            return a - b

        def _pct_delta(now_v: Any, base_v: Any) -> Optional[float]:
            a, b = _safe_float(now_v), _safe_float(base_v)
            if a is None or b is None or b <= 0:
                return None
            return round((a - b) / b * 100.0, 2)

        def _build_win(base: Optional[Dict[str, Any]]) -> Dict[str, Any]:
            if base is None:
                return _empty_win()
            dt = max(0, latest_ts - int(base.get("captured_at") or 0))
            sp_now = latest.get("_spread_pct")
            sp_base = base.get("_spread_pct")
            sp_delta = round(sp_now - sp_base, 2) if (sp_now is not None and sp_base is not None) else None
            return {
                "available": True,
                "window_hours": round(dt / 3600.0, 1),
                "sell_cnt_delta": _int_delta(latest.get("youpin_sell_cnt"), base.get("youpin_sell_cnt")),
                "sell_cnt_pct": _pct_delta(latest.get("youpin_sell_cnt"), base.get("youpin_sell_cnt")),
                "bid_cnt_delta": _int_delta(latest.get("youpin_bid_cnt"), base.get("youpin_bid_cnt")),
                "bid_cnt_pct": _pct_delta(latest.get("youpin_bid_cnt"), base.get("youpin_bid_cnt")),
                "total_sell_cnt_delta": _int_delta(latest.get("total_cn_sell_cnt"), base.get("total_cn_sell_cnt")),
                "total_sell_cnt_pct": _pct_delta(latest.get("total_cn_sell_cnt"), base.get("total_cn_sell_cnt")),
                "buff_sell_cnt_delta": _int_delta(latest.get("buff_sell_cnt"), base.get("buff_sell_cnt")),
                "buff_sell_cnt_pct": _pct_delta(latest.get("buff_sell_cnt"), base.get("buff_sell_cnt")),
                "sell_price_pct": _pct_delta(latest.get("_yp_sell"), base.get("_yp_sell")),
                "bid_price_pct": _pct_delta(latest.get("_yp_bid"), base.get("_yp_bid")),
                "spread_delta_pct": sp_delta,
            }

        short_6h = _build_win(_pick_base(6 * 3600, (3600, 8 * 3600), (300, 12 * 3600)))
        day_24h = _build_win(_pick_base(24 * 3600, (16 * 3600, 36 * 3600), (12 * 3600, 48 * 3600)))
        swing_7d = _build_win(_pick_base(7 * 86400, (72 * 3600, 180 * 3600), (48 * 3600, 240 * 3600)))

        # 跨平台抛压共振：短窗或日窗中悠悠在售增幅 >= 8% 且全网在售同步增加 >= 6%
        cross_platform_dump = False
        for win in (short_6h, day_24h):
            if not win["available"]:
                continue
            yp_pct = win.get("sell_cnt_pct")
            tot_pct = win.get("total_sell_cnt_pct")
            bf_pct = win.get("buff_sell_cnt_pct")
            if yp_pct is not None and tot_pct is not None and yp_pct >= 8.0 and tot_pct >= 6.0:
                if bf_pct is None or bf_pct >= 0.0 or tot_pct >= 8.0:
                    cross_platform_dump = True
                    break

        # 求购止跌回流：近 8 条快照内求购单数相对低谷回升 >= 10%（且 >= +2 单）或连续 2 步回升
        recent_bids = [
            int(r["youpin_bid_cnt"])
            for r in reversed(cleaned[:8])
            if _safe_int(r.get("youpin_bid_cnt")) is not None
        ]
        bid_rebounding = False
        if len(recent_bids) >= 3:
            min_prev = min(recent_bids[:-1])
            cur_bid = recent_bids[-1]
            if min_prev > 0 and (cur_bid - min_prev) >= 2 and ((cur_bid - min_prev) / min_prev * 100.0) >= 10.0:
                bid_rebounding = True
            elif recent_bids[-1] > recent_bids[-2] >= recent_bids[-3] and (recent_bids[-1] - recent_bids[-3]) >= 2:
                bid_rebounding = True

        # 买一价承接坚挺：在售价回落 >= 2% 但有效买一价抗跌或买卖价差收窄
        bid_price_resilient = False
        for win in (short_6h, day_24h):
            if not win["available"]:
                continue
            sp_pct = win.get("sell_price_pct")
            bp_pct = win.get("bid_price_pct")
            sd_pct = win.get("spread_delta_pct")
            if sp_pct is not None and sp_pct <= -2.0:
                if (bp_pct is not None and bp_pct >= -1.5) or (sd_pct is not None and sd_pct <= -0.5):
                    bid_price_resilient = True
                    break

        return {
            "snapshot_count": len(cleaned),
            "short_6h": short_6h,
            "day_24h": day_24h,
            "swing_7d": swing_7d,
            "cross_platform_dump": cross_platform_dump,
            "bid_rebounding": bid_rebounding,
            "bid_price_resilient": bid_price_resilient,
        }

    def get_snapshot_dynamics(
        self,
        market_hash_name: str,
        special_style: str = "",
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """查询单品近 120 条快照并计算多时间窗筹码动态。"""
        style = str(special_style or "").strip()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT youpin_sell, youpin_sell_cnt, youpin_bid, youpin_bid_cnt,
                       buff_sell, buff_sell_cnt, total_cn_sell_cnt, captured_at
                FROM price_snapshots
                WHERE market_hash_name = ? AND special_style = ?
                ORDER BY captured_at DESC, id DESC
                LIMIT 120
                """,
                (market_hash_name, style),
            ).fetchall()
        return self._compute_snapshot_dynamics_from_rows([dict(r) for r in rows])

    def get_snapshot_dynamics_batch(
        self,
        items: List[Tuple[str, str]],
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """批量计算多个 (market_hash_name, special_style) 的多窗口筹码动态，避免 N+1 查询。"""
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
        grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {p: [] for p in pairs}

        with self.connect() as conn:
            for idx in range(0, len(unique_mhns), 300):
                chunk = unique_mhns[idx : idx + 300]
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT market_hash_name, special_style, youpin_sell, youpin_sell_cnt,
                           youpin_bid, youpin_bid_cnt, buff_sell, buff_sell_cnt,
                           total_cn_sell_cnt, captured_at
                    FROM (
                        SELECT *,
                               ROW_NUMBER() OVER (
                                   PARTITION BY market_hash_name, special_style
                                   ORDER BY captured_at DESC, id DESC
                               ) AS rn
                        FROM price_snapshots
                        WHERE market_hash_name IN ({placeholders})
                    )
                    WHERE rn <= 120
                    ORDER BY market_hash_name, special_style, captured_at DESC, id DESC
                    """,
                    chunk,
                ).fetchall()
                for r in rows:
                    key = (str(r["market_hash_name"]), str(r["special_style"] or ""))
                    if key in pair_set:
                        grouped[key].append(dict(r))

        return {
            key: self._compute_snapshot_dynamics_from_rows(rows_desc)
            for key, rows_desc in grouped.items()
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

