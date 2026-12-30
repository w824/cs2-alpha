"""观察/持仓池、多批次持仓（holding_lots）与已平仓复盘账本仓库 Mixin。"""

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


class WatchlistRepoMixin:
    """观察/持仓池、多批次持仓（holding_lots）与已平仓复盘账本仓库 Mixin。"""

    def upsert_watchlist_item(
        self,
        *,
        pool: str = "watch",
        group_name: str = "",
        label_cn: str,
        market_hash_name: str,
        special_style: str = "",
        note_ref_price: Optional[float] = None,
        cost_price: Optional[float] = None,
        purchased_at: Optional[int] = None,
        quantity: int = 1,
        user_note: str = "",
        alert_low: Optional[float] = None,
        alert_high: Optional[float] = None,
    ) -> int:
        now = int(time.time())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO watchlist(
                    pool, group_name, label_cn, market_hash_name, special_style,
                    note_ref_price, cost_price, purchased_at, quantity, user_note,
                    alert_low, alert_high, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pool, market_hash_name, special_style) DO UPDATE SET
                    group_name = CASE WHEN excluded.group_name != '' THEN excluded.group_name ELSE watchlist.group_name END,
                    label_cn = CASE WHEN excluded.label_cn != '' THEN excluded.label_cn ELSE watchlist.label_cn END,
                    note_ref_price = COALESCE(excluded.note_ref_price, watchlist.note_ref_price),
                    cost_price = COALESCE(excluded.cost_price, watchlist.cost_price),
                    purchased_at = COALESCE(excluded.purchased_at, watchlist.purchased_at),
                    quantity = COALESCE(excluded.quantity, watchlist.quantity),
                    user_note = CASE WHEN excluded.user_note != '' THEN excluded.user_note ELSE watchlist.user_note END,
                    alert_low = COALESCE(excluded.alert_low, watchlist.alert_low),
                    alert_high = COALESCE(excluded.alert_high, watchlist.alert_high),
                    updated_at = excluded.updated_at
                """,
                (
                    pool,
                    group_name or "",
                    label_cn,
                    market_hash_name,
                    special_style or "",
                    note_ref_price,
                    cost_price,
                    purchased_at,
                    quantity,
                    user_note or "",
                    alert_low,
                    alert_high,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id, cost_price, quantity, purchased_at, user_note FROM watchlist WHERE pool = ? AND market_hash_name = ? AND special_style = ?",
                (pool, market_hash_name, special_style or ""),
            ).fetchone()
            item_id = int(row["id"])
            if pool == "holding" and row["cost_price"] is not None and float(row["cost_price"]) > 0 and int(row["quantity"] or 0) >= 1:
                active_lots = conn.execute(
                    "SELECT id FROM holding_lots WHERE item_id = ? AND remaining_qty > 0 ORDER BY purchased_at ASC, id ASC",
                    (item_id,),
                ).fetchall()
                eff_qty = max(1, int(row["quantity"] or 1))
                eff_ts = _safe_int(row["purchased_at"]) or now
                if not active_lots:
                    conn.execute(
                        """
                        INSERT INTO holding_lots(
                            item_id, cost_price, quantity, remaining_qty, purchased_at, note, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (item_id, float(row["cost_price"]), eff_qty, eff_qty, eff_ts, str(row["user_note"] or "初始建仓"), now, now),
                    )
                elif len(active_lots) == 1 and cost_price is not None:
                    conn.execute(
                        """
                        UPDATE holding_lots
                        SET cost_price = ?, quantity = ?, remaining_qty = ?, purchased_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (float(row["cost_price"]), eff_qty, eff_qty, eff_ts, now, int(active_lots[0]["id"])),
                    )
            self._bump_write_version(conn)
            return item_id

    def list_watchlist(self, pool: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            if pool:
                rows = conn.execute(
                    "SELECT * FROM watchlist WHERE pool = ? ORDER BY id ASC", (pool,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM watchlist ORDER BY pool ASC, id ASC").fetchall()
            return [dict(r) for r in rows]

    def get_watchlist_item(self, item_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM watchlist WHERE id = ?", (item_id,)).fetchone()
            return dict(row) if row else None

    def update_watchlist_item(self, item_id: int, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed = {
            "pool",
            "group_name",
            "label_cn",
            "special_style",
            "note_ref_price",
            "cost_price",
            "purchased_at",
            "quantity",
            "user_note",
            "alert_low",
            "alert_high",
            "peak_price_since_buy",
        }
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not clean:
            return self.get_watchlist_item(item_id)
        now = int(time.time())
        clean["updated_at"] = now
        set_clause = ", ".join(f"{k} = ?" for k in clean)
        params = list(clean.values()) + [item_id]
        with self.connect() as conn:
            conn.execute(f"UPDATE watchlist SET {set_clause} WHERE id = ?", params)
            if any(k in clean for k in ("cost_price", "quantity", "purchased_at", "pool")):
                row = conn.execute("SELECT * FROM watchlist WHERE id = ?", (item_id,)).fetchone()
                if row and row["pool"] == "holding" and row["cost_price"] and float(row["cost_price"]) > 0 and int(row["quantity"] or 0) >= 1:
                    active_lots = conn.execute(
                        "SELECT id FROM holding_lots WHERE item_id = ? AND remaining_qty > 0 ORDER BY purchased_at ASC, id ASC",
                        (item_id,),
                    ).fetchall()
                    eff_qty = max(1, int(row["quantity"] or 1))
                    eff_ts = _safe_int(row["purchased_at"]) or _safe_int(row["created_at"]) or now
                    if not active_lots:
                        conn.execute(
                            """
                            INSERT INTO holding_lots(
                                item_id, cost_price, quantity, remaining_qty, purchased_at, note, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (item_id, float(row["cost_price"]), eff_qty, eff_qty, eff_ts, str(row["user_note"] or "初始建仓"), now, now),
                        )
                    elif len(active_lots) == 1:
                        conn.execute(
                            """
                            UPDATE holding_lots
                            SET cost_price = ?, quantity = ?, remaining_qty = ?, purchased_at = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (float(row["cost_price"]), eff_qty, eff_qty, eff_ts, now, int(active_lots[0]["id"])),
                        )
            self._bump_write_version(conn)
        return self.get_watchlist_item(item_id)

    def convert_watch_to_holding(
        self,
        item_id: int,
        cost_price: float,
        purchased_at: Optional[int] = None,
        quantity: int = 1,
        user_note: Optional[str] = None,
        add_as_lot: bool = False,
    ) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            item = self.get_watchlist_item(item_id)
            if not item:
                return None
            ts = int(purchased_at or time.time())
            now = int(time.time())
            existing = conn.execute(
                "SELECT id FROM watchlist WHERE pool = 'holding' AND market_hash_name = ? AND special_style = ?",
                (item["market_hash_name"], item["special_style"]),
            ).fetchone()
            if existing:
                hid = int(existing["id"])
                if add_as_lot:
                    self._ensure_item_has_lots(conn, hid, now)
                    conn.execute(
                        """
                        INSERT INTO holding_lots(
                            item_id, cost_price, quantity, remaining_qty, purchased_at, note, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (hid, float(cost_price), max(1, int(quantity)), max(1, int(quantity)), ts, str(user_note or "追加建仓"), now, now),
                    )
                    self._sync_holding_summary_from_lots(conn, hid, now)
                    if user_note is not None:
                        conn.execute("UPDATE watchlist SET user_note = ?, updated_at = ? WHERE id = ?", (user_note, now, hid))
                    self._bump_write_version(conn)
                    return self.get_watchlist_item(hid)
                conn.execute(
                    """
                    UPDATE watchlist SET cost_price = ?, purchased_at = ?, quantity = ?,
                        user_note = COALESCE(?, user_note), updated_at = ?
                    WHERE id = ?
                    """,
                    (cost_price, ts, quantity, user_note, now, hid),
                )
                conn.execute("DELETE FROM holding_lots WHERE item_id = ?", (hid,))
                conn.execute(
                    """
                    INSERT INTO holding_lots(
                        item_id, cost_price, quantity, remaining_qty, purchased_at, note, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (hid, float(cost_price), max(1, int(quantity)), max(1, int(quantity)), ts, str(user_note or "初始建仓"), now, now),
                )
                self._bump_write_version(conn)
                return self.get_watchlist_item(hid)
            new_id = self.upsert_watchlist_item(
                pool="holding",
                group_name=item["group_name"] or "我的持仓",
                label_cn=item["label_cn"],
                market_hash_name=item["market_hash_name"],
                special_style=item["special_style"],
                note_ref_price=item["note_ref_price"],
                cost_price=cost_price,
                purchased_at=ts,
                quantity=quantity,
                user_note=user_note if user_note is not None else item["user_note"],
            )
            return self.get_watchlist_item(new_id)

    def _ensure_item_has_lots(
        self,
        conn: sqlite3.Connection,
        item_id: int,
        now_ts: Optional[int] = None,
    ) -> List[sqlite3.Row]:
        """若持仓主表有库存但尚无活跃批次，则自动补建初始批次。"""
        now = int(now_ts or time.time())
        lots = conn.execute(
            """
            SELECT * FROM holding_lots
            WHERE item_id = ? AND remaining_qty > 0
            ORDER BY purchased_at ASC, id ASC
            """,
            (int(item_id),),
        ).fetchall()
        if lots:
            return lots
        row = conn.execute("SELECT * FROM watchlist WHERE id = ?", (int(item_id),)).fetchone()
        if not row or row["pool"] != "holding":
            return []
        cost_val = _safe_float(row["cost_price"])
        qty_val = _safe_int(row["quantity"])
        if cost_val is None or cost_val <= 0 or qty_val is None or qty_val < 1:
            return []
        p_at = _safe_int(row["purchased_at"]) or _safe_int(row["created_at"]) or now
        conn.execute(
            """
            INSERT INTO holding_lots(
                item_id, cost_price, quantity, remaining_qty, purchased_at, note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (int(item_id), cost_val, qty_val, qty_val, p_at, str(row["user_note"] or "初始建仓"), now, now),
        )
        return conn.execute(
            """
            SELECT * FROM holding_lots
            WHERE item_id = ? AND remaining_qty > 0
            ORDER BY purchased_at ASC, id ASC
            """,
            (int(item_id),),
        ).fetchall()

    def _sync_holding_summary_from_lots(
        self,
        conn: sqlite3.Connection,
        item_id: int,
        now_ts: Optional[int] = None,
    ) -> int:
        """根据活跃批次汇总回写 watchlist 的 quantity、加权平均 cost_price 与最早 purchased_at；若剩余为 0 则删除主表条目。"""
        now = int(now_ts or time.time())
        lots = conn.execute(
            """
            SELECT cost_price, remaining_qty, purchased_at
            FROM holding_lots
            WHERE item_id = ? AND remaining_qty > 0
            ORDER BY purchased_at ASC, id ASC
            """,
            (int(item_id),),
        ).fetchall()
        total_qty = sum(int(r["remaining_qty"]) for r in lots)
        if total_qty <= 0:
            conn.execute("DELETE FROM watchlist WHERE id = ?", (int(item_id),))
            return 0
        total_cost = sum(float(r["cost_price"]) * int(r["remaining_qty"]) for r in lots)
        avg_cost = round(total_cost / total_qty, 2)
        earliest_ts = min(int(r["purchased_at"]) for r in lots)
        conn.execute(
            """
            UPDATE watchlist
            SET quantity = ?, cost_price = ?, purchased_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (total_qty, avg_cost, earliest_ts, now, int(item_id)),
        )
        return total_qty

    def list_holding_lots(
        self,
        item_id: Optional[int] = None,
        active_only: bool = True,
    ) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            if item_id is not None:
                self._ensure_item_has_lots(conn, int(item_id))
                cond = "item_id = ? AND remaining_qty > 0" if active_only else "item_id = ?"
                rows = conn.execute(
                    f"SELECT * FROM holding_lots WHERE {cond} ORDER BY purchased_at ASC, id ASC",
                    (int(item_id),),
                ).fetchall()
            else:
                self._backfill_holding_lots(conn)
                cond = "remaining_qty > 0" if active_only else "1=1"
                rows = conn.execute(
                    f"SELECT * FROM holding_lots WHERE {cond} ORDER BY item_id ASC, purchased_at ASC, id ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def add_holding_lot(
        self,
        item_id: int,
        *,
        cost_price: float,
        quantity: int = 1,
        purchased_at: Optional[int] = None,
        note: str = "",
    ) -> Dict[str, Any]:
        cost_val = _safe_float(cost_price)
        if cost_val is None or cost_val <= 0:
            raise ValueError("批次买入成本 cost_price 必须大于 0。")
        if isinstance(quantity, bool) or (isinstance(quantity, float) and not quantity.is_integer()):
            raise ValueError("批次数量 quantity 必须是正整数。")
        qty_val = _safe_int(quantity)
        if qty_val is None or qty_val < 1:
            raise ValueError("批次数量 quantity 必须 >= 1。")
        if purchased_at is not None:
            if isinstance(purchased_at, bool) or (isinstance(purchased_at, float) and not purchased_at.is_integer()):
                raise ValueError("买入时间 purchased_at 必须是正整数时间戳。")
            p_at = _safe_int(purchased_at)
            if p_at is None or p_at <= 0:
                raise ValueError("买入时间 purchased_at 必须是正整数时间戳。")
        else:
            p_at = int(time.time())

        now = int(time.time())
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM watchlist WHERE id = ?", (int(item_id),)).fetchone()
            if not row:
                raise LookupError(f"未找到 ID={item_id} 的持仓条目。")
            if row["pool"] != "holding":
                raise ValueError("仅持仓池 (holding) 条目支持追加分批持仓记录。")

            self._ensure_item_has_lots(conn, int(item_id), now)
            cur = conn.execute(
                """
                INSERT INTO holding_lots(
                    item_id, cost_price, quantity, remaining_qty, purchased_at, note, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (int(item_id), round(cost_val, 2), qty_val, qty_val, p_at, str(note or ""), now, now),
            )
            lot_row = conn.execute("SELECT * FROM holding_lots WHERE id = ?", (cur.lastrowid,)).fetchone()
            self._sync_holding_summary_from_lots(conn, int(item_id), now)
            item_row = conn.execute("SELECT * FROM watchlist WHERE id = ?", (int(item_id),)).fetchone()
            self._bump_write_version(conn)
        return {
            "lot": dict(lot_row),
            "item": dict(item_row) if item_row else None,
        }

    def delete_holding_lot(self, item_id: int, lot_id: int) -> Dict[str, Any]:
        now = int(time.time())
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM watchlist WHERE id = ?", (int(item_id),)).fetchone()
            if not row:
                raise LookupError(f"未找到 ID={item_id} 的持仓条目。")
            if row["pool"] != "holding":
                raise ValueError("仅持仓池 (holding) 条目支持管理分批记录。")
            lot = conn.execute(
                "SELECT * FROM holding_lots WHERE id = ? AND item_id = ?",
                (int(lot_id), int(item_id)),
            ).fetchone()
            if not lot:
                raise LookupError(f"未找到属于持仓 ID={item_id} 的批次 ID={lot_id}。")

            conn.execute("DELETE FROM holding_lots WHERE id = ?", (int(lot_id),))
            rem_qty = self._sync_holding_summary_from_lots(conn, int(item_id), now)
            item_row = conn.execute("SELECT * FROM watchlist WHERE id = ?", (int(item_id),)).fetchone()
            self._bump_write_version(conn)
        return {
            "deleted_lot_id": int(lot_id),
            "remaining_quantity": rem_qty,
            "deleted_holding": rem_qty <= 0,
            "item": dict(item_row) if item_row else None,
        }

    def delete_watchlist_item(self, item_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM watchlist WHERE id = ?", (item_id,))
            if cur.rowcount > 0:
                self._bump_write_version(conn)
                return True
            return False

    def batch_delete_watchlist_items(self, item_ids: List[int]) -> int:
        clean_ids = list(dict.fromkeys(int(i) for i in (item_ids or [])))
        if not clean_ids:
            return 0
        deleted = 0
        with self.connect() as conn:
            for idx in range(0, len(clean_ids), 400):
                chunk = clean_ids[idx : idx + 400]
                placeholders = ", ".join("?" for _ in chunk)
                cur = conn.execute(f"DELETE FROM watchlist WHERE id IN ({placeholders})", chunk)
                deleted += int(cur.rowcount or 0)
            if deleted > 0:
                self._bump_write_version(conn)
        return deleted

    def batch_update_watchlist_group(self, item_ids: List[int], group_name: str) -> int:
        clean_ids = list(dict.fromkeys(int(i) for i in (item_ids or [])))
        if not clean_ids:
            return 0
        now = int(time.time())
        grp = str(group_name or "").strip()
        updated = 0
        with self.connect() as conn:
            for idx in range(0, len(clean_ids), 400):
                chunk = clean_ids[idx : idx + 400]
                placeholders = ", ".join("?" for _ in chunk)
                cur = conn.execute(
                    f"UPDATE watchlist SET group_name = ?, updated_at = ? WHERE id IN ({placeholders})",
                    [grp, now] + chunk,
                )
                updated += int(cur.rowcount or 0)
            if updated > 0:
                self._bump_write_version(conn)
        return updated

    def record_closed_trade_and_update_holding(
        self,
        item_id: int,
        sell_price: float,
        quantity: Optional[int] = None,
        closed_at: Optional[int] = None,
        fee_rate: Optional[float] = None,
        note: str = "",
        lot_id: Optional[int] = None,
        close_mode: str = "fifo",
    ) -> Dict[str, Any]:
        sell_val = _safe_float(sell_price)
        if sell_val is None or sell_val <= 0:
            raise ValueError("卖出价格 sell_price 必须大于 0。")

        if quantity is not None:
            if isinstance(quantity, bool) or (isinstance(quantity, float) and not quantity.is_integer()):
                raise ValueError("平仓数量 quantity 必须是正整数。")
            req_qty = _safe_int(quantity)
            if req_qty is None or req_qty < 1:
                raise ValueError("平仓数量 quantity 必须 >= 1。")
        else:
            req_qty = None

        if closed_at is not None:
            if isinstance(closed_at, bool) or (isinstance(closed_at, float) and not closed_at.is_integer()):
                raise ValueError("平仓时间 closed_at 必须是正整数时间戳。")
            req_closed_at = _safe_int(closed_at)
            if req_closed_at is None or req_closed_at <= 0:
                raise ValueError("平仓时间 closed_at 必须是正整数时间戳。")
        else:
            req_closed_at = None

        if fee_rate is not None:
            eff_fee = _safe_float(fee_rate)
            if eff_fee is None or not (0.0 <= eff_fee < 1.0):
                raise ValueError("卖出费率 fee_rate 必须位于 [0, 1) 区间内。")
        else:
            eff_fee = None

        mode = str(close_mode or "fifo").strip().lower()
        if lot_id is not None:
            mode = "lot"
        if mode not in ("fifo", "avg", "lot"):
            raise ValueError("平仓模式 close_mode 仅支持 fifo、avg 或 lot。")

        now = int(time.time())
        eff_closed_at = req_closed_at if req_closed_at is not None else now

        with self.connect() as conn:
            row = conn.execute("SELECT * FROM watchlist WHERE id = ?", (int(item_id),)).fetchone()
            if not row:
                raise LookupError(f"未找到 ID={item_id} 的持仓条目。")
            if row["pool"] != "holding":
                raise ValueError("仅持仓池 (holding) 条目支持平仓结算。")

            cost_price_main = _safe_float(row["cost_price"])
            if cost_price_main is None or cost_price_main <= 0:
                raise ValueError("持仓成本 cost_price 必须大于 0。")

            holding_qty = _safe_int(row["quantity"])
            if holding_qty is None or holding_qty < 1:
                raise ValueError("当前持仓数量异常，无法执行平仓。")

            active_lots = self._ensure_item_has_lots(conn, int(item_id), now)

            if eff_fee is None:
                meta_row = conn.execute("SELECT value FROM meta WHERE key = 'fee_rate'").fetchone()
                meta_fee = _safe_float(meta_row["value"]) if meta_row else None
                eff_fee = meta_fee if (meta_fee is not None and 0.0 <= meta_fee < 1.0) else 0.02

            fee_cap_row = conn.execute("SELECT value FROM meta WHERE key = 'fee_cap_cny'").fetchone()
            fee_cap_val = _safe_float(fee_cap_row["value"]) if fee_cap_row else None
            raw_unit_fee = sell_val * eff_fee
            unit_fee = min(raw_unit_fee, fee_cap_val) if (fee_cap_val is not None and fee_cap_val > 0.0) else raw_unit_fee
            net_proceeds_unit = round(sell_val - unit_fee, 2)

            allocations: List[Tuple[Optional[int], float, int, int, str]] = []
            if mode == "lot":
                assert lot_id is not None
                target_lot = None
                for l in active_lots:
                    if int(l["id"]) == int(lot_id):
                        target_lot = l
                        break
                if target_lot is None:
                    raise LookupError(f"未找到属于持仓 ID={item_id} 的活跃批次 ID={lot_id}。")
                lot_rem = int(target_lot["remaining_qty"])
                sell_qty = lot_rem if req_qty is None else req_qty
                if sell_qty < 1 or sell_qty > lot_rem:
                    raise ValueError(f"批次 ID={lot_id} 可平仓数量必须在 1 ~ {lot_rem} 之间。")
                lot_purchased = _safe_int(target_lot["purchased_at"]) or eff_closed_at
                if eff_closed_at < lot_purchased:
                    raise ValueError("平仓时间 closed_at 不能早于目标批次买入时间 purchased_at。")
                allocations.append((int(target_lot["id"]), float(target_lot["cost_price"]), sell_qty, lot_purchased, "lot"))
                conn.execute(
                    "UPDATE holding_lots SET remaining_qty = remaining_qty - ?, updated_at = ? WHERE id = ?",
                    (sell_qty, now, int(target_lot["id"])),
                )
            elif mode == "avg":
                sell_qty = holding_qty if req_qty is None else req_qty
                if sell_qty < 1 or sell_qty > holding_qty:
                    raise ValueError(f"平仓数量必须在 1 ~ {holding_qty} 之间。")
                if active_lots:
                    total_l_qty = sum(int(l["remaining_qty"]) for l in active_lots)
                    avg_cost = round(sum(float(l["cost_price"]) * int(l["remaining_qty"]) for l in active_lots) / max(1, total_l_qty), 2)
                    earliest_purchased = min(int(l["purchased_at"]) for l in active_lots)
                else:
                    avg_cost = cost_price_main
                    earliest_purchased = _safe_int(row["purchased_at"]) or _safe_int(row["created_at"]) or eff_closed_at
                if eff_closed_at < earliest_purchased:
                    raise ValueError("平仓时间 closed_at 不能早于买入时间 purchased_at。")
                allocations.append((None, avg_cost, sell_qty, earliest_purchased, "avg"))
                rem_deduct = sell_qty
                for l in active_lots:
                    if rem_deduct <= 0:
                        break
                    take = min(rem_deduct, int(l["remaining_qty"]))
                    conn.execute(
                        "UPDATE holding_lots SET remaining_qty = remaining_qty - ?, updated_at = ? WHERE id = ?",
                        (take, now, int(l["id"])),
                    )
                    rem_deduct -= take
            else:
                # FIFO 先进先出按批次真实成本分别结算
                sell_qty = holding_qty if req_qty is None else req_qty
                if sell_qty < 1 or sell_qty > holding_qty:
                    raise ValueError(f"平仓数量必须在 1 ~ {holding_qty} 之间。")
                if not active_lots:
                    p_at = _safe_int(row["purchased_at"]) or _safe_int(row["created_at"]) or eff_closed_at
                    if eff_closed_at < p_at:
                        raise ValueError("平仓时间 closed_at 不能早于买入时间 purchased_at。")
                    allocations.append((None, cost_price_main, sell_qty, p_at, "fifo"))
                else:
                    rem_to_sell = sell_qty
                    for l in active_lots:
                        if rem_to_sell <= 0:
                            break
                        take = min(rem_to_sell, int(l["remaining_qty"]))
                        if take <= 0:
                            continue
                        lot_p = _safe_int(l["purchased_at"]) or eff_closed_at
                        if eff_closed_at < lot_p:
                            raise ValueError("平仓时间 closed_at 不能早于对应批次买入时间 purchased_at。")
                        allocations.append((int(l["id"]), float(l["cost_price"]), take, lot_p, "fifo"))
                        conn.execute(
                            "UPDATE holding_lots SET remaining_qty = remaining_qty - ?, updated_at = ? WHERE id = ?",
                            (take, now, int(l["id"])),
                        )
                        rem_to_sell -= take

            trades: List[Dict[str, Any]] = []
            for alloc_lot_id, alloc_cost, alloc_qty, alloc_purchased_at, alloc_mode in allocations:
                net_pnl_unit = round(net_proceeds_unit - alloc_cost, 2)
                net_pnl_total = round(net_pnl_unit * alloc_qty, 2)
                net_return_pct = round((net_proceeds_unit - alloc_cost) / alloc_cost * 100.0, 2)
                hold_days = round(max(0, eff_closed_at - alloc_purchased_at) / 86400.0, 2)
                if net_pnl_unit == 0.0:
                    net_pnl_unit = 0.0
                if net_pnl_total == 0.0:
                    net_pnl_total = 0.0
                if net_return_pct == 0.0:
                    net_return_pct = 0.0

                cur = conn.execute(
                    """
                    INSERT INTO closed_trades(
                        source_item_id, lot_id, close_mode, market_hash_name, label_cn, special_style,
                        cost_price, sell_price, quantity, fee_rate,
                        net_proceeds_unit, net_pnl_unit, net_pnl_total, net_return_pct,
                        purchased_at, closed_at, hold_days, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(row["id"]),
                        alloc_lot_id,
                        alloc_mode,
                        row["market_hash_name"],
                        row["label_cn"],
                        row["special_style"] or "",
                        alloc_cost,
                        sell_val,
                        alloc_qty,
                        eff_fee,
                        net_proceeds_unit,
                        net_pnl_unit,
                        net_pnl_total,
                        net_return_pct,
                        alloc_purchased_at,
                        eff_closed_at,
                        hold_days,
                        str(note or ""),
                        now,
                    ),
                )
                tr_row = conn.execute("SELECT * FROM closed_trades WHERE id = ?", (cur.lastrowid,)).fetchone()
                if tr_row:
                    trades.append(dict(tr_row))

            remaining_qty = self._sync_holding_summary_from_lots(conn, int(item_id), now)
            self._bump_write_version(conn)

        total_qty = sum(int(t["quantity"]) for t in trades)
        total_pnl = round(sum(float(t["net_pnl_total"]) for t in trades), 2)
        total_cost = sum(float(t["cost_price"]) * int(t["quantity"]) for t in trades)
        avg_cost_closed = round(total_cost / total_qty, 2) if total_qty > 0 else 0.0
        summary = {
            "close_mode": mode,
            "trades_count": len(trades),
            "total_quantity": total_qty,
            "total_net_pnl": 0.0 if total_pnl == 0.0 else total_pnl,
            "avg_cost_price": avg_cost_closed,
        }
        return {
            "trade": trades[0],
            "trades": trades,
            "summary": summary,
            "remaining_quantity": remaining_qty,
        }

    def list_closed_trades(self, limit: int = 500) -> List[Dict[str, Any]]:
        lim = max(1, int(limit))
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM closed_trades ORDER BY closed_at DESC, id DESC LIMIT ?",
                (lim,),
            ).fetchall()
            return [dict(r) for r in rows]

