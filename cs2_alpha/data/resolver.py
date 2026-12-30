"""中文俗称 / 笔记批量解析与 SteamDT marketHashName 精准匹配器（支持中文紧邻、尾数护栏与俗称热加载）。"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cs2_alpha.data import csgo_api_metadata
from cs2_alpha.data.db import BASE_DIR, Database
from cs2_alpha.data.steamdt_client import SteamDTClient, SteamDTQuotaError

# 模块级导出（支持单元测试直接 patch resolver 或 csgo_api_metadata 中的属性）
DEFAULT_META_CACHE_PATH = csgo_api_metadata.DEFAULT_META_CACHE_PATH
load_meta_cache_into_db = csgo_api_metadata.load_meta_cache_into_db
_ORIG_DEFAULT_META_CACHE_PATH = csgo_api_metadata.DEFAULT_META_CACHE_PATH
_ORIG_LOAD_META_CACHE_INTO_DB = csgo_api_metadata.load_meta_cache_into_db

NICKNAMES_JSON_PATH = BASE_DIR / "data" / "cs2_nicknames.json"

WEAR_PATTERNS: List[Tuple[re.Pattern[str], str, str]] = [
    (
        re.compile(r"(崭新出厂|崭新|(?<![A-Za-z0-9])FN(?![A-Za-z0-9])|Factory\s*New)", re.IGNORECASE),
        "Factory New",
        "崭新出厂",
    ),
    (
        re.compile(r"(略有磨损|略磨|微磨|(?<![A-Za-z0-9])MW(?![A-Za-z0-9])|Minimal\s*Wear)", re.IGNORECASE),
        "Minimal Wear",
        "略有磨损",
    ),
    (
        re.compile(r"(久经沙场|久经|酒精|(?<![A-Za-z0-9])FT(?![A-Za-z0-9])|Field-Tested)", re.IGNORECASE),
        "Field-Tested",
        "久经沙场",
    ),
    (
        re.compile(r"(破损不堪|破损|(?<![A-Za-z0-9])WW(?![A-Za-z0-9])|Well-Worn)", re.IGNORECASE),
        "Well-Worn",
        "破损不堪",
    ),
    (
        re.compile(r"(战痕累累|战痕|(?<![A-Za-z0-9])BS(?![A-Za-z0-9])|Battle-Scarred)", re.IGNORECASE),
        "Battle-Scarred",
        "战痕累累",
    ),
]

_ANY_WEAR_PAREN_RE = re.compile(
    r"\((Factory New|Minimal Wear|Field-Tested|Well-Worn|Battle-Scarred)\)",
    re.IGNORECASE,
)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

SPECIAL_STYLE_PATTERNS: List[Tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?<![A-Za-z0-9])(P1|Phase\s*1)(?![A-Za-z0-9])", re.IGNORECASE), "p1"),
    (re.compile(r"(?<![A-Za-z0-9])(P2|Phase\s*2)(?![A-Za-z0-9])", re.IGNORECASE), "p2"),
    (re.compile(r"(?<![A-Za-z0-9])(P3|Phase\s*3)(?![A-Za-z0-9])", re.IGNORECASE), "p3"),
    (re.compile(r"(?<![A-Za-z0-9])(P4|Phase\s*4)(?![A-Za-z0-9])", re.IGNORECASE), "p4"),
    (re.compile(r"(红宝石|(?<![A-Za-z0-9])ruby(?![A-Za-z0-9]))", re.IGNORECASE), "ruby"),
    (re.compile(r"(绿宝石|(?<![A-Za-z0-9])emerald(?![A-Za-z0-9]))", re.IGNORECASE), "emerald"),
    (re.compile(r"(蓝宝石|(?<![A-Za-z0-9])sapphire(?![A-Za-z0-9]))", re.IGNORECASE), "sapphire"),
    (re.compile(r"(黑珍珠|(?<![A-Za-z0-9])blackpearl(?![A-Za-z0-9]))", re.IGNORECASE), "blackpearl"),
    (re.compile(r"(单蓝|(?<![A-Za-z0-9])singleblue(?![A-Za-z0-9]))", re.IGNORECASE), "singleblue"),
    (re.compile(r"(?<![A-Za-z0-9])T1(?![A-Za-z0-9])", re.IGNORECASE), "t1"),
    (re.compile(r"(?<![A-Za-z0-9])T2(?![A-Za-z0-9])", re.IGNORECASE), "t2"),
    (re.compile(r"(?<![A-Za-z0-9])T3(?![A-Za-z0-9])", re.IGNORECASE), "t3"),
    (re.compile(r"(?<![A-Za-z0-9])T4(?![A-Za-z0-9])", re.IGNORECASE), "t4"),
]

WEAPON_ALIASES: Dict[str, str] = {
    "usp消音版": "USP-S",
    "usp消音型": "USP-S",
    "usp-s": "USP-S",
    "usp": "USP-S",
    "m4a1消音版": "M4A1-S",
    "m4a1消音型": "M4A1-S",
    "m4a1-s": "M4A1-S",
    "m4a1": "M4A1-S",
    "m4a4": "M4A4",
    "ak47": "AK-47",
    "ak-47": "AK-47",
    "ak": "AK-47",
    "法玛斯": "FAMAS",
    "famas": "FAMAS",
    "沙漠之鹰": "Desert Eagle",
    "沙鹰": "Desert Eagle",
    "格洛克18型": "Glock-18",
    "格洛克": "Glock-18",
    "glock": "Glock-18",
    "tec9": "Tec-9",
    "tec-9": "Tec-9",
    "mac10": "MAC-10",
    "mac-10": "MAC-10",
    "awp": "AWP",
    "加利尔ar": "Galil AR",
    "加利尔": "Galil AR",
    "aug": "AUG",
    "sg553": "SG 553",
    "ssg08": "SSG 08",
    "鸟狙": "SSG 08",
    "scar20": "SCAR-20",
    "scar-20": "SCAR-20",
    "g3sg1": "G3SG1",
    "mp9": "MP9",
    "mp7": "MP7",
    "mp5sd": "MP5-SD",
    "mp5": "MP5-SD",
    "ump45": "UMP-45",
    "ump-45": "UMP-45",
    "pp野牛": "PP-Bizon",
    "野牛": "PP-Bizon",
    "p250": "P250",
    "p2000": "P2000",
    "fn57": "Five-SeveN",
    "57": "Five-SeveN",
    "cz75自动手枪": "CZ75-Auto",
    "cz75": "CZ75-Auto",
    "r8左轮手枪": "R8 Revolver",
    "r8": "R8 Revolver",
    "双持贝瑞塔": "Dual Berettas",
    "p90": "P90",
    "电击枪": "Zeus x27",
    "宙斯x27电击枪": "Zeus x27",
    "蝴蝶刀": "Butterfly Knife",
    "爪子刀": "Karambit",
    "m9刺刀": "M9 Bayonet",
    "刺刀": "Bayonet",
    "折叠刀": "Flip Knife",
    "穿肠刀": "Gut Knife",
    "猎杀者匕首": "Huntsman Knife",
    "弯刀": "Falchion Knife",
    "暗影双匕": "Shadow Daggers",
    "鲍伊猎刀": "Bowie Knife",
    "熊刀": "Ursus Knife",
    "短剑": "Stiletto Knife",
    "锯齿爪刀": "Talon Knife",
    "折刀": "Navaja Knife",
    "海豹短刀": "Classic Knife",
    "骷髅匕首": "Skeleton Knife",
    "流浪者匕首": "Nomad Knife",
    "伞绳匕首": "Paracord Knife",
    "求生匕首": "Survival Knife",
    "廓尔喀刀": "Kukri Knife",
    "运动手套": "Sport Gloves",
    "专业手套": "Specialist Gloves",
    "驾驶手套": "Driver Gloves",
    "手部束带": "Hand Wraps",
    "摩托手套": "Moto Gloves",
    "九头蛇手套": "Hydra Gloves",
    "血猎手套": "Bloodhound Gloves",
    "狂牙手套": "Broken Fang Gloves",
}

SKIN_NICKNAMES: Dict[str, str] = {
    "小绿怪": "Monster Mashup",
    "绿色层压板": "Green Laminate",
    "雅典娜之眼": "Eye of Athena",
    "元素轮廓": "Valence",
    "核子剧毒": "Toxic",
    "遥控": "Remote Control",
    "核子花园": "Nuclear Garden",
    "轻轨": "Light Rail",
    "红色轮胎": "Red Tire",
    "炼狱之火": "Hellish",
    "简报": "Briefing",
    "火神": "Vulcan",
    "燃料喷射器": "Fuel Injector",
    "红线": "Redline",
    "表面淬火": "Case Hardened",
    "二西莫夫": "Asiimov",
    "印花集": "Printstream",
    "渐变之色": "Fade",
    "多普勒": "Doppler",
    "伽玛多普勒": "Gamma Doppler",
}

# 预先按长度降序排列武器别名前缀，用于拆解无空格连写的中英文词（如 "沙鹰轻轨" / "AK47火神"）
_SORTED_WEAPON_PREFIXES: List[str] = sorted(WEAPON_ALIASES.keys(), key=len, reverse=True)
_WEAPON_ENGLISH_NAMES_LOWER = {v.lower() for v in WEAPON_ALIASES.values()}
_SORTED_WEAPON_EN_DESC: List[str] = sorted(set(WEAPON_ALIASES.values()), key=len, reverse=True)

# 武器型号与常见赛事年份编号集合，避免被裸尾数当作参考价
_GUARDED_MODEL_NUMBERS = {"47", "18", "553", "250", "90", "2000"}
_GUARDED_WEAPON_PREFIX_RE = re.compile(
    r"(?:AK-47|AK|M4A1-S|M4A1|M4A4|P250|P2000|P90|P|MP9|MP7|MP5-SD|MP5|MP|MAC-10|MAC|"
    r"Tec-9|Tec|Glock-18|Glock|格洛克|SG\s*553|SG|SSG\s*08|SSG|SCAR-20|SCAR|UMP-45|UMP|"
    r"CZ75|R8|Zeus|553|250)$",
    re.IGNORECASE,
)

_NICKNAMES_LOCK = threading.Lock()
_NICKNAMES_CACHE_PATH: Optional[Path] = None
_NICKNAMES_CACHE_MTIME: Optional[int] = None
_NICKNAMES_CACHE_MERGED: Dict[str, str] = dict(SKIN_NICKNAMES)


def _is_valid_nickname_target(val: str) -> bool:
    """校验俗称映射值：必须为纯皮肤英文名或标准 '武器 | 皮肤' 带竖线格式。"""
    clean = str(val or "").strip()
    if not clean:
        return False
    if "|" in clean:
        parts = clean.split(" | ")
        return len(parts) == 2 and bool(parts[0].strip()) and bool(parts[1].strip())
    # 严禁写入带武器前缀却缺少竖线的全称（如 "AWP Dragon Lore"）
    low = clean.lower()
    for w in _SORTED_WEAPON_EN_DESC:
        if low.startswith(w.lower() + " "):
            return False
    return True


def get_skin_nicknames(json_path: Optional[Path] = None) -> Dict[str, str]:
    """热加载 data/cs2_nicknames.json（按文件 mtime_ns 自动感知变更）并与内置俗称表合并。"""
    global _NICKNAMES_CACHE_PATH, _NICKNAMES_CACHE_MTIME, _NICKNAMES_CACHE_MERGED

    path = Path(json_path) if json_path is not None else NICKNAMES_JSON_PATH
    with _NICKNAMES_LOCK:
        if not path.exists():
            return dict(SKIN_NICKNAMES)
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            return dict(SKIN_NICKNAMES)

        if (
            _NICKNAMES_CACHE_PATH == path
            and _NICKNAMES_CACHE_MTIME == mtime_ns
            and _NICKNAMES_CACHE_MERGED
        ):
            return dict(_NICKNAMES_CACHE_MERGED)

        merged = dict(SKIN_NICKNAMES)
        try:
            raw_obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw_obj, dict):
                for k, v in raw_obj.items():
                    key_str = str(k or "").strip()
                    val_str = str(v or "").strip()
                    if key_str and _is_valid_nickname_target(val_str):
                        merged[key_str] = val_str
        except Exception:
            pass

        _NICKNAMES_CACHE_PATH = path
        _NICKNAMES_CACHE_MTIME = mtime_ns
        _NICKNAMES_CACHE_MERGED = merged
        return dict(merged)


def parse_candidate_line(line: str) -> Dict[str, Any]:
    """解析单行初选文本，剥离分组、磨损、StatTrak/纪念品、特殊款式与参考价（带中文紧邻与型号年份护栏）。"""
    text = line.strip()
    group_name = ""
    grp_match = re.match(r"^\[([^\]]+)\]\s*(.+)$", text)
    if grp_match:
        group_name = grp_match.group(1).strip()
        text = grp_match.group(2).strip()

    note_ref_price: Optional[float] = None
    ref_match = re.search(r"(?:参考价?|参考|目标|笔记|@|[¥￥])\s*[:：]?\s*(\d+(?:\.\d+)?)\s*元?", text)
    if ref_match:
        note_ref_price = float(ref_match.group(1))
        text = (text[: ref_match.start()] + " " + text[ref_match.end() :]).strip()
    else:
        yuan_match = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*元(?=\s|$)", text)
        if yuan_match:
            note_ref_price = float(yuan_match.group(1))
            text = (text[: yuan_match.start()] + " " + text[yuan_match.end() :]).strip()
        else:
            tail_num = re.search(r"\s+(\d+(?:\.\d+)?)\s*$", text)
            if tail_num:
                raw_num = tail_num.group(1)
                prefix_before = text[: tail_num.start()].strip()
                is_weapon_prefix = bool(_GUARDED_WEAPON_PREFIX_RE.search(prefix_before))
                is_guarded_int = False
                if "." not in raw_num and raw_num.isdigit():
                    num_int = int(raw_num)
                    if raw_num in _GUARDED_MODEL_NUMBERS or (2014 <= num_int <= 2030):
                        is_guarded_int = True
                if not is_weapon_prefix and not is_guarded_int:
                    note_ref_price = float(raw_num)
                    text = prefix_before

    want_stattrak = bool(
        re.search(r"(StatTrak|暗金|计数器|(?<![A-Za-z0-9])ST(?![A-Za-z0-9]))", text, re.IGNORECASE)
    )
    want_souvenir = bool(re.search(r"(Souvenir|纪念品)", text, re.IGNORECASE))
    text_clean = re.sub(
        r"(StatTrak™?|暗金|计数器|(?<![A-Za-z0-9])ST(?![A-Za-z0-9])|Souvenir|纪念品)",
        " ",
        text,
        flags=re.IGNORECASE,
    )

    wear_en = ""
    wear_cn = ""
    for pat, w_en, w_cn in WEAR_PATTERNS:
        m = pat.search(text_clean)
        if m:
            wear_en = w_en
            wear_cn = w_cn
            text_clean = pat.sub(" ", text_clean)
            break

    special_style = ""
    for pat, style in SPECIAL_STYLE_PATTERNS:
        if pat.search(text_clean):
            special_style = style
            text_clean = pat.sub(" ", text_clean)
            break

    text_clean = re.sub(r"[()（）\[\]【】|｜]+", " ", text_clean)
    text_clean = re.sub(r"\s+", " ", text_clean).strip()

    return {
        "raw": line.strip(),
        "group_name": group_name,
        "core_query": text_clean,
        "wear_en": wear_en,
        "wear_cn": wear_cn,
        "want_stattrak": want_stattrak,
        "want_souvenir": want_souvenir,
        "special_style": special_style,
        "note_ref_price": note_ref_price,
    }


def split_batch_text(raw_text: str) -> List[str]:
    lines = []
    for chunk in re.split(r"[\r\n;；、]+", raw_text.strip()):
        s = chunk.strip()
        if s:
            lines.append(s)
    return lines


def _split_glued_token(tok: str, nicknames: Optional[Dict[str, str]] = None) -> List[str]:
    """
    拆解无空格连写的中英文/中文混合词（例如 '沙鹰轻轨' -> ['沙鹰', '轻轨']、
    'AK47火神' -> ['AK47', '火神']）；对已完整命中别名表或纯英文型号的词不做拆解。
    """
    clean = tok.strip()
    if not clean:
        return []
    nick_map = nicknames if nicknames is not None else get_skin_nicknames()
    nick_low = {k.lower(): v for k, v in nick_map.items()}
    low = clean.lower()
    if low in WEAPON_ALIASES or clean in nick_map or low in nick_low:
        return [clean]

    for pfx in _SORTED_WEAPON_PREFIXES:
        if len(pfx) < 2 or not low.startswith(pfx) or len(clean) <= len(pfx):
            continue
        rest = clean[len(pfx) :].lstrip("-_· ")
        if not rest:
            continue
        if _CJK_CHAR_RE.search(pfx) or _CJK_CHAR_RE.search(rest):
            return [clean[: len(pfx)], rest]
    return [clean]


def _build_token_groups(raw_tokens: List[str]) -> Tuple[List[Tuple[str, str]], List[str], List[str]]:
    """
    构建语义对齐词位组：
    1) 展开连写中文/混写词；
    2) 优先按 3-gram -> 2-gram -> 1-gram 匹配 WEAPON_ALIASES 与热加载俗称词典，
       消除 'M4A1 消音型' / '格洛克 18 型' / 'USP 消音版' 分词后残留碎片导致的漏匹配。
    返回: (token_groups[(原始短语, 映射词)], 展开后原始词列表, 映射后词列表)
    """
    nick_map = get_skin_nicknames()
    nick_low = {k.lower(): v for k, v in nick_map.items()}

    expanded: List[str] = []
    for tok in raw_tokens:
        expanded.extend(_split_glued_token(tok, nicknames=nick_map))

    groups: List[Tuple[str, str]] = []
    idx = 0
    n = len(expanded)
    while idx < n:
        matched_span = 0
        matched_pair: Optional[Tuple[str, str]] = None
        for span in (3, 2, 1):
            if idx + span > n:
                continue
            chunk = expanded[idx : idx + span]
            raw_phrase = " ".join(chunk)
            compact_raw = "".join(chunk)
            compact_low = compact_raw.lower()
            spaced_low = raw_phrase.lower()

            if compact_low in WEAPON_ALIASES:
                matched_span = span
                matched_pair = (raw_phrase, WEAPON_ALIASES[compact_low])
                break
            if spaced_low in WEAPON_ALIASES:
                matched_span = span
                matched_pair = (raw_phrase, WEAPON_ALIASES[spaced_low])
                break
            if raw_phrase in nick_map:
                matched_span = span
                matched_pair = (raw_phrase, nick_map[raw_phrase])
                break
            if compact_raw in nick_map:
                matched_span = span
                matched_pair = (raw_phrase, nick_map[compact_raw])
                break
            if spaced_low in nick_low:
                matched_span = span
                matched_pair = (raw_phrase, nick_low[spaced_low])
                break
            if compact_low in nick_low:
                matched_span = span
                matched_pair = (raw_phrase, nick_low[compact_low])
                break

        if matched_pair is not None and matched_span > 0:
            groups.append(matched_pair)
            idx += matched_span
        else:
            tok = expanded[idx]
            groups.append((tok, tok))
            idx += 1

    raw_list = [g[0] for g in groups]
    translated_list = [g[1] for g in groups]
    return groups, raw_list, translated_list


def _term_in_haystack(term: str, haystack_lower: str, haystack_compact: str) -> bool:
    """判断单个词或短语是否命中候选条目（兼容空格与连字符差异）。"""
    t = term.strip().lower()
    if not t:
        return True
    if t in haystack_lower:
        return True
    t_compact = re.sub(r"[\s\-|｜_]+", "", t)
    if len(t_compact) >= 2 and t_compact in haystack_compact:
        return True
    return False


def _extract_skin_part(name: str) -> str:
    """从 '武器 | 皮肤 (磨损)' 中提取皮肤主体名称，用于精确皮肤名消歧。"""
    text = str(name or "").strip()
    if " | " in text:
        text = text.split(" | ", 1)[1]
    text = _ANY_WEAR_PAREN_RE.sub("", text)
    text = re.sub(r"（(崭新出厂|略有磨损|久经沙场|破损不堪|战痕累累)）", "", text)
    return re.sub(r"\s+", " ", text).strip()


class ItemResolver:
    """结合本地词典 + 热加载武器俗称映射 + 远程 SteamDT 搜索的智能解析器。"""

    def __init__(self, db: Database, client: SteamDTClient) -> None:
        self.db = db
        self.client = client
        self.quota_exceeded: bool = False
        self.client.ensure_builtin_catalog()
        try:
            cache_path = (
                DEFAULT_META_CACHE_PATH
                if DEFAULT_META_CACHE_PATH is not _ORIG_DEFAULT_META_CACHE_PATH
                else csgo_api_metadata.DEFAULT_META_CACHE_PATH
            )
            if self.db.get_skin_metadata_count() == 0 and cache_path.exists():
                loader = (
                    load_meta_cache_into_db
                    if load_meta_cache_into_db is not _ORIG_LOAD_META_CACHE_INTO_DB
                    else csgo_api_metadata.load_meta_cache_into_db
                )
                if cache_path == _ORIG_DEFAULT_META_CACHE_PATH:
                    loader(self.db)
                else:
                    loader(self.db, cache_path=cache_path)
        except Exception:
            pass

    def resolve_line(self, line: str, default_group: str = "") -> Dict[str, Any]:
        parsed = parse_candidate_line(line)
        if default_group and not parsed["group_name"]:
            parsed["group_name"] = default_group

        raw_tokens = [t for t in re.split(r"\s+", parsed["core_query"]) if t]
        token_groups, tokens, translated_tokens = _build_token_groups(raw_tokens)

        candidates = self._query_local(tokens, translated_tokens, parsed, token_groups=token_groups)

        if not candidates and self.client.has_api_key() and not self.quota_exceeded:
            remote_queries = [
                " ".join(translated_tokens).strip(),
                " ".join(tokens).strip(),
            ]
            for rq in remote_queries:
                if not rq or self.quota_exceeded:
                    continue
                try:
                    remote_hits = self.client.search_items_via_remote_mcp(rq)
                except SteamDTQuotaError:
                    self.quota_exceeded = True
                    break
                if remote_hits:
                    candidates = self._filter_candidates(
                        remote_hits, parsed, tokens, translated_tokens, token_groups=token_groups
                    )
                    if candidates:
                        break

        if len(candidates) == 1:
            best = candidates[0]
            if (
                parsed["wear_en"]
                and _ANY_WEAR_PAREN_RE.search(best["marketHashName"])
                and f"({parsed['wear_en']})" not in best["marketHashName"]
            ):
                return {
                    "status": "ambiguous",
                    "parsed": parsed,
                    "match": None,
                    "candidates": candidates,
                }
            return {
                "status": "matched",
                "parsed": parsed,
                "match": best,
                "candidates": candidates,
            }
        if len(candidates) > 1:
            scored = sorted(
                candidates,
                key=lambda c: _score_candidate(c, parsed, translated_tokens, token_groups=token_groups),
                reverse=True,
            )
            top_score = _score_candidate(scored[0], parsed, translated_tokens, token_groups=token_groups)
            second_score = _score_candidate(scored[1], parsed, translated_tokens, token_groups=token_groups)
            if parsed["wear_en"] and top_score >= second_score + 15:
                return {
                    "status": "matched",
                    "parsed": parsed,
                    "match": scored[0],
                    "candidates": scored[:10],
                }
            return {
                "status": "ambiguous",
                "parsed": parsed,
                "match": None,
                "candidates": scored[:10],
            }

        return {
            "status": "not_found",
            "parsed": parsed,
            "match": None,
            "candidates": [],
        }

    def resolve_batch(self, raw_text: str, default_group: str = "") -> List[Dict[str, Any]]:
        self.quota_exceeded = False
        return [self.resolve_line(line, default_group=default_group) for line in split_batch_text(raw_text)]

    def _query_local(
        self,
        tokens: List[str],
        translated_tokens: List[str],
        parsed: Dict[str, Any],
        token_groups: Optional[List[Tuple[str, str]]] = None,
    ) -> List[Dict[str, Any]]:
        wear_en = parsed.get("wear_en") or ""
        merged: Dict[str, Dict[str, Any]] = {}

        def _collect(rows: List[Dict[str, Any]]) -> None:
            for r in rows:
                mhn = r["market_hash_name"]
                merged[mhn] = {
                    "marketHashName": mhn,
                    "name": r["cn_name"] or mhn,
                }

        if translated_tokens:
            if wear_en:
                _collect(self.db.search_catalog(translated_tokens + [wear_en], limit=100))
            _collect(self.db.search_catalog(translated_tokens, limit=200))
        if tokens and tokens != translated_tokens:
            if wear_en:
                _collect(self.db.search_catalog(tokens + [wear_en], limit=100))
            _collect(self.db.search_catalog(tokens, limit=200))

        groups = token_groups or list(zip(tokens, translated_tokens))
        filtered = self._filter_candidates(
            list(merged.values()), parsed, tokens, translated_tokens, token_groups=groups
        )
        if filtered:
            return filtered

        probe_terms: List[str] = []
        seen_probe: set[str] = set()

        def _add_probe(term: str) -> None:
            t = term.strip()
            low = t.lower()
            if not t or low in seen_probe:
                return
            if len(t) == 1 and not _CJK_CHAR_RE.match(t):
                return
            if t.isdigit():
                return
            seen_probe.add(low)
            probe_terms.append(t)

        for raw_t, tr_t in groups:
            if tr_t.lower() not in _WEAPON_ENGLISH_NAMES_LOWER:
                _add_probe(tr_t)
                _add_probe(raw_t)
        for raw_t, tr_t in sorted(groups, key=lambda g: len(g[1]), reverse=True):
            _add_probe(tr_t)
            _add_probe(raw_t)

        for term in probe_terms:
            if wear_en:
                _collect(self.db.search_catalog([term, wear_en], limit=120))
            _collect(self.db.search_catalog([term], limit=150))

        return self._filter_candidates(
            list(merged.values()), parsed, tokens, translated_tokens, token_groups=groups
        )

    def _filter_candidates(
        self,
        items: List[Dict[str, Any]],
        parsed: Dict[str, Any],
        tokens: List[str],
        translated_tokens: List[str],
        token_groups: Optional[List[Tuple[str, str]]] = None,
    ) -> List[Dict[str, Any]]:
        groups = token_groups or list(zip(tokens, translated_tokens))
        out: List[Dict[str, Any]] = []
        keyword_matched: List[Dict[str, Any]] = []

        for it in items:
            mhn = str(it.get("marketHashName") or "")
            cn = str(it.get("name") or "")
            if not mhn:
                continue
            is_st = "StatTrak" in mhn
            is_sv = mhn.startswith("Souvenir ")
            if parsed["want_stattrak"] != is_st:
                continue
            if parsed["want_souvenir"] != is_sv:
                continue

            haystack_lower = f"{mhn} {cn}".lower()
            haystack_compact = re.sub(r"[\s\-|｜_]+", "", haystack_lower)

            all_groups_ok = True
            if groups:
                for raw_t, tr_t in groups:
                    if not (
                        _term_in_haystack(tr_t, haystack_lower, haystack_compact)
                        or _term_in_haystack(raw_t, haystack_lower, haystack_compact)
                    ):
                        all_groups_ok = False
                        break
            if not all_groups_ok:
                continue

            cand_entry = {"marketHashName": mhn, "name": cn or mhn}
            keyword_matched.append(cand_entry)

            if parsed["wear_en"] and f"({parsed['wear_en']})" not in mhn:
                continue
            out.append(cand_entry)

        if not out and parsed["wear_en"]:
            return keyword_matched
        return out


def _score_candidate(
    cand: Dict[str, Any],
    parsed: Dict[str, Any],
    translated_tokens: List[str],
    token_groups: Optional[List[Tuple[str, str]]] = None,
) -> int:
    mhn = cand["marketHashName"]
    cn = cand.get("name", "")
    score = 0
    if parsed["wear_en"] and f"({parsed['wear_en']})" in mhn:
        score += 40
    if "(Factory New)" in mhn:
        score += 5
    elif "(Minimal Wear)" in mhn:
        score += 3

    mhn_low = mhn.lower()
    cn_low = cn.lower()
    for t in translated_tokens:
        tl = t.lower()
        if tl in mhn_low:
            score += 10
        if tl in cn_low:
            score += 10

    skin_en_low = _extract_skin_part(mhn).lower()
    skin_cn_low = _extract_skin_part(cn).lower()
    skin_query_parts_tr: List[str] = []
    skin_query_parts_raw: List[str] = []
    groups = token_groups or [(t, t) for t in translated_tokens]
    for raw_t, tr_t in groups:
        if tr_t.lower() not in _WEAPON_ENGLISH_NAMES_LOWER:
            tr_skin_part = tr_t.split(" | ", 1)[1].lower() if " | " in tr_t else tr_t.lower()
            skin_query_parts_tr.append(tr_skin_part)
            skin_query_parts_raw.append(raw_t.lower())
            if tr_skin_part in (skin_en_low, skin_cn_low) or raw_t.lower() in (skin_en_low, skin_cn_low):
                score += 30

    joined_skin_tr = " ".join(skin_query_parts_tr).strip()
    joined_skin_raw = " ".join(skin_query_parts_raw).strip()
    if joined_skin_tr and joined_skin_tr in (skin_en_low, skin_cn_low):
        score += 20
    elif joined_skin_raw and joined_skin_raw in (skin_en_low, skin_cn_low):
        score += 20

    return score
