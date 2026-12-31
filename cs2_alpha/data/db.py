"""SQLite 本地存储与缓存管理模块（WAL 模式、线程连接复用、重入事务与领域仓库聚合）。"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from cs2_alpha.data.repos import (
    BackupRepoMixin,
    CatalogRepoMixin,
    MarketRepoMixin,
    OpsRepoMixin,
    WatchlistRepoMixin,
)
from cs2_alpha.data.repos._common import (
    BACKUP_SAFE_SETTING_KEYS,
    BASE_DIR,
    BUILTIN_MARKET_EVENTS,
    DEFAULT_DB_PATH,
    DEFAULT_SETTINGS,
    TZ_CN,
    _FTS_TOKEN_RE,
    _safe_float,
    _safe_int,
)


class Database(
    CatalogRepoMixin,
    WatchlistRepoMixin,
    MarketRepoMixin,
    OpsRepoMixin,
    BackupRepoMixin,
):
    """封装 SQLite 连接池（per-thread 复用与可重入事务）、Schema 迁移及各业务领域仓库。"""

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._all_conns: List[sqlite3.Connection] = []
        self._active_conns: Set[sqlite3.Connection] = set()
        self._write_version_lock = threading.Lock()
        self._write_version: int = 0
        self._fts5_available: bool = False
        self.init_schema()
        self._sync_write_version_from_db()

    def _get_or_create_conn(self) -> sqlite3.Connection:
        """获取当前线程复用的 SQLite 连接；若尚未创建或已关闭则新建。"""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            with self._conn_lock:
                if conn not in self._active_conns:
                    conn = None
                    self._local.conn = None
                    self._local.tx_depth = 0
        if conn is None:
            # 每线程独占连接，但关闭 check_same_thread 限制以便 close() 可从任意线程统一清理句柄
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with self._conn_lock:
                self._all_conns.append(conn)
                self._active_conns.add(conn)
            self._local.conn = conn
            self._local.tx_depth = 0
        return conn

    @contextmanager
    def connect(self) -> Iterable[sqlite3.Connection]:
        """可重入事务上下文：嵌套调用复用同线程连接，仅最外层统一提交或回滚。"""
        conn = self._get_or_create_conn()
        depth = int(getattr(self._local, "tx_depth", 0) or 0)
        self._local.tx_depth = depth + 1
        try:
            yield conn
            if depth == 0:
                conn.commit()
        except Exception:
            if depth == 0:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            self._local.tx_depth = depth

    def close(self) -> None:
        """安全关闭所有线程已打开的 SQLite 连接句柄，兼容测试清理与优雅停机。"""
        with self._conn_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
            self._active_conns.clear()
        self._local.conn = None
        self._local.tx_depth = 0
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @staticmethod
    def _ensure_columns(
        conn: sqlite3.Connection,
        table_name: str,
        columns: List[Tuple[str, str]],
    ) -> None:
        """基于 PRAGMA table_info 幂等补齐新增列。"""
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        existing = {str(r["name"]) for r in rows}
        for col_name, col_def in columns:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")

    def init_schema(self) -> None:
        """严格按三段式初始化与平滑迁移 Schema：建表 -> 补列 -> 依赖新列的索引与 FTS5。"""
        with self.connect() as conn:
            # 阶段 1：启用 WAL 并创建基础表及不依赖新列的初始索引
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS items_catalog (
                    market_hash_name TEXT PRIMARY KEY,
                    cn_name TEXT NOT NULL DEFAULT '',
                    weapon TEXT NOT NULL DEFAULT '',
                    skin_cn TEXT NOT NULL DEFAULT '',
                    wear_cn TEXT NOT NULL DEFAULT '',
                    is_stattrak INTEGER NOT NULL DEFAULT 0,
                    is_souvenir INTEGER NOT NULL DEFAULT 0,
                    platforms_json TEXT NOT NULL DEFAULT '[]',
                    updated_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_catalog_cn ON items_catalog(cn_name);

                CREATE TABLE IF NOT EXISTS watchlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pool TEXT NOT NULL DEFAULT 'watch',
                    group_name TEXT NOT NULL DEFAULT '',
                    label_cn TEXT NOT NULL,
                    market_hash_name TEXT NOT NULL,
                    special_style TEXT NOT NULL DEFAULT '',
                    note_ref_price REAL,
                    cost_price REAL,
                    purchased_at INTEGER,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    user_note TEXT NOT NULL DEFAULT '',
                    alert_low REAL,
                    alert_high REAL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(pool, market_hash_name, special_style)
                );

                CREATE TABLE IF NOT EXISTS kline_cache (
                    market_hash_name TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    granularity TEXT NOT NULL,
                    special_style TEXT NOT NULL DEFAULT '',
                    summary_json TEXT NOT NULL DEFAULT '{}',
                    points_json TEXT NOT NULL DEFAULT '[]',
                    fetched_at INTEGER NOT NULL,
                    PRIMARY KEY (market_hash_name, platform, granularity, special_style)
                );

                CREATE TABLE IF NOT EXISTS broad_cache (
                    key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    fetched_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS price_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    market_hash_name TEXT NOT NULL,
                    avg_7d_json TEXT NOT NULL DEFAULT '{}',
                    platforms_json TEXT NOT NULL DEFAULT '[]',
                    youpin_sell REAL,
                    youpin_sell_cnt INTEGER,
                    youpin_bid REAL,
                    youpin_bid_cnt INTEGER,
                    buff_sell REAL,
                    buff_sell_cnt INTEGER,
                    total_cn_sell_cnt INTEGER,
                    captured_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_snapshots_item_time
                    ON price_snapshots(market_hash_name, captured_at DESC);

                CREATE TABLE IF NOT EXISTS alerts_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER,
                    alert_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    is_read INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS skin_metadata (
                    base_name_en TEXT PRIMARY KEY,
                    base_name_cn TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    rarity_name TEXT NOT NULL DEFAULT '',
                    rarity_color TEXT NOT NULL DEFAULT '',
                    collections_json TEXT NOT NULL DEFAULT '[]',
                    crates_json TEXT NOT NULL DEFAULT '[]',
                    is_collection_only INTEGER NOT NULL DEFAULT 0,
                    min_float REAL,
                    max_float REAL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS closed_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_item_id INTEGER,
                    market_hash_name TEXT NOT NULL,
                    label_cn TEXT NOT NULL,
                    special_style TEXT NOT NULL DEFAULT '',
                    cost_price REAL NOT NULL,
                    sell_price REAL NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    fee_rate REAL NOT NULL DEFAULT 0.02,
                    net_proceeds_unit REAL NOT NULL,
                    net_pnl_unit REAL NOT NULL,
                    net_pnl_total REAL NOT NULL,
                    net_return_pct REAL NOT NULL,
                    purchased_at INTEGER NOT NULL,
                    closed_at INTEGER NOT NULL,
                    hold_days REAL NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_closed_trades_closed_at
                    ON closed_trades(closed_at DESC);

                CREATE TABLE IF NOT EXISTS signal_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_date TEXT NOT NULL,
                    signal_ts INTEGER NOT NULL,
                    market_hash_name TEXT NOT NULL,
                    special_style TEXT NOT NULL DEFAULT '',
                    label_cn TEXT NOT NULL,
                    horizon TEXT NOT NULL DEFAULT 'swing',
                    signal_tier TEXT NOT NULL,
                    signal_label TEXT NOT NULL,
                    total_score REAL NOT NULL,
                    entry_price REAL NOT NULL,
                    t1_price REAL,
                    stop_loss REAL,
                    fee_rate REAL NOT NULL DEFAULT 0.02,
                    cro_vetoed INTEGER NOT NULL DEFAULT 0,
                    ret_7d_net_pct REAL,
                    ret_14d_net_pct REAL,
                    evaluated_7d_at INTEGER,
                    evaluated_14d_at INTEGER,
                    created_at INTEGER NOT NULL,
                    UNIQUE(signal_date, market_hash_name, special_style, horizon)
                );

                CREATE INDEX IF NOT EXISTS idx_signal_history_date
                    ON signal_history(signal_date DESC);

                CREATE TABLE IF NOT EXISTS holding_lots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER NOT NULL,
                    cost_price REAL NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    remaining_qty INTEGER NOT NULL DEFAULT 1,
                    purchased_at INTEGER NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    FOREIGN KEY (item_id) REFERENCES watchlist(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_holding_lots_item
                    ON holding_lots(item_id, purchased_at ASC, id ASC);

                CREATE TABLE IF NOT EXISTS api_quota_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    endpoint TEXT NOT NULL,
                    method TEXT NOT NULL DEFAULT 'GET',
                    status_code INTEGER,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    quota_cost INTEGER NOT NULL DEFAULT 1,
                    is_error INTEGER NOT NULL DEFAULT 0,
                    is_quota_error INTEGER NOT NULL DEFAULT 0,
                    error_msg TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_quota_log_created
                    ON api_quota_log(created_at DESC);

                CREATE TABLE IF NOT EXISTS market_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_date TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'update',
                    impact_note TEXT NOT NULL DEFAULT '',
                    is_builtin INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    UNIQUE(event_date, title)
                );

                CREATE INDEX IF NOT EXISTS idx_market_events_date
                    ON market_events(event_date ASC);

                CREATE TABLE IF NOT EXISTS ai_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER NOT NULL,
                    market_hash_name TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'llm',
                    verdict_tag TEXT NOT NULL DEFAULT '',
                    action_bias TEXT NOT NULL DEFAULT 'wait',
                    confidence INTEGER NOT NULL DEFAULT 50,
                    result_json TEXT NOT NULL,
                    prompt_text TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_ai_reviews_item_time
                    ON ai_reviews(item_id, created_at DESC);
                """
            )

            # 阶段 2：存量库平滑迁移，通过 PRAGMA table_info 幂等补齐新增列
            self._ensure_columns(
                conn,
                "price_snapshots",
                [("special_style", "TEXT NOT NULL DEFAULT ''")],
            )
            self._ensure_columns(
                conn,
                "alerts_log",
                [
                    ("dedup_key", "TEXT NOT NULL DEFAULT ''"),
                    ("webhook_status", "TEXT NOT NULL DEFAULT 'pending'"),
                    ("webhook_attempts", "INTEGER NOT NULL DEFAULT 0"),
                    ("webhook_error", "TEXT NOT NULL DEFAULT ''"),
                ],
            )
            self._ensure_columns(
                conn,
                "skin_metadata",
                [("souvenir_packages_json", "TEXT NOT NULL DEFAULT '[]'")],
            )
            self._ensure_columns(
                conn,
                "watchlist",
                [("peak_price_since_buy", "REAL")],
            )
            self._ensure_columns(
                conn,
                "closed_trades",
                [
                    ("lot_id", "INTEGER"),
                    ("close_mode", "TEXT NOT NULL DEFAULT 'fifo'"),
                ],
            )
            self._ensure_columns(
                conn,
                "signal_history",
                [
                    ("buy_low", "REAL"),
                    ("buy_high", "REAL"),
                    ("touched_buy_zone_7d", "INTEGER"),
                    ("buy_zone_touch_ts", "INTEGER"),
                    ("buy_zone_touch_price", "REAL"),
                    ("sim_buy_zone_ret_7d_pct", "REAL"),
                    ("sim_buy_zone_ret_14d_pct", "REAL"),
                ],
            )

            # 阶段 3：创建依赖新增列的联合索引、FTS5 全文索引及初始化默认配置
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_snapshots_item_style_time
                    ON price_snapshots(market_hash_name, special_style, captured_at DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_alerts_dedup
                    ON alerts_log(item_id, alert_type, dedup_key, created_at DESC)
                """
            )

            self._init_catalog_fts5(conn)

            now = int(time.time())
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value, updated_at) VALUES ('db_write_version', '0', ?)",
                (now,),
            )

            self._backfill_holding_lots(conn, now)
            self._seed_builtin_market_events(conn, now)

    def _backfill_holding_lots(self, conn: sqlite3.Connection, now_ts: Optional[int] = None) -> None:
        """幂等补建存量 holding 条目的初始批次记录，确保多批次账本与主表无缝一致。"""
        now = int(now_ts or time.time())
        rows = conn.execute(
            """
            SELECT w.id, w.cost_price, w.quantity, w.purchased_at, w.created_at, w.user_note
            FROM watchlist w
            WHERE w.pool = 'holding'
              AND w.cost_price IS NOT NULL AND w.cost_price > 0
              AND w.quantity IS NOT NULL AND w.quantity >= 1
              AND NOT EXISTS (
                  SELECT 1 FROM holding_lots l WHERE l.item_id = w.id AND l.remaining_qty > 0
              )
            """
        ).fetchall()
        for r in rows:
            qty = max(1, int(r["quantity"] or 1))
            p_at = _safe_int(r["purchased_at"]) or _safe_int(r["created_at"]) or now
            conn.execute(
                """
                INSERT INTO holding_lots(
                    item_id, cost_price, quantity, remaining_qty, purchased_at, note, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(r["id"]),
                    float(r["cost_price"]),
                    qty,
                    qty,
                    p_at,
                    str(r["user_note"] or "初始建仓"),
                    now,
                    now,
                ),
            )

    def _seed_builtin_market_events(self, conn: sqlite3.Connection, now_ts: Optional[int] = None) -> None:
        """仅在首次初始化时导入内置 CS2 赛事/促销/版本事件，避免用户删除后重启复活。"""
        seeded = conn.execute("SELECT value FROM meta WHERE key = 'builtin_events_seeded_v1'").fetchone()
        if seeded and str(seeded["value"]) == "1":
            return
        now = int(now_ts or time.time())
        for ev in BUILTIN_MARKET_EVENTS:
            conn.execute(
                """
                INSERT OR IGNORE INTO market_events(event_date, title, category, impact_note, is_builtin, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (ev["event_date"], ev["title"], ev["category"], ev["impact_note"], now),
            )
        conn.execute(
            """
            INSERT INTO meta(key, value, updated_at) VALUES ('builtin_events_seeded_v1', '1', ?)
            ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = excluded.updated_at
            """,
            (now,),
        )

    def _init_catalog_fts5(self, conn: sqlite3.Connection) -> None:
        """初始化 items_catalog FTS5 外部内容虚表与同步触发器。"""
        try:
            fts_existed = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='items_catalog_fts'"
                ).fetchone()
                is not None
            )
            conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS items_catalog_fts USING fts5(
                    market_hash_name,
                    cn_name,
                    content='items_catalog',
                    content_rowid='rowid',
                    tokenize='unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS items_catalog_ai AFTER INSERT ON items_catalog BEGIN
                    INSERT INTO items_catalog_fts(rowid, market_hash_name, cn_name)
                    VALUES (new.rowid, new.market_hash_name, new.cn_name);
                END;

                CREATE TRIGGER IF NOT EXISTS items_catalog_ad AFTER DELETE ON items_catalog BEGIN
                    INSERT INTO items_catalog_fts(items_catalog_fts, rowid, market_hash_name, cn_name)
                    VALUES ('delete', old.rowid, old.market_hash_name, old.cn_name);
                END;

                CREATE TRIGGER IF NOT EXISTS items_catalog_au AFTER UPDATE ON items_catalog BEGIN
                    INSERT INTO items_catalog_fts(items_catalog_fts, rowid, market_hash_name, cn_name)
                    VALUES ('delete', old.rowid, old.market_hash_name, old.cn_name);
                    INSERT INTO items_catalog_fts(rowid, market_hash_name, cn_name)
                    VALUES (new.rowid, new.market_hash_name, new.cn_name);
                END;
                """
            )
            if not fts_existed:
                has_rows = conn.execute("SELECT 1 FROM items_catalog LIMIT 1").fetchone() is not None
                if has_rows:
                    conn.execute("INSERT INTO items_catalog_fts(items_catalog_fts) VALUES ('rebuild')")
            self._fts5_available = True
        except sqlite3.OperationalError:
            self._fts5_available = False

    def _sync_write_version_from_db(self) -> None:
        val = self.get_meta("db_write_version", "0")
        parsed = _safe_int(val)
        with self._write_version_lock:
            self._write_version = parsed if parsed is not None and parsed >= 0 else 0

    def _bump_write_version(self, conn: Optional[sqlite3.Connection] = None) -> int:
        """原子递增数据库写入版本号，用于服务端分析缓存失效与 SSE 降级轮询。"""
        now = int(time.time())
        sql = """
            INSERT INTO meta(key, value, updated_at) VALUES ('db_write_version', '1', ?)
            ON CONFLICT(key) DO UPDATE SET
                value = CAST(COALESCE(CAST(meta.value AS INTEGER), 0) + 1 AS TEXT),
                updated_at = excluded.updated_at
        """
        with self._write_version_lock:
            if conn is not None:
                conn.execute(sql, (now,))
                row = conn.execute("SELECT value FROM meta WHERE key = 'db_write_version'").fetchone()
            else:
                with self.connect() as own_conn:
                    own_conn.execute(sql, (now,))
                    row = own_conn.execute("SELECT value FROM meta WHERE key = 'db_write_version'").fetchone()
            ver = _safe_int(row["value"]) if row else None
            if ver is not None:
                self._write_version = ver
            else:
                self._write_version += 1
            return self._write_version

    def get_write_version(self) -> int:
        """读取当前数据库写入版本号。"""
        val = self.get_meta("db_write_version")
        parsed = _safe_int(val)
        if parsed is not None:
            with self._write_version_lock:
                self._write_version = max(self._write_version, parsed)
            return parsed
        with self._write_version_lock:
            return self._write_version

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: Any) -> None:
        now = int(time.time())
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO meta(key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )
            if key != "db_write_version":
                self._bump_write_version(conn)

    def get_settings(self) -> Dict[str, Any]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
            raw = {r["key"]: r["value"] for r in rows}
        raw_interval = _safe_int(raw.get("auto_refresh_interval_min"))
        interval_min = raw_interval if raw_interval in (30, 60, 120) else 60
        proxy_val = raw.get("proxy_url")
        if proxy_val is None:
            proxy_val = DEFAULT_SETTINGS["proxy_url"]

        fee_rate = _safe_float(raw.get("fee_rate"))
        fee_cap_cny = _safe_float(raw.get("fee_cap_cny"))
        initial_capital = _safe_float(raw.get("initial_capital"))
        t7_rule_raw = str(raw.get("t7_rule") or DEFAULT_SETTINGS["t7_rule"]).strip()
        t7_rule = t7_rule_raw if t7_rule_raw in ("steam_midnight", "exact_168h") else "steam_midnight"

        daily_quota_budget = _safe_int(raw.get("daily_quota_budget"))
        if daily_quota_budget is None or daily_quota_budget < 1:
            daily_quota_budget = 200

        priority_groups = raw.get("refresh_priority_groups")
        if priority_groups is None:
            priority_groups = DEFAULT_SETTINGS["refresh_priority_groups"]

        return {
            "fee_rate": fee_rate if fee_rate is not None else 0.02,
            "fee_cap_cny": fee_cap_cny if (fee_cap_cny is not None and fee_cap_cny >= 0.0) else 0.0,
            "initial_capital": initial_capital if (initial_capital is not None and initial_capital >= 0.0) else 0.0,
            "t7_rule": t7_rule,
            "horizon": raw.get("horizon", "swing"),
            "color_scheme": raw.get("color_scheme", "cn_red_up"),
            "show_cone": raw.get("show_cone", "true").lower() == "true",
            "show_boll": raw.get("show_boll", "true").lower() == "true",
            "webhook_url": raw.get("webhook_url", ""),
            "base_catalog_synced_at": int(raw.get("base_catalog_synced_at", "0") or 0),
            "auto_refresh_enabled": raw.get("auto_refresh_enabled", "false").strip().lower() == "true",
            "auto_refresh_interval_min": interval_min,
            "proxy_url": str(proxy_val),
            "daily_quota_budget": daily_quota_budget,
            "refresh_priority_groups": str(priority_groups),
            "quota_auto_downgrade": raw.get("quota_auto_downgrade", "true").strip().lower() == "true",
            "show_market_events": raw.get("show_market_events", "true").strip().lower() == "true",
            "alert_sound_enabled": raw.get("alert_sound_enabled", "true").strip().lower() == "true",
            "auto_signal_alerts_enabled": raw.get("auto_signal_alerts_enabled", "false").strip().lower() == "true",
            "scheduler_digest_enabled": raw.get("scheduler_digest_enabled", "false").strip().lower() == "true",
            "ai_provider": str(raw.get("ai_provider") or DEFAULT_SETTINGS["ai_provider"]).strip() or "deepseek",
            "ai_base_url": str(
                raw.get("ai_base_url") if raw.get("ai_base_url") is not None else DEFAULT_SETTINGS["ai_base_url"]
            ).strip(),
            "ai_model": str(
                raw.get("ai_model") if raw.get("ai_model") is not None else DEFAULT_SETTINGS["ai_model"]
            ).strip(),
        }

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "fee_rate",
            "fee_cap_cny",
            "initial_capital",
            "t7_rule",
            "horizon",
            "color_scheme",
            "show_cone",
            "show_boll",
            "webhook_url",
            "auto_refresh_enabled",
            "auto_refresh_interval_min",
            "proxy_url",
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
        with self.connect() as conn:
            changed = False
            for k, v in updates.items():
                if k not in allowed or v is None:
                    continue
                if k == "auto_refresh_interval_min":
                    if isinstance(v, bool) or (isinstance(v, float) and not v.is_integer()):
                        raise ValueError("auto_refresh_interval_min 仅允许 30、60 或 120。")
                    iv = _safe_int(v)
                    if iv not in (30, 60, 120):
                        raise ValueError("auto_refresh_interval_min 仅允许 30、60 或 120。")
                    val_str = str(iv)
                elif k == "daily_quota_budget":
                    if isinstance(v, bool) or (isinstance(v, float) and not v.is_integer()):
                        raise ValueError("daily_quota_budget 必须是 >= 1 的整数。")
                    qb = _safe_int(v)
                    if qb is None or qb < 1 or qb > 100000:
                        raise ValueError("daily_quota_budget 必须位于 1 ~ 100000 之间。")
                    val_str = str(qb)
                elif k == "t7_rule":
                    rule = str(v).strip()
                    if rule not in ("steam_midnight", "exact_168h"):
                        raise ValueError("t7_rule 仅允许 steam_midnight 或 exact_168h。")
                    val_str = rule
                elif k in ("fee_cap_cny", "initial_capital"):
                    num = _safe_float(v)
                    if num is None or num < 0.0:
                        raise ValueError(f"{k} 必须是大于等于 0 的有限数字。")
                    val_str = str(num)
                elif k in (
                    "auto_refresh_enabled",
                    "quota_auto_downgrade",
                    "show_market_events",
                    "alert_sound_enabled",
                    "auto_signal_alerts_enabled",
                    "scheduler_digest_enabled",
                ):
                    if isinstance(v, bool):
                        val_str = "true" if v else "false"
                    else:
                        flag = str(v).strip().lower() in ("true", "1", "yes")
                        val_str = "true" if flag else "false"
                elif isinstance(v, bool):
                    val_str = "true" if v else "false"
                else:
                    val_str = str(v)

                now = int(time.time())
                conn.execute(
                    """
                    INSERT INTO meta(key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, val_str, now),
                )
                changed = True
            if changed:
                self._bump_write_version(conn)
        return self.get_settings()

