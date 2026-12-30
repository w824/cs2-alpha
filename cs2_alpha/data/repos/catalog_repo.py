"""底表目录（含 FTS5 检索）与饰品元数据仓库 Mixin。"""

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


class CatalogRepoMixin:
    """底表目录（含 FTS5 检索）与饰品元数据仓库 Mixin。"""

    def upsert_catalog_items(
        self,
        items: List[Dict[str, Any]],
        preserve_existing_cn: bool = True,
    ) -> int:
        if not items:
            return 0
        now = int(time.time())
        rows = []
        for it in items:
            mhn = str(it.get("marketHashName") or it.get("market_hash_name") or "").strip()
            if not mhn:
                continue
            cn_name = str(it.get("name") or it.get("cn_name") or "").strip()
            is_st = 1 if ("StatTrak™" in mhn or "StatTrak" in mhn) else 0
            is_sv = 1 if mhn.startswith("Souvenir ") else 0
            weapon = (
                mhn.split(" | ")[0]
                .replace("StatTrak™ ", "")
                .replace("Souvenir ", "")
                .replace("★ ", "")
                .strip()
                if " | " in mhn
                else ""
            )
            wear_cn = ""
            for en_w, cn_w in [
                ("(Factory New)", "崭新出厂"),
                ("(Minimal Wear)", "略有磨损"),
                ("(Field-Tested)", "久经沙场"),
                ("(Well-Worn)", "破损不堪"),
                ("(Battle-Scarred)", "战痕累累"),
            ]:
                if en_w in mhn:
                    wear_cn = cn_w
                    break
            skin_cn = cn_name.split(" | ")[1].split("(")[0].split("（")[0].strip() if " | " in cn_name else cn_name
            plat_json = json.dumps(it.get("platformList") or it.get("platforms") or [], ensure_ascii=False)
            rows.append((mhn, cn_name, weapon, skin_cn, wear_cn, is_st, is_sv, plat_json, now))

        if not rows:
            return 0

        if preserve_existing_cn:
            sql = """
                INSERT INTO items_catalog(
                    market_hash_name, cn_name, weapon, skin_cn, wear_cn,
                    is_stattrak, is_souvenir, platforms_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(market_hash_name) DO UPDATE SET
                    cn_name = CASE
                        WHEN excluded.cn_name != '' AND (
                            items_catalog.cn_name = '' OR items_catalog.cn_name = items_catalog.market_hash_name
                        ) THEN excluded.cn_name
                        ELSE items_catalog.cn_name
                    END,
                    weapon = CASE WHEN excluded.weapon != '' THEN excluded.weapon ELSE items_catalog.weapon END,
                    skin_cn = CASE
                        WHEN excluded.skin_cn != '' AND (
                            items_catalog.skin_cn = '' OR items_catalog.cn_name = '' OR items_catalog.cn_name = items_catalog.market_hash_name
                        ) THEN excluded.skin_cn
                        ELSE items_catalog.skin_cn
                    END,
                    wear_cn = CASE WHEN excluded.wear_cn != '' THEN excluded.wear_cn ELSE items_catalog.wear_cn END,
                    platforms_json = CASE WHEN excluded.platforms_json != '[]' THEN excluded.platforms_json ELSE items_catalog.platforms_json END,
                    updated_at = excluded.updated_at
            """
        else:
            sql = """
                INSERT INTO items_catalog(
                    market_hash_name, cn_name, weapon, skin_cn, wear_cn,
                    is_stattrak, is_souvenir, platforms_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(market_hash_name) DO UPDATE SET
                    cn_name = CASE WHEN excluded.cn_name != '' THEN excluded.cn_name ELSE items_catalog.cn_name END,
                    weapon = CASE WHEN excluded.weapon != '' THEN excluded.weapon ELSE items_catalog.weapon END,
                    skin_cn = CASE WHEN excluded.skin_cn != '' THEN excluded.skin_cn ELSE items_catalog.skin_cn END,
                    wear_cn = CASE WHEN excluded.wear_cn != '' THEN excluded.wear_cn ELSE items_catalog.wear_cn END,
                    platforms_json = CASE WHEN excluded.platforms_json != '[]' THEN excluded.platforms_json ELSE items_catalog.platforms_json END,
                    updated_at = excluded.updated_at
            """

        with self.connect() as conn:
            conn.executemany(sql, rows)
            self._bump_write_version(conn)
        return len(rows)

    def search_catalog(self, keywords: List[str], limit: int = 30) -> List[Dict[str, Any]]:
        """优先利用 FTS5 全文索引检索词典，若为中缀子串或 FTS5 不可用则回退 LIKE 精确子串匹配。"""
        lim = max(1, int(limit))
        clean_keywords = [str(kw).strip() for kw in (keywords or []) if str(kw).strip()]
        with self.connect() as conn:
            if not clean_keywords:
                rows = conn.execute("SELECT * FROM items_catalog LIMIT ?", (lim,)).fetchall()
                return [dict(r) for r in rows]

            like_clauses: List[str] = []
            like_params: List[Any] = []
            fts_terms: List[str] = []
            for kw in clean_keywords:
                like = f"%{kw}%"
                like_clauses.append("(ic.market_hash_name LIKE ? OR ic.cn_name LIKE ?)")
                like_params.extend([like, like])
                tokens = _FTS_TOKEN_RE.findall(kw)
                for tok in tokens:
                    safe_tok = tok.replace('"', "")
                    if safe_tok:
                        fts_terms.append(f'"{safe_tok}"*')

            if self._fts5_available and fts_terms:
                fts_query = " AND ".join(fts_terms)
                try:
                    fts_sql = (
                        "SELECT ic.* FROM items_catalog_fts AS fts "
                        "JOIN items_catalog AS ic ON ic.rowid = fts.rowid "
                        f"WHERE items_catalog_fts MATCH ? AND {' AND '.join(like_clauses)} "
                        "LIMIT ?"
                    )
                    rows = conn.execute(fts_sql, [fts_query] + like_params + [lim]).fetchall()
                    if rows:
                        return [dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass

            fallback_clauses = ["(market_hash_name LIKE ? OR cn_name LIKE ?)" for _ in clean_keywords]
            fallback_sql = f"SELECT * FROM items_catalog WHERE {' AND '.join(fallback_clauses)} LIMIT ?"
            rows = conn.execute(fallback_sql, like_params + [lim]).fetchall()
            return [dict(r) for r in rows]

    def get_catalog_count(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM items_catalog").fetchone()
            return int(row["cnt"]) if row else 0

    def upsert_skin_metadata(self, records: List[Dict[str, Any]]) -> int:
        if not records:
            return 0
        now = int(time.time())
        rows = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            base_name_en = str(rec.get("base_name_en") or "").strip()
            if not base_name_en:
                continue

            if "collections_json" in rec and isinstance(rec["collections_json"], str):
                collections_json = rec["collections_json"] or "[]"
                try:
                    cols_list = json.loads(collections_json)
                except ValueError:
                    cols_list = []
            else:
                cols_raw = rec.get("collections")
                cols_list = cols_raw if isinstance(cols_raw, list) else []
                collections_json = json.dumps(cols_list, ensure_ascii=False)

            if "crates_json" in rec and isinstance(rec["crates_json"], str):
                crates_json = rec["crates_json"] or "[]"
                try:
                    crates_list = json.loads(crates_json)
                except ValueError:
                    crates_list = []
            else:
                crates_raw = rec.get("crates")
                crates_list = crates_raw if isinstance(crates_raw, list) else []
                crates_json = json.dumps(crates_list, ensure_ascii=False)

            if "souvenir_packages_json" in rec and isinstance(rec["souvenir_packages_json"], str):
                souvenir_json = rec["souvenir_packages_json"] or "[]"
            else:
                sv_raw = rec.get("souvenir_packages")
                sv_list = sv_raw if isinstance(sv_raw, list) else []
                souvenir_json = json.dumps(sv_list, ensure_ascii=False)

            if "is_collection_only" in rec and rec["is_collection_only"] is not None:
                is_col_only = 1 if bool(rec["is_collection_only"]) else 0
            else:
                is_col_only = 1 if (len(cols_list) > 0 and len(crates_list) == 0) else 0

            updated_at = _safe_int(rec.get("updated_at")) or now
            rows.append(
                (
                    base_name_en,
                    str(rec.get("base_name_cn") or ""),
                    str(rec.get("image_url") or ""),
                    str(rec.get("rarity_name") or ""),
                    str(rec.get("rarity_color") or ""),
                    collections_json,
                    crates_json,
                    souvenir_json,
                    is_col_only,
                    _safe_float(rec.get("min_float")),
                    _safe_float(rec.get("max_float")),
                    updated_at,
                )
            )

        if not rows:
            return 0

        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO skin_metadata(
                    base_name_en, base_name_cn, image_url, rarity_name, rarity_color,
                    collections_json, crates_json, souvenir_packages_json, is_collection_only,
                    min_float, max_float, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(base_name_en) DO UPDATE SET
                    base_name_cn = CASE WHEN excluded.base_name_cn != '' THEN excluded.base_name_cn ELSE skin_metadata.base_name_cn END,
                    image_url = CASE WHEN excluded.image_url != '' THEN excluded.image_url ELSE skin_metadata.image_url END,
                    rarity_name = CASE WHEN excluded.rarity_name != '' THEN excluded.rarity_name ELSE skin_metadata.rarity_name END,
                    rarity_color = CASE WHEN excluded.rarity_color != '' THEN excluded.rarity_color ELSE skin_metadata.rarity_color END,
                    collections_json = excluded.collections_json,
                    crates_json = excluded.crates_json,
                    souvenir_packages_json = excluded.souvenir_packages_json,
                    is_collection_only = excluded.is_collection_only,
                    min_float = COALESCE(excluded.min_float, skin_metadata.min_float),
                    max_float = COALESCE(excluded.max_float, skin_metadata.max_float),
                    updated_at = excluded.updated_at
                """,
                rows,
            )
            self._bump_write_version(conn)
        return len(rows)

    @staticmethod
    def _decode_skin_metadata_row(row: sqlite3.Row) -> Dict[str, Any]:
        out = dict(row)
        try:
            collections = json.loads(out.pop("collections_json") or "[]")
        except ValueError:
            collections = []
        try:
            crates = json.loads(out.pop("crates_json") or "[]")
        except ValueError:
            crates = []
        try:
            souvenir_packages = json.loads(out.pop("souvenir_packages_json", "[]") or "[]")
        except ValueError:
            souvenir_packages = []
        out["collections"] = collections if isinstance(collections, list) else []
        out["crates"] = crates if isinstance(crates, list) else []
        out["souvenir_packages"] = souvenir_packages if isinstance(souvenir_packages, list) else []
        out["is_collection_only"] = bool(out.get("is_collection_only"))
        return out

    def get_skin_metadata(self, base_name_en: str) -> Optional[Dict[str, Any]]:
        key = str(base_name_en or "").strip()
        if not key:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM skin_metadata WHERE base_name_en = ?",
                (key,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM skin_metadata WHERE lower(base_name_en) = lower(?)",
                    (key,),
                ).fetchone()
        if not row:
            return None
        return self._decode_skin_metadata_row(row)

    def get_skin_metadata_batch(self, base_names: List[str]) -> Dict[str, Dict[str, Any]]:
        """批量只读查询多个基础英文皮肤名的元数据，返回 {base_name: meta_dict}。"""
        clean_names = [str(n or "").strip() for n in (base_names or []) if str(n or "").strip()]
        if not clean_names:
            return {}
        lower_to_reqs: Dict[str, List[str]] = {}
        for req in clean_names:
            lower_to_reqs.setdefault(req.lower(), []).append(req)
        unique_lowers = list(lower_to_reqs.keys())

        result: Dict[str, Dict[str, Any]] = {}
        with self.connect() as conn:
            for idx in range(0, len(unique_lowers), 400):
                chunk = unique_lowers[idx : idx + 400]
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM skin_metadata WHERE lower(base_name_en) IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    decoded = self._decode_skin_metadata_row(row)
                    low_key = str(decoded.get("base_name_en") or "").lower()
                    for req_key in lower_to_reqs.get(low_key, []):
                        result[req_key] = decoded
        return result

    def get_skin_metadata_count(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM skin_metadata").fetchone()
            return int(row["cnt"]) if row else 0

