"""提醒记录、历史信号校验、API 配额账本与市场事件日历仓库 Mixin。"""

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


class OpsRepoMixin:
    """提醒记录、历史信号校验、API 配额账本与市场事件日历仓库 Mixin。"""

    def add_alert(
        self,
        item_id: Optional[int],
        alert_type: str,
        title: str,
        detail: str,
        *,
        dedup_window_sec: Optional[int] = 6 * 3600,
        dedup_key: str = "",
        permanent: bool = False,
    ) -> Optional[int]:
        now = int(time.time())
        d_key = str(dedup_key or "").strip()
        is_permanent = bool(permanent) or (dedup_window_sec is not None and int(dedup_window_sec) < 0)
        with self.connect() as conn:
            if is_permanent:
                recent = conn.execute(
                    """
                    SELECT id FROM alerts_log
                    WHERE item_id IS ? AND alert_type = ? AND dedup_key = ?
                    LIMIT 1
                    """,
                    (item_id, alert_type, d_key),
                ).fetchone()
            else:
                win = int(dedup_window_sec) if dedup_window_sec is not None else 6 * 3600
                recent = conn.execute(
                    """
                    SELECT id FROM alerts_log
                    WHERE item_id IS ? AND alert_type = ? AND dedup_key = ? AND created_at >= ?
                    LIMIT 1
                    """,
                    (item_id, alert_type, d_key, now - win),
                ).fetchone()
            if recent:
                return None
            cur = conn.execute(
                """
                INSERT INTO alerts_log(
                    item_id, alert_type, title, detail, dedup_key,
                    webhook_status, webhook_attempts, webhook_error, created_at, is_read
                ) VALUES (?, ?, ?, ?, ?, 'pending', 0, '', ?, 0)
                """,
                (item_id, alert_type, title, detail, d_key, now),
            )
            self._bump_write_version(conn)
            return int(cur.lastrowid)

    def update_alert_webhook_status(
        self,
        alert_id: int,
        status: str,
        attempts: int = 0,
        error: str = "",
    ) -> None:
        clean_status = str(status or "pending").strip() or "pending"
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE alerts_log
                SET webhook_status = ?, webhook_attempts = ?, webhook_error = ?
                WHERE id = ?
                """,
                (clean_status, max(0, int(attempts)), str(error or "")[:300], int(alert_id)),
            )
            self._bump_write_version(conn)

    def list_alerts(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM alerts_log ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_alerts_read(self) -> None:
        with self.connect() as conn:
            cur = conn.execute("UPDATE alerts_log SET is_read = 1 WHERE is_read = 0")
            if cur.rowcount > 0:
                self._bump_write_version(conn)

    def upsert_signal_history(self, record: Dict[str, Any]) -> None:
        now = int(time.time())
        signal_date = str(record["signal_date"]).strip()
        signal_ts = int(record["signal_ts"])
        market_hash_name = str(record["market_hash_name"]).strip()
        special_style = str(record.get("special_style") or "")
        label_cn = str(record.get("label_cn") or market_hash_name)
        horizon = str(record.get("horizon") or "swing")
        signal_tier = str(record["signal_tier"])
        signal_label = str(record["signal_label"])
        total_score = float(record["total_score"])
        entry_price = float(record["entry_price"])
        t1_price = _safe_float(record.get("t1_price"))
        stop_loss = _safe_float(record.get("stop_loss"))
        buy_low = _safe_float(record.get("buy_low"))
        buy_high = _safe_float(record.get("buy_high"))
        raw_fee = _safe_float(record.get("fee_rate"))
        fee_rate = raw_fee if raw_fee is not None else 0.02
        cro_vetoed = 1 if record.get("cro_vetoed") else 0
        created_at = _safe_int(record.get("created_at")) or now

        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO signal_history(
                    signal_date, signal_ts, market_hash_name, special_style, label_cn,
                    horizon, signal_tier, signal_label, total_score, entry_price,
                    buy_low, buy_high, t1_price, stop_loss, fee_rate, cro_vetoed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(signal_date, market_hash_name, special_style, horizon) DO UPDATE SET
                    signal_ts = excluded.signal_ts,
                    label_cn = excluded.label_cn,
                    signal_tier = excluded.signal_tier,
                    signal_label = excluded.signal_label,
                    total_score = excluded.total_score,
                    entry_price = excluded.entry_price,
                    buy_low = COALESCE(excluded.buy_low, signal_history.buy_low),
                    buy_high = COALESCE(excluded.buy_high, signal_history.buy_high),
                    t1_price = excluded.t1_price,
                    stop_loss = excluded.stop_loss,
                    fee_rate = excluded.fee_rate,
                    cro_vetoed = excluded.cro_vetoed
                """,
                (
                    signal_date,
                    signal_ts,
                    market_hash_name,
                    special_style,
                    label_cn,
                    horizon,
                    signal_tier,
                    signal_label,
                    total_score,
                    entry_price,
                    buy_low,
                    buy_high,
                    t1_price,
                    stop_loss,
                    fee_rate,
                    cro_vetoed,
                    created_at,
                ),
            )
            self._bump_write_version(conn)

    def list_signal_history(self, limit: int = 500, only_pending: bool = False) -> List[Dict[str, Any]]:
        lim = max(1, int(limit))
        with self.connect() as conn:
            if only_pending:
                rows = conn.execute(
                    """
                    SELECT * FROM signal_history
                    WHERE ret_7d_net_pct IS NULL
                       OR ret_14d_net_pct IS NULL
                       OR touched_buy_zone_7d IS NULL
                       OR (touched_buy_zone_7d = 1 AND (sim_buy_zone_ret_7d_pct IS NULL OR sim_buy_zone_ret_14d_pct IS NULL))
                    ORDER BY signal_date DESC, signal_ts DESC, id DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM signal_history
                    ORDER BY signal_date DESC, signal_ts DESC, id DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            return [dict(r) for r in rows]

    def update_signal_history_evaluation(
        self,
        signal_id: int,
        *,
        ret_7d_net_pct: Optional[float] = None,
        evaluated_7d_at: Optional[int] = None,
        ret_14d_net_pct: Optional[float] = None,
        evaluated_14d_at: Optional[int] = None,
        touched_buy_zone_7d: Optional[int] = None,
        buy_zone_touch_ts: Optional[int] = None,
        buy_zone_touch_price: Optional[float] = None,
        sim_buy_zone_ret_7d_pct: Optional[float] = None,
        sim_buy_zone_ret_14d_pct: Optional[float] = None,
    ) -> None:
        updates: List[str] = []
        params: List[Any] = []
        if ret_7d_net_pct is not None:
            r7 = _safe_float(ret_7d_net_pct)
            if r7 is not None:
                updates.append("ret_7d_net_pct = ?")
                params.append(r7)
        if evaluated_7d_at is not None:
            e7 = _safe_int(evaluated_7d_at)
            if e7 is not None:
                updates.append("evaluated_7d_at = ?")
                params.append(e7)
        if ret_14d_net_pct is not None:
            r14 = _safe_float(ret_14d_net_pct)
            if r14 is not None:
                updates.append("ret_14d_net_pct = ?")
                params.append(r14)
        if evaluated_14d_at is not None:
            e14 = _safe_int(evaluated_14d_at)
            if e14 is not None:
                updates.append("evaluated_14d_at = ?")
                params.append(e14)
        if touched_buy_zone_7d is not None and not isinstance(touched_buy_zone_7d, bool):
            tb = _safe_int(touched_buy_zone_7d)
            if tb is not None:
                updates.append("touched_buy_zone_7d = ?")
                params.append(tb)
        elif isinstance(touched_buy_zone_7d, bool):
            updates.append("touched_buy_zone_7d = ?")
            params.append(1 if touched_buy_zone_7d else 0)
        if buy_zone_touch_ts is not None:
            bt_ts = _safe_int(buy_zone_touch_ts)
            if bt_ts is not None:
                updates.append("buy_zone_touch_ts = ?")
                params.append(bt_ts)
        if buy_zone_touch_price is not None:
            bt_px = _safe_float(buy_zone_touch_price)
            if bt_px is not None:
                updates.append("buy_zone_touch_price = ?")
                params.append(bt_px)
        if sim_buy_zone_ret_7d_pct is not None:
            sr7 = _safe_float(sim_buy_zone_ret_7d_pct)
            if sr7 is not None:
                updates.append("sim_buy_zone_ret_7d_pct = ?")
                params.append(sr7)
        if sim_buy_zone_ret_14d_pct is not None:
            sr14 = _safe_float(sim_buy_zone_ret_14d_pct)
            if sr14 is not None:
                updates.append("sim_buy_zone_ret_14d_pct = ?")
                params.append(sr14)

        if not updates:
            return
        params.append(int(signal_id))
        with self.connect() as conn:
            conn.execute(
                f"UPDATE signal_history SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            self._bump_write_version(conn)

    def record_api_quota_call(
        self,
        endpoint: str,
        *,
        method: str = "GET",
        status_code: Optional[int] = None,
        latency_ms: int = 0,
        quota_cost: int = 1,
        is_error: bool = False,
        is_quota_error: bool = False,
        error_msg: str = "",
        created_at: Optional[int] = None,
    ) -> None:
        """记录 SteamDT 远程调用日志（不递增 write_version，避免触发前端循环重拉）。"""
        now = int(created_at if created_at is not None else time.time())
        clean_ep = str(endpoint or "").strip()[:160]
        clean_method = str(method or "GET").strip().upper()[:12]
        clean_err = str(error_msg or "").strip()[:240]
        cost_val = max(0, int(quota_cost or 0))
        lat_val = max(0, int(latency_ms or 0))
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO api_quota_log(
                    endpoint, method, status_code, latency_ms, quota_cost,
                    is_error, is_quota_error, error_msg, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_ep,
                    clean_method,
                    _safe_int(status_code),
                    lat_val,
                    cost_val,
                    1 if is_error else 0,
                    1 if is_quota_error else 0,
                    clean_err,
                    now,
                ),
            )
            if cur.lastrowid and int(cur.lastrowid) % 100 == 0:
                conn.execute("DELETE FROM api_quota_log WHERE created_at < ?", (now - 30 * 86400,))

    def get_quota_summary(self, days: int = 7, now_ts: Optional[int] = None) -> Dict[str, Any]:
        """统计今日及近 N 日（北京时间口径）SteamDT 配额消耗与接口分布。"""
        d_cnt = max(1, min(int(days or 7), 30))
        now = int(now_ts if now_ts is not None else time.time())
        dt_cn = datetime.fromtimestamp(now, TZ_CN)
        today_start_dt = dt_cn.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_ts = int(today_start_dt.timestamp())
        window_start_ts = int((today_start_dt - timedelta(days=d_cnt - 1)).timestamp())

        with self.connect() as conn:
            today_row = conn.execute(
                """
                SELECT COUNT(*) AS calls,
                       COALESCE(SUM(quota_cost), 0) AS cost,
                       COALESCE(SUM(is_error), 0) AS errs,
                       COALESCE(SUM(is_quota_error), 0) AS quota_errs,
                       COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
                FROM api_quota_log
                WHERE created_at >= ?
                """,
                (today_start_ts,),
            ).fetchone()

            ep_rows = conn.execute(
                """
                SELECT endpoint,
                       COUNT(*) AS calls,
                       COALESCE(SUM(quota_cost), 0) AS quota_cost,
                       COALESCE(SUM(is_error), 0) AS errors,
                       ROUND(COALESCE(AVG(latency_ms), 0), 1) AS avg_latency_ms
                FROM api_quota_log
                WHERE created_at >= ?
                GROUP BY endpoint
                ORDER BY quota_cost DESC, calls DESC
                """,
                (today_start_ts,),
            ).fetchall()

            trend_rows = conn.execute(
                """
                SELECT date(created_at + 28800, 'unixepoch') AS day_cn,
                       COUNT(*) AS calls,
                       COALESCE(SUM(quota_cost), 0) AS quota_cost,
                       COALESCE(SUM(is_error), 0) AS errors,
                       COALESCE(SUM(is_quota_error), 0) AS quota_errors
                FROM api_quota_log
                WHERE created_at >= ?
                GROUP BY day_cn
                ORDER BY day_cn ASC
                """,
                (window_start_ts,),
            ).fetchall()

            recent_err_rows = conn.execute(
                """
                SELECT id, endpoint, method, status_code, is_quota_error, error_msg, created_at
                FROM api_quota_log
                WHERE is_error = 1
                ORDER BY created_at DESC, id DESC
                LIMIT 15
                """
            ).fetchall()

        trend_map = {str(r["day_cn"]): dict(r) for r in trend_rows}
        daily_trend: List[Dict[str, Any]] = []
        for offset in range(d_cnt - 1, -1, -1):
            day_str = (today_start_dt - timedelta(days=offset)).strftime("%Y-%m-%d")
            item = trend_map.get(day_str)
            daily_trend.append(
                {
                    "date": day_str,
                    "calls": int(item["calls"]) if item else 0,
                    "quota_cost": int(item["quota_cost"]) if item else 0,
                    "errors": int(item["errors"]) if item else 0,
                    "quota_errors": int(item["quota_errors"]) if item else 0,
                }
            )

        return {
            "today_date": today_start_dt.strftime("%Y-%m-%d"),
            "today_total_calls": int(today_row["calls"]) if today_row else 0,
            "today_quota_cost": int(today_row["cost"]) if today_row else 0,
            "today_errors": int(today_row["errs"]) if today_row else 0,
            "today_quota_errors": int(today_row["quota_errs"]) if today_row else 0,
            "today_avg_latency_ms": round(float(today_row["avg_latency_ms"] or 0.0), 1) if today_row else 0.0,
            "by_endpoint": [dict(r) for r in ep_rows],
            "daily_trend": daily_trend,
            "recent_errors": [dict(r) for r in recent_err_rows],
        }

    def list_market_events(
        self,
        *,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        category: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if start_date:
            clauses.append("event_date >= ?")
            params.append(str(start_date).strip())
        if end_date:
            clauses.append("event_date <= ?")
            params.append(str(end_date).strip())
        if category:
            clauses.append("category = ?")
            params.append(str(category).strip().lower())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM market_events {where_sql} ORDER BY event_date ASC, id ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def add_market_event(
        self,
        event_date: str,
        title: str,
        *,
        category: str = "custom",
        impact_note: str = "",
    ) -> Dict[str, Any]:
        date_str = str(event_date or "").strip()
        try:
            datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("事件日期 event_date 必须为 YYYY-MM-DD 格式。") from exc
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("事件标题 title 不能为空。")
        cat = str(category or "custom").strip().lower()
        if cat not in ("major", "sale", "update", "custom"):
            cat = "custom"
        clean_note = str(impact_note or "").strip()[:300]
        now = int(time.time())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO market_events(event_date, title, category, impact_note, is_builtin, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(event_date, title) DO UPDATE SET
                    category = excluded.category,
                    impact_note = excluded.impact_note
                """,
                (date_str, clean_title[:120], cat, clean_note, now),
            )
            row = conn.execute(
                "SELECT * FROM market_events WHERE event_date = ? AND title = ?",
                (date_str, clean_title[:120]),
            ).fetchone()
            self._bump_write_version(conn)
            return dict(row)

    def delete_market_event(self, event_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM market_events WHERE id = ?", (int(event_id),))
            if cur.rowcount > 0:
                self._bump_write_version(conn)
                return True
            return False

    def save_ai_review(
        self,
        *,
        item_id: int,
        market_hash_name: str,
        provider: str,
        model: str,
        mode: str,
        verdict_tag: str,
        action_bias: str,
        confidence: int,
        result_obj: Dict[str, Any],
        prompt_text: str = "",
        created_at: Optional[int] = None,
    ) -> int:
        now = int(created_at if created_at is not None else time.time())
        payload_json = json.dumps(result_obj, ensure_ascii=False)
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO ai_reviews(
                    item_id, market_hash_name, provider, model, mode,
                    verdict_tag, action_bias, confidence, result_json, prompt_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(item_id),
                    str(market_hash_name or ""),
                    str(provider or ""),
                    str(model or ""),
                    str(mode or "llm"),
                    str(verdict_tag or ""),
                    str(action_bias or "wait"),
                    int(max(0, min(100, int(confidence)))),
                    payload_json,
                    str(prompt_text or ""),
                    now,
                ),
            )
            self._bump_write_version(conn)
            return int(cur.lastrowid)

    def get_latest_ai_review(self, item_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM ai_reviews
                WHERE item_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (int(item_id),),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            parsed = json.loads(str(d.get("result_json") or "{}"))
        except Exception:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        return {
            "id": int(d["id"]),
            "item_id": int(d["item_id"]),
            "market_hash_name": str(d.get("market_hash_name") or ""),
            "provider": str(d.get("provider") or ""),
            "model": str(d.get("model") or ""),
            "mode": str(d.get("mode") or "llm"),
            "verdict_tag": str(d.get("verdict_tag") or ""),
            "action_bias": str(d.get("action_bias") or "wait"),
            "confidence": int(d.get("confidence") or 50),
            "created_at": int(d.get("created_at") or 0),
            "prompt_text": str(d.get("prompt_text") or ""),
            "review": parsed,
        }

