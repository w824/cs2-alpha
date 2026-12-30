"""ByMykel/CSGO-API 枪皮元数据同步、赛事纪念包拆分、离线缓存回退与多平台直达链接构造模块。"""

from __future__ import annotations

import inspect
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

import requests

from cs2_alpha.data.db import BASE_DIR, Database

DEFAULT_META_CACHE_PATH = BASE_DIR / "data" / "csgo_api_meta_cache.json"
DEFAULT_PROXY_URL = "http://127.0.0.1:7897"

GITHUB_RAW_BASE = "https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api"
JSDELIVR_CDN_BASE = "https://cdn.jsdelivr.net/gh/ByMykel/CSGO-API@main/public/api"

DATA_ENDPOINTS: Dict[str, Tuple[str, str]] = {
    "skins_cn": ("zh-CN", "skins"),
    "skins_en": ("en", "skins"),
    "collections_cn": ("zh-CN", "collections"),
    "crates_cn": ("zh-CN", "crates"),
}

WEAR_EN_TO_CN: Dict[str, str] = {
    "Factory New": "崭新出厂",
    "Minimal Wear": "略有磨损",
    "Field-Tested": "久经沙场",
    "Well-Worn": "破损不堪",
    "Battle-Scarred": "战痕累累",
}

_WEAR_SUFFIX_RE = re.compile(
    r"\s*\((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)\s*$",
    re.IGNORECASE,
)
_PREFIX_RE = re.compile(r"^(?:StatTrak™\s+|StatTrak\s+|Souvenir\s+)+", re.IGNORECASE)
_STAR_PREFIX_RE = re.compile(r"^★\s*")
_PAREN_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")
_MULTI_SPACE_RE = re.compile(r"\s+")

__all__ = [
    "DEFAULT_META_CACHE_PATH",
    "DEFAULT_PROXY_URL",
    "ensure_skin_metadata_schema",
    "extract_base_name_en",
    "normalize_lookup_key",
    "sync_csgo_api_metadata",
    "load_meta_cache_into_db",
    "get_skin_meta_for_mhn",
    "build_platform_links",
    "format_skin_meta_summary",
]


def _is_souvenir_container(entry: Dict[str, Any]) -> bool:
    """判断容器是否为赛事纪念包或独立收藏包（非常规武器箱）。"""
    if not isinstance(entry, dict):
        return False
    cid = str(entry.get("id") or "").strip()
    cname = str(entry.get("name") or "").strip()
    ctype = str(entry.get("type") or "").strip().lower()
    if "souvenir" in ctype:
        return True
    if cid == "crate-4882":
        return True
    cname_low = cname.lower()
    if (
        "纪念包" in cname
        or "souvenir" in cname_low
        or "阿努比斯收藏包" in cname
        or "collection package" in cname_low
    ):
        return True
    return False


def ensure_skin_metadata_schema(db: Database) -> None:
    """幂等确保 skin_metadata 表及 souvenir_packages_json 列存在（仅用于写入前兜底）。"""
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS skin_metadata (
                base_name_en TEXT PRIMARY KEY,
                base_name_cn TEXT NOT NULL DEFAULT '',
                image_url TEXT NOT NULL DEFAULT '',
                rarity_name TEXT NOT NULL DEFAULT '',
                rarity_color TEXT NOT NULL DEFAULT '',
                collections_json TEXT NOT NULL DEFAULT '[]',
                crates_json TEXT NOT NULL DEFAULT '[]',
                souvenir_packages_json TEXT NOT NULL DEFAULT '[]',
                is_collection_only INTEGER NOT NULL DEFAULT 0,
                min_float REAL,
                max_float REAL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(skin_metadata)").fetchall()}
        if "souvenir_packages_json" not in cols:
            conn.execute(
                "ALTER TABLE skin_metadata ADD COLUMN souvenir_packages_json TEXT NOT NULL DEFAULT '[]'"
            )


def extract_base_name_en(market_hash_name: str) -> str:
    """
    剥离磨损后缀与 StatTrak™/Souvenir 前缀，提取规范化基础英文名。
    注：保留刀/手套自带的 '★ ' 标记（如有）。
    """
    raw = str(market_hash_name or "").strip()
    if not raw:
        return ""
    cleaned = _WEAR_SUFFIX_RE.sub("", raw).strip()
    had_star = False
    if cleaned.startswith("★"):
        had_star = True
        cleaned = _STAR_PREFIX_RE.sub("", cleaned).strip()
    cleaned = _PREFIX_RE.sub("", cleaned).strip()
    if cleaned.startswith("★"):
        had_star = True
        cleaned = _STAR_PREFIX_RE.sub("", cleaned).strip()
    if had_star:
        cleaned = f"★ {cleaned}"
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def normalize_lookup_key(name: str) -> str:
    """生成用于元数据索引的规范化小写检索键（合并连续空格）。"""
    text = str(name or "").strip().lower()
    if not text:
        return ""
    return _MULTI_SPACE_RE.sub(" ", text).strip()


def _build_lookup_candidates(name: str) -> List[str]:
    """
    生成多级回退检索键（按优先级从精确到宽泛）：
    1) 原始归一化键
    2) 去 '★ ' 别名键
    3) 去末尾括号后缀（如 '(Phase 2)'）回退键
    4) 同时去 '★ ' 与括号后缀回退键
    """
    base = extract_base_name_en(name) or str(name or "").strip()
    norm = normalize_lookup_key(base)
    if not norm:
        return []

    candidates: List[str] = []

    def _add(k: str) -> None:
        clean = normalize_lookup_key(k)
        if clean and clean not in candidates:
            candidates.append(clean)

    _add(norm)
    no_star = _STAR_PREFIX_RE.sub("", norm).strip()
    _add(no_star)
    no_paren = _PAREN_SUFFIX_RE.sub("", norm).strip()
    _add(no_paren)
    no_star_paren = _PAREN_SUFFIX_RE.sub("", no_star).strip()
    _add(no_star_paren)
    return candidates


def _resolve_proxy_url(db: Database, proxy_url: Optional[str]) -> Optional[str]:
    """
    解析代理地址：
    优先级：入参 proxy_url > db.get_meta("proxy_url") > CSGO_API_PROXY / HTTPS_PROXY > DEFAULT_PROXY_URL；
    传 "" 或 "none" 时禁用代理并返回 None。
    """
    if proxy_url is not None:
        raw = str(proxy_url).strip()
        if raw == "" or raw.lower() == "none":
            return None
        return raw

    db_proxy = db.get_meta("proxy_url")
    if db_proxy is not None:
        raw = str(db_proxy).strip()
        if raw == "" or raw.lower() == "none":
            return None
        return raw

    for env_key in ("CSGO_API_PROXY", "HTTPS_PROXY", "https_proxy"):
        env_val = os.getenv(env_key)
        if env_val is not None:
            raw = str(env_val).strip()
            if raw == "" or raw.lower() == "none":
                return None
            return raw

    return DEFAULT_PROXY_URL


def _request_json_single_url(
    url: str,
    proxy: Optional[str],
    timeout: int = 20,
) -> Any:
    """请求单个 JSON 接口；若配置了代理且遇到 ProxyError，自动尝试直连一次。"""
    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        resp = requests.get(url, proxies=proxies, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except requests.exceptions.ProxyError:
        if proxy:
            resp = requests.get(url, proxies=None, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        raise


def _fetch_endpoint_with_mirror(
    lang: str,
    file_name: str,
    proxy: Optional[str],
    timeout: int = 20,
) -> Tuple[Any, str]:
    """先请求 GitHub Raw 主源，失败时切换 jsDelivr CDN 镜像。"""
    github_url = f"{GITHUB_RAW_BASE}/{lang}/{file_name}.json"
    jsdelivr_url = f"{JSDELIVR_CDN_BASE}/{lang}/{file_name}.json"

    try:
        data = _request_json_single_url(github_url, proxy=proxy, timeout=timeout)
        return data, "github_raw"
    except Exception:
        pass

    data = _request_json_single_url(jsdelivr_url, proxy=proxy, timeout=timeout)
    return data, "jsdelivr_cdn"


def _build_container_maps(
    collections_cn: Any,
    crates_cn: Any,
) -> Tuple[
    Dict[str, Dict[str, Any]],
    Dict[str, Dict[str, Any]],
    Dict[str, List[Dict[str, Any]]],
    Dict[str, List[Dict[str, Any]]],
    Dict[str, List[Dict[str, Any]]],
]:
    """
    解析 zh-CN/collections.json 与 zh-CN/crates.json，并严格拆分常规武器箱与赛事纪念包：
    返回 (col_by_id, crate_by_id, skin_to_cols, skin_to_regular_crates, skin_to_souvenir_packages)。
    """
    col_by_id: Dict[str, Dict[str, Any]] = {}
    skin_to_cols: Dict[str, List[Dict[str, Any]]] = {}

    if isinstance(collections_cn, list):
        for col in collections_cn:
            if not isinstance(col, dict):
                continue
            cid = str(col.get("id") or "").strip()
            cname = str(col.get("name") or "").strip()
            if not cid:
                continue
            col_entry = {
                "id": cid,
                "name": cname,
                "image": str(col.get("image") or ""),
            }
            col_by_id[cid] = col_entry
            for contained in col.get("contains") or []:
                if not isinstance(contained, dict):
                    continue
                sid = str(contained.get("id") or "").strip()
                if sid:
                    skin_to_cols.setdefault(sid, []).append({"id": cid, "name": cname})

    crate_by_id: Dict[str, Dict[str, Any]] = {}
    skin_to_regular_crates: Dict[str, List[Dict[str, Any]]] = {}
    skin_to_souvenir_packages: Dict[str, List[Dict[str, Any]]] = {}

    if isinstance(crates_cn, list):
        for cr in crates_cn:
            if not isinstance(cr, dict):
                continue
            cr_id = str(cr.get("id") or "").strip()
            cr_name = str(cr.get("name") or "").strip()
            cr_type = str(cr.get("type") or "").strip()
            if not cr_id:
                continue
            crate_entry = {
                "id": cr_id,
                "name": cr_name,
                "type": cr_type,
                "first_sale_date": str(cr.get("first_sale_date") or ""),
                "image": str(cr.get("image") or ""),
            }
            crate_by_id[cr_id] = crate_entry
            is_sv = _is_souvenir_container(crate_entry)
            target_map = skin_to_souvenir_packages if is_sv else skin_to_regular_crates
            for list_key in ("contains", "contains_rare"):
                for contained in cr.get(list_key) or []:
                    if not isinstance(contained, dict):
                        continue
                    sid = str(contained.get("id") or "").strip()
                    if sid:
                        target_map.setdefault(sid, []).append(
                            {"id": cr_id, "name": cr_name, "type": cr_type}
                        )

    return col_by_id, crate_by_id, skin_to_cols, skin_to_regular_crates, skin_to_souvenir_packages


def _dedup_containers(
    raw_list: Iterable[Dict[str, Any]],
    lookup_by_id: Dict[str, Dict[str, Any]],
) -> List[Dict[str, str]]:
    """按 id 去重并回填权威中文名称。"""
    seen: set[str] = set()
    out: List[Dict[str, str]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or "").strip()
        auth_entry = lookup_by_id.get(cid, {})
        cname = str(auth_entry.get("name") or entry.get("name") or "").strip()
        dedup_key = cid or cname
        if not dedup_key or dedup_key in seen:
            continue
        seen.add(dedup_key)
        out.append({"id": cid, "name": cname})
    return out


def _split_and_dedup_crates(
    raw_list: Iterable[Dict[str, Any]],
    crate_by_id: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """将混合容器列表严格拆分为 (regular_crates, souvenir_packages) 并按 id 去重。"""
    raw_regular: List[Dict[str, Any]] = []
    raw_souvenir: List[Dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or "").strip()
        auth = crate_by_id.get(cid, {})
        merged = {
            "id": cid,
            "name": str(auth.get("name") or entry.get("name") or "").strip(),
            "type": str(auth.get("type") or entry.get("type") or "").strip(),
        }
        if _is_souvenir_container(merged):
            raw_souvenir.append(merged)
        else:
            raw_regular.append(merged)
    return (
        _dedup_containers(raw_regular, crate_by_id),
        _dedup_containers(raw_souvenir, crate_by_id),
    )


def _merge_skins_and_build_catalog(
    skins_en: Any,
    skins_cn: Any,
    collections_cn: Any,
    crates_cn: Any,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """
    按 skin.id 合并 en/skins.json 与 zh-CN/skins.json，补全权威中文收藏品/武器箱/纪念包信息，
    同时生成用于写入 items_catalog 的全磨损/暗金/纪念品变体清单。
    """
    (
        col_by_id,
        crate_by_id,
        skin_to_cols,
        skin_to_regular_crates,
        skin_to_souvenir_packages,
    ) = _build_container_maps(collections_cn, crates_cn)

    cn_by_id: Dict[str, Dict[str, Any]] = {}
    if isinstance(skins_cn, list):
        for s in skins_cn:
            if isinstance(s, dict) and s.get("id"):
                cn_by_id[str(s["id"])] = s

    en_list = skins_en if isinstance(skins_en, list) else []
    items_meta: Dict[str, Dict[str, Any]] = {}
    catalog_variants: List[Dict[str, Any]] = []

    for s_en in en_list:
        if not isinstance(s_en, dict):
            continue
        sid = str(s_en.get("id") or "").strip()
        s_cn = cn_by_id.get(sid, {}) if sid else {}

        base_name_en = extract_base_name_en(str(s_en.get("name") or ""))
        if not base_name_en:
            continue
        base_name_cn = str(s_cn.get("name") or "").strip()
        image_url = str(s_en.get("image") or s_cn.get("image") or "").strip()

        rarity_cn = s_cn.get("rarity") if isinstance(s_cn.get("rarity"), dict) else {}
        rarity_en = s_en.get("rarity") if isinstance(s_en.get("rarity"), dict) else {}
        rarity_name = str(rarity_cn.get("name") or rarity_en.get("name") or "").strip()
        rarity_color = str(rarity_cn.get("color") or rarity_en.get("color") or "").strip()

        raw_cols: List[Dict[str, Any]] = []
        raw_cols.extend(s_cn.get("collections") or [])
        raw_cols.extend(s_en.get("collections") or [])
        if sid and sid in skin_to_cols:
            raw_cols.extend(skin_to_cols[sid])
        collections = _dedup_containers(raw_cols, col_by_id)

        raw_crates: List[Dict[str, Any]] = []
        raw_crates.extend(s_cn.get("crates") or [])
        raw_crates.extend(s_en.get("crates") or [])
        if sid and sid in skin_to_regular_crates:
            raw_crates.extend(skin_to_regular_crates[sid])
        if sid and sid in skin_to_souvenir_packages:
            raw_crates.extend(skin_to_souvenir_packages[sid])

        regular_crates, souvenir_packages = _split_and_dedup_crates(raw_crates, crate_by_id)
        is_collection_only = len(collections) > 0 and len(regular_crates) == 0

        min_float = _to_float_or_none(s_en.get("min_float"))
        max_float = _to_float_or_none(s_en.get("max_float"))

        items_meta[base_name_en] = {
            "base_name_en": base_name_en,
            "base_name_cn": base_name_cn,
            "image_url": image_url,
            "rarity_name": rarity_name,
            "rarity_color": rarity_color,
            "collections": collections,
            "crates": regular_crates,
            "souvenir_packages": souvenir_packages,
            "is_collection_only": is_collection_only,
            "min_float": min_float,
            "max_float": max_float,
        }

        wears_en = s_en.get("wears") or []
        wears_cn_map: Dict[str, str] = {}
        for wc in s_cn.get("wears") or []:
            if isinstance(wc, dict) and wc.get("id"):
                wears_cn_map[str(wc["id"])] = str(wc.get("name") or "").strip()

        prefixes: List[Tuple[str, str]] = [("", "")]
        if bool(s_en.get("stattrak")):
            prefixes.append(("StatTrak™ ", "StatTrak™ "))
        if bool(s_en.get("souvenir")):
            prefixes.append(("Souvenir ", "纪念品 "))

        if wears_en:
            for w_en in wears_en:
                if not isinstance(w_en, dict):
                    continue
                wear_en_name = str(w_en.get("name") or "").strip()
                if not wear_en_name:
                    continue
                wear_id = str(w_en.get("id") or "")
                wear_cn_name = wears_cn_map.get(wear_id) or WEAR_EN_TO_CN.get(wear_en_name, "")
                for en_pfx, cn_pfx in prefixes:
                    mhn = _build_prefixed_name(en_pfx, base_name_en, f"({wear_en_name})")
                    if base_name_cn:
                        cn_full = _build_prefixed_name(
                            cn_pfx,
                            base_name_cn,
                            f"({wear_cn_name})" if wear_cn_name else f"({wear_en_name})",
                        )
                    else:
                        cn_full = ""
                    catalog_variants.append({"marketHashName": mhn, "name": cn_full})
        else:
            for en_pfx, cn_pfx in prefixes:
                mhn = _build_prefixed_name(en_pfx, base_name_en, "")
                cn_full = _build_prefixed_name(cn_pfx, base_name_cn, "") if base_name_cn else ""
                catalog_variants.append({"marketHashName": mhn, "name": cn_full})

    return items_meta, catalog_variants


def _build_prefixed_name(prefix: str, base_name: str, suffix: str) -> str:
    """规范拼接前缀（处理 '★ ' 位置）、基础名与磨损后缀。"""
    clean_base = base_name.strip()
    if prefix and clean_base.startswith("★ "):
        core = f"★ {prefix}{clean_base[2:].strip()}"
    elif prefix:
        core = f"{prefix}{clean_base}"
    else:
        core = clean_base
    if suffix:
        return f"{core} {suffix}".strip()
    return core


def _upsert_skin_metadata_rows(db: Database, items_meta: Dict[str, Dict[str, Any]], now_ts: int) -> int:
    """批量幂等写入 skin_metadata 表（含 souvenir_packages_json）。"""
    ensure_skin_metadata_schema(db)
    if not items_meta:
        return 0

    records: List[Dict[str, Any]] = []
    for base_name_en, item in items_meta.items():
        records.append(
            {
                "base_name_en": base_name_en,
                "base_name_cn": str(item.get("base_name_cn") or ""),
                "image_url": str(item.get("image_url") or ""),
                "rarity_name": str(item.get("rarity_name") or ""),
                "rarity_color": str(item.get("rarity_color") or ""),
                "collections": item.get("collections") or [],
                "crates": item.get("crates") or [],
                "souvenir_packages": item.get("souvenir_packages") or [],
                "is_collection_only": bool(item.get("is_collection_only")),
                "min_float": _to_float_or_none(item.get("min_float")),
                "max_float": _to_float_or_none(item.get("max_float")),
                "updated_at": now_ts,
            }
        )
    return db.upsert_skin_metadata(records)


def _upsert_catalog_preserving_cn(db: Database, catalog_variants: List[Dict[str, Any]]) -> int:
    """
    将 ByMykel 全量中英文枪皮写入 items_catalog，严格保护已有非空且非英文原名的 cn_name
    （如 BUILTIN_CATALOG 中的 '小绿怪' 等社区俗称不被覆盖）。
    """
    if not catalog_variants:
        return 0

    try:
        sig = inspect.signature(db.upsert_catalog_items)
        if "preserve_existing_cn" in sig.parameters:
            return db.upsert_catalog_items(catalog_variants, preserve_existing_cn=True)  # type: ignore[call-arg]
    except (TypeError, ValueError):
        pass

    now = int(time.time())
    rows = []
    for it in catalog_variants:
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
        for en_w, cn_w in WEAR_EN_TO_CN.items():
            if f"({en_w})" in mhn:
                wear_cn = cn_w
                break
        skin_cn = (
            cn_name.split(" | ")[1].split("(")[0].split("（")[0].strip()
            if " | " in cn_name
            else cn_name
        )
        rows.append((mhn, cn_name, weapon, skin_cn, wear_cn, is_st, is_sv, "[]", now))

    if not rows:
        return 0

    with db.connect() as conn:
        conn.executemany(
            """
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
                updated_at = excluded.updated_at
            """,
            rows,
        )
    return len(rows)


def load_meta_cache_into_db(
    db: Database,
    cache_path: Path = DEFAULT_META_CACHE_PATH,
) -> int:
    """
    从本地轻量缓存 data/csgo_api_meta_cache.json 静默导入 SQLite skin_metadata 表，
    并自动按 _is_souvenir_container 规则将赛事纪念包与收藏包拆分至 souvenir_packages。
    """
    ensure_skin_metadata_schema(db)
    path = Path(cache_path)
    if not path.exists():
        return 0

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return 0

    if not isinstance(payload, dict):
        return 0

    items_raw = payload.get("items")
    if not isinstance(items_raw, dict) or not items_raw:
        return 0

    now_ts = int(payload.get("synced_at") or time.time())
    normalized_items: Dict[str, Dict[str, Any]] = {}
    for key, val in items_raw.items():
        if not isinstance(val, dict):
            continue
        base_en = extract_base_name_en(str(val.get("base_name_en") or key))
        if not base_en:
            continue
        cols = val.get("collections") if isinstance(val.get("collections"), list) else []
        raw_crates = val.get("crates") if isinstance(val.get("crates"), list) else []
        existing_sv = val.get("souvenir_packages") if isinstance(val.get("souvenir_packages"), list) else []

        regular_crates: List[Dict[str, str]] = []
        split_sv: List[Dict[str, str]] = []
        for entry in raw_crates:
            if not isinstance(entry, dict):
                continue
            clean_entry = {
                "id": str(entry.get("id") or "").strip(),
                "name": str(entry.get("name") or "").strip(),
            }
            if _is_souvenir_container(entry):
                split_sv.append(clean_entry)
            else:
                regular_crates.append(clean_entry)

        souvenir_packages = _dedup_containers(list(existing_sv) + split_sv, {})
        if split_sv or "is_collection_only" not in val:
            is_col_only = len(cols) > 0 and len(regular_crates) == 0
        else:
            is_col_only = bool(val.get("is_collection_only"))

        normalized_items[base_en] = {
            "base_name_en": base_en,
            "base_name_cn": str(val.get("base_name_cn") or ""),
            "image_url": str(val.get("image_url") or ""),
            "rarity_name": str(val.get("rarity_name") or ""),
            "rarity_color": str(val.get("rarity_color") or ""),
            "collections": cols,
            "crates": regular_crates,
            "souvenir_packages": souvenir_packages,
            "is_collection_only": is_col_only,
            "min_float": _to_float_or_none(val.get("min_float")),
            "max_float": _to_float_or_none(val.get("max_float")),
        }

    return _upsert_skin_metadata_rows(db, normalized_items, now_ts)


def sync_csgo_api_metadata(
    db: Database,
    *,
    cache_path: Path = DEFAULT_META_CACHE_PATH,
    proxy_url: Optional[str] = None,
    force_network: bool = False,
) -> Dict[str, Any]:
    """
    同步 ByMykel/CSGO-API 元数据到 SQLite 与本地缓存。
    - force_network=False：严禁发起外网请求，仅从本地缓存静默导入（用于服务启动或离线兜底）。
    - force_network=True：按代理优先级尝试 GitHub Raw -> jsDelivr 镜像；全部失败则降级读本地缓存，绝不抛异常阻断主流程。
    """
    ensure_skin_metadata_schema(db)
    cache_file = Path(cache_path)

    if not force_network:
        count = load_meta_cache_into_db(db, cache_path=cache_file)
        if count > 0:
            return {
                "ok": True,
                "synced_count": count,
                "catalog_count": 0,
                "source": "local_cache",
                "cache_path": str(cache_file),
            }
        return {
            "ok": False,
            "synced_count": 0,
            "catalog_count": 0,
            "source": "offline_empty",
            "cache_path": str(cache_file),
        }

    resolved_proxy = _resolve_proxy_url(db, proxy_url)
    fetched: Dict[str, Any] = {}
    sources_used: List[str] = []
    errors: List[str] = []

    for key, (lang, file_name) in DATA_ENDPOINTS.items():
        try:
            data, src = _fetch_endpoint_with_mirror(lang, file_name, proxy=resolved_proxy, timeout=20)
            fetched[key] = data
            sources_used.append(src)
        except Exception as exc:
            errors.append(f"{lang}/{file_name}.json: {exc}")

    skins_en = fetched.get("skins_en")
    skins_cn = fetched.get("skins_cn")
    if isinstance(skins_en, list) and skins_en:
        items_meta, catalog_variants = _merge_skins_and_build_catalog(
            skins_en=skins_en,
            skins_cn=skins_cn if isinstance(skins_cn, list) else [],
            collections_cn=fetched.get("collections_cn") or [],
            crates_cn=fetched.get("crates_cn") or [],
        )
        now_ts = int(time.time())
        source_label = "github_raw"
        if sources_used and all(s == "jsdelivr_cdn" for s in sources_used):
            source_label = "jsdelivr_cdn"
        elif "jsdelivr_cdn" in sources_used and "github_raw" in sources_used:
            source_label = "github_raw+jsdelivr_cdn"

        cache_payload = {
            "version": 2,
            "synced_at": now_ts,
            "source": source_label,
            "items": items_meta,
        }
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(cache_payload, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            errors.append(f"写入本地缓存失败: {exc}")

        synced_count = _upsert_skin_metadata_rows(db, items_meta, now_ts)
        catalog_count = _upsert_catalog_preserving_cn(db, catalog_variants)
        return {
            "ok": synced_count > 0,
            "synced_count": synced_count,
            "catalog_count": catalog_count,
            "source": source_label,
            "proxy_used": resolved_proxy or "",
            "errors": errors,
            "cache_path": str(cache_file),
        }

    fallback_count = load_meta_cache_into_db(db, cache_path=cache_file)
    if fallback_count > 0:
        return {
            "ok": True,
            "synced_count": fallback_count,
            "catalog_count": 0,
            "source": "local_cache_fallback",
            "proxy_used": resolved_proxy or "",
            "errors": errors,
            "cache_path": str(cache_file),
        }

    return {
        "ok": False,
        "synced_count": 0,
        "catalog_count": 0,
        "source": "offline_empty",
        "proxy_used": resolved_proxy or "",
        "errors": errors,
        "cache_path": str(cache_file),
    }


def format_skin_meta_summary(
    meta: Optional[Dict[str, Any]],
    *,
    is_souvenir: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    标准化单品 skin_meta 输出字典，自动区分普通/暗金款与纪念品款：
    - 非纪念品款仅查看常规武器箱（忽略纪念包），凡属收藏品且无常规武器箱即标为“纯收藏品·稀缺/炼金材料”；
    - 纪念品款优先展示对应纪念包列表。
    """
    if not meta:
        return None

    collections = meta.get("collections")
    if not isinstance(collections, list):
        collections = []
    raw_crates = meta.get("crates")
    if not isinstance(raw_crates, list):
        raw_crates = []
    raw_sv = meta.get("souvenir_packages")
    if not isinstance(raw_sv, list):
        raw_sv = []

    regular_crates: List[Dict[str, str]] = []
    extra_sv: List[Dict[str, str]] = []
    for c in raw_crates:
        if not isinstance(c, dict):
            continue
        clean = {
            "id": str(c.get("id") or "").strip(),
            "name": str(c.get("name") or "").strip(),
        }
        if _is_souvenir_container(c):
            extra_sv.append(clean)
        else:
            regular_crates.append(clean)
    souvenir_packages = _dedup_containers(list(raw_sv) + extra_sv, {})

    container_badge = ""
    if is_souvenir:
        crates = souvenir_packages or regular_crates
        is_col_only = False
        pkg_names = [
            str(c.get("name") or "").strip() for c in crates if isinstance(c, dict) and c.get("name")
        ]
        if pkg_names:
            first_pkg = pkg_names[0]
            container_badge = (
                f"纪念包: {first_pkg}" if len(pkg_names) == 1 else f"纪念包: {first_pkg} 等{len(pkg_names)}款"
            )
    else:
        crates = regular_crates
        if collections:
            is_col_only = len(regular_crates) == 0
        else:
            is_col_only = bool(meta.get("is_collection_only")) and len(regular_crates) == 0 and len(souvenir_packages) == 0

        if is_col_only:
            container_badge = "纯收藏品·稀缺/炼金材料"
        elif crates:
            crate_names = [
                str(c.get("name") or "").strip() for c in crates if isinstance(c, dict) and c.get("name")
            ]
            if crate_names:
                first_crate = crate_names[0]
                container_badge = (
                    f"武器箱: {first_crate}" if len(crate_names) == 1 else f"武器箱: {first_crate} 等{len(crate_names)}款"
                )

    return {
        "base_name_en": str(meta.get("base_name_en") or ""),
        "base_name_cn": str(meta.get("base_name_cn") or ""),
        "image_url": str(meta.get("image_url") or ""),
        "rarity_name": str(meta.get("rarity_name") or ""),
        "rarity_color": str(meta.get("rarity_color") or ""),
        "collections": collections,
        "crates": crates,
        "souvenir_packages": souvenir_packages,
        "is_collection_only": is_col_only,
        "is_souvenir": bool(is_souvenir),
        "container_badge": container_badge,
        "min_float": _to_float_or_none(meta.get("min_float")),
        "max_float": _to_float_or_none(meta.get("max_float")),
    }


def get_skin_meta_for_mhn(db: Database, market_hash_name: str) -> Optional[Dict[str, Any]]:
    """
    根据 marketHashName 只读查询 SQLite skin_metadata，支持剥离磨损/暗金/纪念品、
    去 '★ ' 及去括号后缀（如 '(Phase 2)'）多级回退匹配，并按是否 Souvenir 动态判定容器归属。
    （迁移由 Database.init_schema 统一完成，查询路径不执行 DDL）。
    """
    raw_mhn = str(market_hash_name or "").strip()
    base_name = extract_base_name_en(raw_mhn)
    if not base_name:
        return None
    is_sv = raw_mhn.startswith("Souvenir ")

    row = None
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM skin_metadata WHERE base_name_en = ?",
            (base_name,),
        ).fetchone()

        if row is None:
            candidates = _build_lookup_candidates(base_name)
            if candidates:
                placeholders = ", ".join("?" for _ in candidates)
                rows = conn.execute(
                    f"SELECT * FROM skin_metadata WHERE lower(base_name_en) IN ({placeholders})",
                    candidates,
                ).fetchall()
                if not rows:
                    core_key = candidates[-1]
                    if core_key:
                        rows = conn.execute(
                            "SELECT * FROM skin_metadata WHERE lower(base_name_en) LIKE ?",
                            (f"%{core_key}%",),
                        ).fetchall()
                if rows:
                    cand_rank = {c: idx for idx, c in enumerate(candidates)}
                    best_rank = len(candidates) + 10
                    for r in rows:
                        r_cands = _build_lookup_candidates(r["base_name_en"])
                        for rc in r_cands:
                            if rc in cand_rank and cand_rank[rc] < best_rank:
                                best_rank = cand_rank[rc]
                                row = r

    if row is None:
        return None

    row_keys = set(row.keys())
    try:
        collections = json.loads(row["collections_json"] or "[]")
    except ValueError:
        collections = []
    try:
        crates = json.loads(row["crates_json"] or "[]")
    except ValueError:
        crates = []
    try:
        souvenir_packages = (
            json.loads(row["souvenir_packages_json"] or "[]")
            if "souvenir_packages_json" in row_keys
            else []
        )
    except ValueError:
        souvenir_packages = []

    raw_meta = {
        "base_name_en": row["base_name_en"],
        "base_name_cn": row["base_name_cn"],
        "image_url": row["image_url"],
        "rarity_name": row["rarity_name"],
        "rarity_color": row["rarity_color"],
        "collections": collections if isinstance(collections, list) else [],
        "crates": crates if isinstance(crates, list) else [],
        "souvenir_packages": souvenir_packages if isinstance(souvenir_packages, list) else [],
        "is_collection_only": bool(row["is_collection_only"]),
        "min_float": row["min_float"],
        "max_float": row["max_float"],
    }
    return format_skin_meta_summary(raw_meta, is_souvenir=is_sv)


def build_platform_links(
    market_hash_name: str,
    platforms: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, str]:
    """
    构造悠悠有品 / 网易 BUFF / Steam 社区市场 / CSFloat 直达链接：
    优先使用平台有效 platformItemId 精确跳转，缺失时降级为关键词直达搜索链接。
    """
    mhn = str(market_hash_name or "").strip()
    encoded_mhn = quote(mhn, safe="")

    pmap: Dict[str, Dict[str, Any]] = {}
    for entry in platforms or []:
        if not isinstance(entry, dict):
            continue
        pname = str(entry.get("platform") or "").strip().upper()
        if pname:
            pmap[pname] = entry

    yp_id = str((pmap.get("YOUPIN") or {}).get("platformItemId") or "").strip()
    if yp_id.isdigit() and int(yp_id) > 0:
        youpin_url = (
            f"https://www.youpin898.com/market/goods-list?listType=10&templateId={yp_id}&gameId=730"
        )
    else:
        youpin_url = f"https://www.youpin898.com/market/csgo?search={encoded_mhn}"

    bf_id = str((pmap.get("BUFF") or {}).get("platformItemId") or "").strip()
    if bf_id and bf_id not in {"0", "None", "null"}:
        buff_url = f"https://buff.163.com/goods/{quote(bf_id, safe='')}?from=market#tab=selling"
    else:
        buff_url = f"https://buff.163.com/market/csgo#tab=selling&search={encoded_mhn}"

    steam_url = f"https://steamcommunity.com/market/listings/730/{encoded_mhn}"
    csfloat_url = f"https://csfloat.com/search?market_hash_name={encoded_mhn}"

    return {
        "youpin": youpin_url,
        "buff": buff_url,
        "steam": steam_url,
        "csfloat": csfloat_url,
    }


def _to_float_or_none(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
