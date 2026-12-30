"""R5：V3.0 生产库离线备份、无损 Schema 迁移、319 款收藏品元数据修正及投研报告重算归档脚本。"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from unittest import mock

import requests

BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from cs2_alpha.data.csgo_api_metadata import (  # noqa: E402
    DEFAULT_META_CACHE_PATH,
    load_meta_cache_into_db,
)
from cs2_alpha.data.db import DEFAULT_DB_PATH, Database  # noqa: E402
from cs2_alpha.data.steamdt_client import SteamDTClient  # noqa: E402
from cs2_alpha.strategy.signal_engine import (  # noqa: E402
    analyze_market_snapshot,
    sync_and_archive_signal_report,
)

PRESERVED_TABLES = ("watchlist", "kline_cache", "price_snapshots", "signal_history")


@contextmanager
def _block_external_network() -> Iterable[None]:
    """运行期严格拦截任何外部 HTTP 请求与 SteamDT 配额调用，确保 100% 离线执行。"""

    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("离线迁移脚本严禁发起任何外部网络请求或消耗 SteamDT 配额。")

    with (
        mock.patch.object(requests, "get", side_effect=_forbidden),
        mock.patch.object(requests, "post", side_effect=_forbidden),
        mock.patch.object(requests, "request", side_effect=_forbidden),
        mock.patch.object(requests.Session, "request", side_effect=_forbidden),
        mock.patch.object(urllib.request, "urlopen", side_effect=_forbidden),
        mock.patch.object(SteamDTClient, "_request_json", side_effect=_forbidden),
        mock.patch.object(SteamDTClient, "search_items_via_remote_mcp", side_effect=_forbidden),
    ):
        yield


def _snapshot_table_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    """统计指定业务表当前行数（表不存在时记为 0）。"""
    existing = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    counts: Dict[str, int] = {}
    for tbl in PRESERVED_TABLES:
        if tbl in existing:
            counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
        else:
            counts[tbl] = 0
    if "skin_metadata" in existing:
        counts["skin_metadata_total"] = int(
            conn.execute("SELECT COUNT(*) FROM skin_metadata").fetchone()[0]
        )
        counts["is_collection_only"] = int(
            conn.execute("SELECT COUNT(*) FROM skin_metadata WHERE is_collection_only = 1").fetchone()[0]
        )
    else:
        counts["skin_metadata_total"] = 0
        counts["is_collection_only"] = 0
    return counts


def _hot_backup_sqlite(src_db_path: Path, backup_path: Path) -> Dict[str, Any]:
    """使用 sqlite3.Connection.backup 执行 WAL 一致性热备，并校验 PRAGMA integrity_check == ok。"""
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    for sidecar in (
        backup_path,
        Path(f"{backup_path}-wal"),
        Path(f"{backup_path}-shm"),
    ):
        if sidecar.exists():
            sidecar.unlink()

    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = sqlite3.connect(str(src_db_path), timeout=30.0)
        pre_counts = _snapshot_table_counts(src_conn)

        dst_conn = sqlite3.connect(str(backup_path), timeout=30.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()

        integrity_rows = dst_conn.execute("PRAGMA integrity_check").fetchall()
        integrity_status = str(integrity_rows[0][0]) if integrity_rows else ""
        if integrity_status.lower() != "ok" or len(integrity_rows) != 1:
            raise RuntimeError(f"备份库完整性校验失败: {integrity_rows}")

        return {
            "backup_path": str(backup_path),
            "integrity": integrity_status,
            "pre_counts": pre_counts,
        }
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass


def run_migration_and_recalc(
    *,
    db_path: Path,
    backup_path: Optional[Path] = None,
    cache_path: Path = DEFAULT_META_CACHE_PATH,
    reports_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """执行 R5 全流程：热备校验 -> 无损迁移 -> 离线收藏品元数据修正 -> 只读重算并同步报告。"""
    src_db = Path(db_path).resolve()
    if not src_db.exists():
        raise FileNotFoundError(f"源数据库不存在: {src_db}")

    cache_file = Path(cache_path).resolve()
    if not cache_file.exists():
        raise FileNotFoundError(f"本地元数据缓存文件不存在: {cache_file}")

    bak_path = Path(backup_path).resolve() if backup_path else Path(f"{src_db}.bak")
    rep_dir = Path(reports_dir).resolve() if reports_dir else (BASE_DIR / "reports")

    with _block_external_network():
        # 1) SQLite 热备与完整性校验
        backup_res = _hot_backup_sqlite(src_db, bak_path)
        pre_counts = backup_res["pre_counts"]

        # 2) 无损 Schema 迁移 + 3) 离线元数据修正 + 4) 只读重算与报告归档
        db = Database(src_db)
        try:
            with db.connect() as conn:
                migrated_counts = _snapshot_table_counts(conn)

            for tbl in PRESERVED_TABLES:
                if migrated_counts[tbl] != pre_counts[tbl]:
                    raise RuntimeError(
                        f"迁移后表 {tbl} 行数不一致（迁移前 {pre_counts[tbl]} != 迁移后 {migrated_counts[tbl]}）"
                    )

            synced_meta_count = load_meta_cache_into_db(db, cache_path=cache_file)
            if synced_meta_count <= 0:
                raise RuntimeError(f"未能从本地缓存导入任何元数据: {cache_file}")

            with db.connect() as conn:
                post_counts = _snapshot_table_counts(conn)

            before_col_only = pre_counts["is_collection_only"]
            after_col_only = post_counts["is_collection_only"]

            analysis = analyze_market_snapshot(db, persist_signals=False)

            with db.connect() as conn:
                final_counts = _snapshot_table_counts(conn)
            for tbl in PRESERVED_TABLES:
                if final_counts[tbl] != pre_counts[tbl]:
                    raise RuntimeError(
                        f"只读重算后表 {tbl} 行数发生变化（期望 {pre_counts[tbl]} != 实际 {final_counts[tbl]}）"
                    )

            report_res = sync_and_archive_signal_report(
                db,
                analysis,
                reports_dir=rep_dir,
            )
            latest_path = Path(report_res["latest_path"])
            archive_path = Path(report_res["archive_path"])
            if not latest_path.exists() or latest_path.stat().st_size == 0:
                raise RuntimeError(f"最新投研报告生成失败: {latest_path}")
            if not archive_path.exists() or archive_path.stat().st_size == 0:
                raise RuntimeError(f"当日归档报告生成失败: {archive_path}")

            return {
                "ok": True,
                "db_path": str(src_db),
                "backup_path": str(bak_path),
                "integrity": backup_res["integrity"],
                "pre_counts": pre_counts,
                "post_counts": final_counts,
                "synced_meta_count": synced_meta_count,
                "collection_only_before": before_col_only,
                "collection_only_after": after_col_only,
                "collection_only_delta": after_col_only - before_col_only,
                "watchlist_count": len(analysis.get("watchlist") or []),
                "holdings_count": len(analysis.get("holdings") or []),
                "latest_report_path": str(latest_path),
                "archive_report_path": str(archive_path),
            }
        finally:
            db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CS2 Alpha V3.0 生产库离线热备、无损迁移、收藏品元数据修正与报告重算脚本"
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"源 SQLite 数据库路径（默认: {DEFAULT_DB_PATH}）",
    )
    parser.add_argument(
        "--backup-path",
        type=Path,
        default=None,
        help="热备文件路径（默认: <db_path>.bak）",
    )
    parser.add_argument(
        "--cache-path",
        type=Path,
        default=DEFAULT_META_CACHE_PATH,
        help=f"本地 CSGO-API 元数据缓存路径（默认: {DEFAULT_META_CACHE_PATH}）",
    )
    parser.add_argument(
        "--reports-dir",
        type=Path,
        default=BASE_DIR / "reports",
        help=f"投研报告输出目录（默认: {BASE_DIR / 'reports'}）",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    res = run_migration_and_recalc(
        db_path=args.db_path,
        backup_path=args.backup_path,
        cache_path=args.cache_path,
        reports_dir=args.reports_dir,
    )

    print("=== CS2 Alpha V3.0 离线迁移与重算摘要 ===")
    print(f"网络隔离校验: 通过（严格零外部网络请求、零 SteamDT 配额消耗）")
    print(f"数据库路径: {res['db_path']}")
    print(f"热备文件: {res['backup_path']} (PRAGMA integrity_check = {res['integrity']})")
    print("核心表无损迁移校验:")
    for tbl in PRESERVED_TABLES:
        print(f"  - {tbl}: 迁移前 {res['pre_counts'][tbl]} 条 -> 迁移后 {res['post_counts'][tbl]} 条（无丢失）")
    print(
        f"收藏品元数据离线修正: 导入 {res['synced_meta_count']} 条；"
        f"纯收藏品 (is_collection_only=1) 数量 {res['collection_only_before']} -> "
        f"{res['collection_only_after']}（新增修正 {res['collection_only_delta']:+d} 款）"
    )
    print(
        f"离线量化重算完成: 观察池 {res['watchlist_count']} 项，持仓池 {res['holdings_count']} 项"
    )
    print(f"最新投研报告: {res['latest_report_path']}")
    print(f"当日归档报告: {res['archive_report_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
