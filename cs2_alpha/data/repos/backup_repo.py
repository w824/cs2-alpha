"""安全脱敏备份导出与原子恢复仓库 Mixin。"""

from __future__ import annotations

import json
from pathlib import Path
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


class BackupRepoMixin:
    """安全脱敏备份导出与原子恢复仓库 Mixin。"""

    def export_sanitized_backup(self) -> Dict[str, Any]:
        """导出脱敏业务数据快照（绝对不包含 webhook_url、proxy_url 及任何 .env 密钥）。"""
        with self.connect() as conn:
            watchlist_rows = [
                dict(r) for r in conn.execute("SELECT * FROM watchlist ORDER BY id ASC").fetchall()
            ]
            lots_rows = [
                dict(r) for r in conn.execute("SELECT * FROM holding_lots ORDER BY id ASC").fetchall()
            ]
            closed_rows = [
                dict(r) for r in conn.execute("SELECT * FROM closed_trades ORDER BY id ASC").fetchall()
            ]
            sig_rows = [
                dict(r) for r in conn.execute("SELECT * FROM signal_history ORDER BY id ASC").fetchall()
            ]
            event_rows = [
                dict(r) for r in conn.execute("SELECT * FROM market_events ORDER BY event_date ASC, id ASC").fetchall()
            ]
            alert_rows = [
                dict(r) for r in conn.execute("SELECT * FROM alerts_log ORDER BY id ASC").fetchall()
            ]
            meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()

        safe_settings: Dict[str, str] = {}
        for r in meta_rows:
            k = str(r["key"])
            if k in BACKUP_SAFE_SETTING_KEYS:
                safe_settings[k] = str(r["value"])

        return {
            "app": "cs2_alpha",
            "schema_version": "v4",
            "exported_at": int(time.time()),
            "settings": safe_settings,
            "watchlist": watchlist_rows,
            "holding_lots": lots_rows,
            "closed_trades": closed_rows,
            "signal_history": sig_rows,
            "market_events": event_rows,
            "alerts_log": alert_rows,
        }

    def restore_sanitized_backup(
        self,
        payload: Dict[str, Any],
        *,
        auto_backup_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """校验并原子恢复脱敏业务快照，恢复前自动热备当前数据库，同时严格保留本地敏感配置。"""
        if not isinstance(payload, dict):
            raise ValueError("备份数据格式非法：顶层必须为 JSON 对象。")
        if "watchlist" not in payload or "closed_trades" not in payload:
            raise ValueError("备份数据缺少必要的 watchlist 或 closed_trades 字段。")
        for tbl_key in ("watchlist", "holding_lots", "closed_trades", "signal_history", "market_events", "alerts_log"):
            if tbl_key in payload and payload[tbl_key] is not None and not isinstance(payload[tbl_key], list):
                raise ValueError(f"备份字段 {tbl_key} 必须为数组。")

        backup_path = auto_backup_path
        if backup_path is None and str(self.db_path) != ":memory:" and self.db_path.exists():
            backup_path = self.db_path.with_suffix(".db.pre_restore.bak")

        if backup_path is not None and str(self.db_path) != ":memory:" and self.db_path.exists():
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            for sidecar in (backup_path, Path(f"{backup_path}-wal"), Path(f"{backup_path}-shm")):
                if sidecar.exists():
                    sidecar.unlink()
            src_conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            dst_conn = sqlite3.connect(str(backup_path), timeout=30.0)
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
            finally:
                dst_conn.close()
                src_conn.close()

        now = int(time.time())
        watchlist_list = payload.get("watchlist") or []
        lots_list = payload.get("holding_lots") or []
        closed_list = payload.get("closed_trades") or []
        sig_list = payload.get("signal_history") or []
        event_list = payload.get("market_events") or []
        alert_list = payload.get("alerts_log") or []
        settings_map = payload.get("settings") if isinstance(payload.get("settings"), dict) else {}

        with self.connect() as conn:
            conn.execute("DELETE FROM holding_lots")
            conn.execute("DELETE FROM watchlist")
            conn.execute("DELETE FROM closed_trades")
            conn.execute("DELETE FROM signal_history")
            conn.execute("DELETE FROM market_events")
            conn.execute("DELETE FROM alerts_log")

            for w in watchlist_list:
                if not isinstance(w, dict) or not w.get("market_hash_name"):
                    continue
                conn.execute(
                    """
                    INSERT INTO watchlist(
                        id, pool, group_name, label_cn, market_hash_name, special_style,
                        note_ref_price, cost_price, purchased_at, quantity, user_note,
                        alert_low, alert_high, peak_price_since_buy, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _safe_int(w.get("id")),
                        str(w.get("pool") or "watch"),
                        str(w.get("group_name") or ""),
                        str(w.get("label_cn") or w.get("market_hash_name")),
                        str(w.get("market_hash_name")).strip(),
                        str(w.get("special_style") or ""),
                        _safe_float(w.get("note_ref_price")),
                        _safe_float(w.get("cost_price")),
                        _safe_int(w.get("purchased_at")),
                        max(1, _safe_int(w.get("quantity")) or 1),
                        str(w.get("user_note") or ""),
                        _safe_float(w.get("alert_low")),
                        _safe_float(w.get("alert_high")),
                        _safe_float(w.get("peak_price_since_buy")),
                        _safe_int(w.get("created_at")) or now,
                        _safe_int(w.get("updated_at")) or now,
                    ),
                )

            valid_watch_ids = {
                int(r["id"]) for r in conn.execute("SELECT id FROM watchlist").fetchall()
            }
            for l in lots_list:
                if not isinstance(l, dict):
                    continue
                iid = _safe_int(l.get("item_id"))
                cp = _safe_float(l.get("cost_price"))
                if iid not in valid_watch_ids or cp is None or cp <= 0:
                    continue
                qty = max(1, _safe_int(l.get("quantity")) or 1)
                rem = max(0, _safe_int(l.get("remaining_qty")) if l.get("remaining_qty") is not None else qty)
                conn.execute(
                    """
                    INSERT INTO holding_lots(
                        id, item_id, cost_price, quantity, remaining_qty, purchased_at, note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _safe_int(l.get("id")),
                        iid,
                        cp,
                        qty,
                        rem,
                        _safe_int(l.get("purchased_at")) or now,
                        str(l.get("note") or ""),
                        _safe_int(l.get("created_at")) or now,
                        _safe_int(l.get("updated_at")) or now,
                    ),
                )

            self._backfill_holding_lots(conn, now)

            for c in closed_list:
                if not isinstance(c, dict) or not c.get("market_hash_name"):
                    continue
                conn.execute(
                    """
                    INSERT INTO closed_trades(
                        id, source_item_id, lot_id, close_mode, market_hash_name, label_cn, special_style,
                        cost_price, sell_price, quantity, fee_rate,
                        net_proceeds_unit, net_pnl_unit, net_pnl_total, net_return_pct,
                        purchased_at, closed_at, hold_days, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _safe_int(c.get("id")),
                        _safe_int(c.get("source_item_id")),
                        _safe_int(c.get("lot_id")),
                        str(c.get("close_mode") or "fifo"),
                        str(c.get("market_hash_name")),
                        str(c.get("label_cn") or c.get("market_hash_name")),
                        str(c.get("special_style") or ""),
                        _safe_float(c.get("cost_price")) or 0.0,
                        _safe_float(c.get("sell_price")) or 0.0,
                        max(1, _safe_int(c.get("quantity")) or 1),
                        _safe_float(c.get("fee_rate")) if _safe_float(c.get("fee_rate")) is not None else 0.02,
                        _safe_float(c.get("net_proceeds_unit")) or 0.0,
                        _safe_float(c.get("net_pnl_unit")) or 0.0,
                        _safe_float(c.get("net_pnl_total")) or 0.0,
                        _safe_float(c.get("net_return_pct")) or 0.0,
                        _safe_int(c.get("purchased_at")) or now,
                        _safe_int(c.get("closed_at")) or now,
                        _safe_float(c.get("hold_days")) or 0.0,
                        str(c.get("note") or ""),
                        _safe_int(c.get("created_at")) or now,
                    ),
                )

            for s in sig_list:
                if not isinstance(s, dict) or not s.get("market_hash_name") or not s.get("signal_date"):
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO signal_history(
                        id, signal_date, signal_ts, market_hash_name, special_style, label_cn,
                        horizon, signal_tier, signal_label, total_score, entry_price,
                        buy_low, buy_high, t1_price, stop_loss, fee_rate, cro_vetoed,
                        ret_7d_net_pct, ret_14d_net_pct, evaluated_7d_at, evaluated_14d_at,
                        touched_buy_zone_7d, buy_zone_touch_ts, buy_zone_touch_price,
                        sim_buy_zone_ret_7d_pct, sim_buy_zone_ret_14d_pct, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _safe_int(s.get("id")),
                        str(s.get("signal_date")),
                        _safe_int(s.get("signal_ts")) or now,
                        str(s.get("market_hash_name")),
                        str(s.get("special_style") or ""),
                        str(s.get("label_cn") or s.get("market_hash_name")),
                        str(s.get("horizon") or "swing"),
                        str(s.get("signal_tier") or "watch"),
                        str(s.get("signal_label") or ""),
                        _safe_float(s.get("total_score")) or 0.0,
                        _safe_float(s.get("entry_price")) or 0.0,
                        _safe_float(s.get("buy_low")),
                        _safe_float(s.get("buy_high")),
                        _safe_float(s.get("t1_price")),
                        _safe_float(s.get("stop_loss")),
                        _safe_float(s.get("fee_rate")) if _safe_float(s.get("fee_rate")) is not None else 0.02,
                        1 if s.get("cro_vetoed") else 0,
                        _safe_float(s.get("ret_7d_net_pct")),
                        _safe_float(s.get("ret_14d_net_pct")),
                        _safe_int(s.get("evaluated_7d_at")),
                        _safe_int(s.get("evaluated_14d_at")),
                        _safe_int(s.get("touched_buy_zone_7d")),
                        _safe_int(s.get("buy_zone_touch_ts")),
                        _safe_float(s.get("buy_zone_touch_price")),
                        _safe_float(s.get("sim_buy_zone_ret_7d_pct")),
                        _safe_float(s.get("sim_buy_zone_ret_14d_pct")),
                        _safe_int(s.get("created_at")) or now,
                    ),
                )

            for ev in event_list:
                if not isinstance(ev, dict) or not ev.get("event_date") or not ev.get("title"):
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO market_events(
                        id, event_date, title, category, impact_note, is_builtin, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _safe_int(ev.get("id")),
                        str(ev.get("event_date")),
                        str(ev.get("title")),
                        str(ev.get("category") or "custom"),
                        str(ev.get("impact_note") or ""),
                        1 if ev.get("is_builtin") else 0,
                        _safe_int(ev.get("created_at")) or now,
                    ),
                )

            for al in alert_list:
                if not isinstance(al, dict) or not al.get("alert_type"):
                    continue
                conn.execute(
                    """
                    INSERT INTO alerts_log(
                        id, item_id, alert_type, title, detail, dedup_key,
                        webhook_status, webhook_attempts, webhook_error, created_at, is_read
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _safe_int(al.get("id")),
                        _safe_int(al.get("item_id")),
                        str(al.get("alert_type")),
                        str(al.get("title") or ""),
                        str(al.get("detail") or ""),
                        str(al.get("dedup_key") or ""),
                        str(al.get("webhook_status") or "sent"),
                        _safe_int(al.get("webhook_attempts")) or 0,
                        str(al.get("webhook_error") or ""),
                        _safe_int(al.get("created_at")) or now,
                        1 if al.get("is_read") else 0,
                    ),
                )

            for sk, sv in settings_map.items():
                if sk in BACKUP_SAFE_SETTING_KEYS and sv is not None:
                    conn.execute(
                        """
                        INSERT INTO meta(key, value, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                        """,
                        (sk, str(sv), now),
                    )

            restored_counts = {
                "watchlist": int(conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0]),
                "holding_lots": int(conn.execute("SELECT COUNT(*) FROM holding_lots").fetchone()[0]),
                "closed_trades": int(conn.execute("SELECT COUNT(*) FROM closed_trades").fetchone()[0]),
                "signal_history": int(conn.execute("SELECT COUNT(*) FROM signal_history").fetchone()[0]),
                "market_events": int(conn.execute("SELECT COUNT(*) FROM market_events").fetchone()[0]),
                "alerts_log": int(conn.execute("SELECT COUNT(*) FROM alerts_log").fetchone()[0]),
            }
            self._bump_write_version(conn)

        return {
            "ok": True,
            "pre_restore_backup": str(backup_path) if backup_path else None,
            "restored_counts": restored_counts,
        }

