"""本地提醒中心与多渠道 Webhook 通知模块（价格上下轨、T+7 解锁、拆分持仓止盈止损、SSRF 防护与钉钉加签）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote_plus, urlencode, urlparse, urlunparse

import requests

from cs2_alpha.data.db import TZ_CN, Database

WEBHOOK_CHANNEL_LABELS: Dict[str, str] = {
    "feishu": "飞书机器人",
    "wecom": "企业微信机器人",
    "dingtalk": "钉钉机器人",
    "sctapi": "Server酱",
    "pushplus": "PushPlus",
    "bark": "Bark",
    "telegram": "Telegram Bot",
    "json": "通用 JSON Webhook",
    "unknown": "未知/非法渠道",
}

_SHORT_SCHEME_TO_CHANNEL: Dict[str, str] = {
    "feishu": "feishu",
    "wecom": "wecom",
    "dingtalk": "dingtalk",
    "sct": "sctapi",
    "pushplus": "pushplus",
    "bark": "bark",
    "tgram": "telegram",
    "json": "json",
    "jsons": "json",
}

_HOST_CHANNEL_RULES: Tuple[Tuple[str, str], ...] = (
    ("open.feishu.cn", "feishu"),
    ("larksuite.com", "feishu"),
    ("qyapi.weixin.qq.com", "wecom"),
    ("oapi.dingtalk.com", "dingtalk"),
    ("sctapi.ftqq.com", "sctapi"),
    ("pushplus.plus", "pushplus"),
    ("api.day.app", "bark"),
    ("api.telegram.org", "telegram"),
)

WEBHOOK_TIMEOUT_SEC: float = 8.0

_DIRECT_NO_PROXY_DOMAINS: Tuple[str, ...] = (
    "sctapi.ftqq.com",
    "ft07.com",
    "qyapi.weixin.qq.com",
    "open.feishu.cn",
    "oapi.dingtalk.com",
    "pushplus.plus",
    "127.0.0.1",
    "localhost",
)

_LOCAL_HOSTNAMES: Tuple[str, ...] = (
    "localhost",
    "ip6-localhost",
    "ip6-loopback",
    "localhost.localdomain",
)

_HOLDING_STATE_ALERT_MAP: Dict[str, Tuple[str, int]] = {
    "stop_triggered": ("holding_stop_triggered", 2 * 3600),
    "trailing_stop_ma5": ("holding_trailing_ma5", 6 * 3600),
    "take_profit_t2": ("holding_t2", 6 * 3600),
    "take_profit_t1": ("holding_t1", 6 * 3600),
    "overheat_trim": ("holding_overheat_trim", 6 * 3600),
}


def _extract_scheme(raw_url: str) -> str:
    idx = raw_url.find("://")
    if idx <= 0:
        return ""
    scheme = raw_url[:idx].strip().lower()
    if not scheme or any(ch.isspace() for ch in scheme):
        return ""
    return scheme


def _host_matches_domain(host: str, domain: str) -> bool:
    h = host.lower().strip(".")
    d = domain.lower().strip(".")
    return h == d or h.endswith("." + d)


def _detect_http_channel(host: str, path: str = "") -> str:
    h = host.lower().strip()
    if not h:
        return "unknown"
    for domain, channel in _HOST_CHANNEL_RULES:
        if _host_matches_domain(h, domain):
            if channel == "telegram" and "/bot" not in path.lower():
                return "json"
            return channel
    return "json"


def _split_scheme_rest(raw_url: str, scheme: str) -> Tuple[str, str, str]:
    """拆分短协议 `<scheme>://<rest>?<query>`，避免 token 含冒号时 urlparse 解析 port 报错。"""
    rest = raw_url[len(scheme) + 3 :]
    fragment_pos = rest.find("#")
    if fragment_pos >= 0:
        rest = rest[:fragment_pos]
    query = ""
    q_pos = rest.find("?")
    if q_pos >= 0:
        query = rest[q_pos + 1 :]
        rest = rest[:q_pos]
    rest = rest.lstrip("/")
    if "/" in rest:
        first, path_part = rest.split("/", 1)
    else:
        first, path_part = rest, ""
    return first.strip(), path_part.strip("/"), query


def _strip_query_param(url: str, key_to_strip: str) -> Tuple[str, str]:
    """从标准 URL 查询字符串中提取并剥离指定参数，返回 `(cleaned_url, extracted_value)`。"""
    parsed = urlparse(url)
    if not parsed.query:
        return url, ""
    qs = parse_qs(parsed.query, keep_blank_values=False)
    extracted = (qs.get(key_to_strip) or [""])[0].strip()
    remaining_qs = {k: v for k, v in qs.items() if k != key_to_strip}
    new_query = urlencode(remaining_qs, doseq=True)
    clean_url = urlunparse(
        (parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.params, new_query, "")
    )
    return clean_url, extracted


def _resolve_webhook_context(webhook_url: str) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """解析并校验 Webhook URL/短协议，返回 `(channel, target_url, context_extra)`，非法则返回 `None`。"""
    url = str(webhook_url or "").strip()
    if not url or any(ch in url for ch in ("\r", "\n", "\t")):
        return None

    scheme = _extract_scheme(url)
    if not scheme:
        return None

    if scheme in ("http", "https"):
        try:
            parsed = urlparse(url)
        except Exception:
            return None
        if not parsed.netloc:
            return None
        host = (parsed.netloc.rsplit("@", 1)[-1].split(":", 1)[0]).lower()
        if not host:
            return None

        channel = _detect_http_channel(host, parsed.path or "")
        context_extra: Dict[str, Any] = {}
        qs = parse_qs(parsed.query, keep_blank_values=False)

        if channel == "telegram":
            chat_id = (qs.get("chat_id") or [""])[0].strip()
            if chat_id:
                context_extra["chat_id"] = chat_id
            remaining_qs = {k: v for k, v in qs.items() if k != "chat_id"}
            new_query = urlencode(remaining_qs, doseq=True)
            clean_url = urlunparse(
                (parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.params, new_query, "")
            )
            return channel, clean_url, context_extra

        if channel == "pushplus":
            token = (qs.get("token") or [""])[0].strip()
            if token:
                context_extra["token"] = token
            remaining_qs = {k: v for k, v in qs.items() if k != "token"}
            new_query = urlencode(remaining_qs, doseq=True)
            path = parsed.path or "/send"
            clean_url = urlunparse(
                (parsed.scheme.lower(), parsed.netloc, path, parsed.params, new_query, "")
            )
            return channel, clean_url, context_extra

        if channel == "dingtalk":
            clean_url, secret = _strip_query_param(url, "secret")
            if secret:
                context_extra["dingtalk_secret"] = secret
            return channel, clean_url, context_extra

        return channel, url, context_extra

    if scheme not in _SHORT_SCHEME_TO_CHANNEL:
        return None

    channel = _SHORT_SCHEME_TO_CHANNEL[scheme]
    first, path_part, query = _split_scheme_rest(url, scheme)
    q_suffix = f"?{query}" if query else ""

    if channel == "feishu":
        if not first and not path_part:
            return None
        if "." in first and path_part:
            return "feishu", f"https://{first}/{path_part}{q_suffix}", {}
        token = path_part if not first else first
        if not token:
            return None
        return "feishu", f"https://open.feishu.cn/open-apis/bot/v2/hook/{token}{q_suffix}", {}

    if channel == "wecom":
        if not first and not path_part:
            return None
        if "." in first and path_part:
            return "wecom", f"https://{first}/{path_part}{q_suffix}", {}
        key = path_part if not first else first
        if not key:
            return None
        return "wecom", f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={key}", {}

    if channel == "dingtalk":
        if not first and not path_part:
            return None
        qs = parse_qs(query, keep_blank_values=False)
        secret = (qs.get("secret") or [""])[0].strip()
        rem_qs = {k: v for k, v in qs.items() if k != "secret"}
        rem_q_str = urlencode(rem_qs, doseq=True)
        ctx = {"dingtalk_secret": secret} if secret else {}
        if "." in first and path_part:
            q_part = f"?{rem_q_str}" if rem_q_str else ""
            return "dingtalk", f"https://{first}/{path_part}{q_part}", ctx
        token = path_part if not first else first
        if not token:
            return None
        extra_q = f"&{rem_q_str}" if rem_q_str else ""
        return "dingtalk", f"https://oapi.dingtalk.com/robot/send?access_token={token}{extra_q}", ctx

    if channel == "sctapi":
        if not first and not path_part:
            return None
        if "." in first and path_part:
            target = f"https://{first}/{path_part}{q_suffix}"
            return "sctapi", target, {}
        sendkey = path_part if not first else first
        if not sendkey:
            return None
        if not sendkey.endswith(".send"):
            sendkey = f"{sendkey}.send"
        return "sctapi", f"https://sctapi.ftqq.com/{sendkey}{q_suffix}", {}

    if channel == "pushplus":
        if not first and not path_part:
            return None
        if "." in first:
            qs = parse_qs(query, keep_blank_values=False)
            token = (qs.get("token") or [""])[0].strip()
            remaining_qs = {k: v for k, v in qs.items() if k != "token"}
            new_q = f"?{urlencode(remaining_qs, doseq=True)}" if remaining_qs else ""
            eff_path = path_part or "send"
            ctx = {"token": token} if token else {}
            return "pushplus", f"https://{first}/{eff_path}{new_q}", ctx
        token = path_part if not first else first
        if not token:
            return None
        return "pushplus", "https://www.pushplus.plus/send", {"token": token}

    if channel == "bark":
        if not first and not path_part:
            return None
        if first and path_part:
            return "bark", f"https://{first}/{path_part}{q_suffix}", {}
        key = path_part if not first else first
        if not key:
            return None
        return "bark", f"https://api.day.app/{key}{q_suffix}", {}

    if channel == "telegram":
        qs = parse_qs(query, keep_blank_values=False)
        token = first
        chat_id = path_part.split("/", 1)[0].strip() if path_part else ""
        if not chat_id:
            chat_id = (qs.get("chat_id") or [""])[0].strip()
        if not token or not chat_id:
            return None
        return "telegram", f"https://api.telegram.org/bot{token}/sendMessage", {"chat_id": chat_id}

    if channel == "json":
        raw_after = url[len(scheme) + 3 :].strip()
        if not raw_after:
            return None
        lower_after = raw_after.lower()
        if lower_after.startswith("http://") or lower_after.startswith("https://"):
            if scheme == "jsons" and lower_after.startswith("http://"):
                target = "https://" + raw_after[len("http://") :]
            else:
                target = raw_after
            try:
                parsed_inner = urlparse(target)
                if not parsed_inner.netloc:
                    return None
            except Exception:
                return None
            return "json", target, {}
        target = f"https://{raw_after.lstrip('/')}"
        try:
            parsed_inner = urlparse(target)
            if not parsed_inner.netloc:
                return None
        except Exception:
            return None
        return "json", target, {}

    return None


def _mask_token_fragment(val: str) -> str:
    s = str(val or "").strip()
    if not s:
        return "****"
    if len(s) <= 4:
        return "****"
    return f"{s[:2]}****"


def mask_webhook_url(webhook_url: str) -> str:
    """对 Webhook URL 或短协议执行脱敏掩码格式化，绝不泄露完整密钥/token/secret。"""
    raw = str(webhook_url or "").strip()
    if not raw:
        return ""
    resolved = _resolve_webhook_context(raw)
    if resolved is None:
        scheme = _extract_scheme(raw)
        return f"{scheme}://****" if scheme else "****"

    channel, target_url, _ctx_extra = resolved
    try:
        parsed = urlparse(target_url)
    except Exception:
        return f"{channel}://****"

    scheme = parsed.scheme.lower() or "https"
    host = (parsed.hostname or "").strip()
    port = f":{parsed.port}" if parsed.port else ""
    netloc = f"{host}{port}" if host else parsed.netloc

    path = parsed.path or ""
    segs = [seg for seg in path.split("/") if seg]
    if segs:
        masked_segs = list(segs)
        # 对末尾 token 段落或 Telegram /bot<token>/sendMessage 中的 token 段落脱敏
        if channel == "telegram" and len(segs) >= 2 and segs[0].lower().startswith("bot"):
            masked_segs[0] = f"bot{_mask_token_fragment(segs[0][3:])}"
        elif segs[-1] not in ("send", "sendMessage"):
            masked_segs[-1] = _mask_token_fragment(segs[-1])
        masked_path = "/" + "/".join(masked_segs)
    else:
        masked_path = ""

    masked_query = ""
    if parsed.query:
        qs = parse_qs(parsed.query, keep_blank_values=True)
        masked_parts: List[str] = []
        for k, vals in qs.items():
            for _v in vals:
                masked_parts.append(f"{k}=****")
        masked_query = "&".join(masked_parts)

    return urlunparse((scheme, netloc, masked_path, "", masked_query, ""))


_FAKEIP_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_forbidden_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_fakeip_benchmark: bool = False,
) -> bool:
    """判断 IP 是否命中 SSRF 禁用范围；仅当域名 DNS 解析命中 Clash/TUN FakeIP 网段时按参数放行。"""
    mapped_v4 = ip_obj.ipv4_mapped if isinstance(ip_obj, ipaddress.IPv6Address) else None
    effective_ip = mapped_v4 if mapped_v4 is not None else ip_obj

    if allow_fakeip_benchmark and isinstance(effective_ip, ipaddress.IPv4Address) and effective_ip in _FAKEIP_BENCHMARK_NET:
        return False

    return bool(
        not effective_ip.is_global
        or effective_ip.is_private
        or effective_ip.is_loopback
        or effective_ip.is_link_local
        or effective_ip.is_multicast
        or effective_ip.is_reserved
        or effective_ip.is_unspecified
    )


def _check_webhook_ssrf(target_url: str) -> Optional[str]:
    """
    Webhook SSRF 防护校验：
    - 默认拦截字面量私网/回环/链路本地 IP（含 198.18.0.0/15 字面量）与 localhost/*.local/*.internal 等本地主机名；
    - 执行 DNS 解析仅拦截实际解析出的私网/回环 IP，若非本地域名解析命中 Clash/TUN FakeIP（198.18.0.0/15）则视为代理 FakeIP 放行；遇到 socket.gaierror（如离线测试保留域名）交由下游请求；
    - 当环境变量 ALLOW_LOCAL_WEBHOOK == "1" 时放行。
    """
    if os.getenv("ALLOW_LOCAL_WEBHOOK", "").strip() == "1":
        return None

    try:
        parsed = urlparse(target_url)
    except Exception:
        return "Webhook 目标地址解析失败。"

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "Webhook 目标主机名为空。"

    if (
        host in _LOCAL_HOSTNAMES
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        return f"基于 SSRF 安全策略，已拦截本地主机目标：{host}（如需本地调试请设置 ALLOW_LOCAL_WEBHOOK=1）。"

    # 1) 字面量 IP 拦截（严格执行全量禁用，包括 198.18.0.0/15 字面量）
    try:
        ip_obj = ipaddress.ip_address(host)
        if _is_forbidden_ip(ip_obj):
            return f"基于 SSRF 安全策略，已拦截私网或回环地址：{host}（如需本地调试请设置 ALLOW_LOCAL_WEBHOOK=1）。"
        return None
    except ValueError:
        pass

    # 2) DNS 解析校验（放行 Clash/TUN FakeIP 198.18.0.0/15，仍严格拦截其余内网/回环 IP；gaierror 不误伤离线保留域名）
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        addr_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return None
    except Exception:
        return None

    for info in addr_infos:
        sockaddr = info[4] if len(info) > 4 else ()
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
            if _is_forbidden_ip(ip_obj, allow_fakeip_benchmark=True):
                return (
                    f"基于 SSRF 安全策略，域名 {host} 解析至内网或回环地址 {ip_str}，已拦截请求。"
                )
        except ValueError:
            continue

    return None


def _build_dingtalk_signed_url(target_url: str, secret: str) -> str:
    """按钉钉官方规则计算 HMAC-SHA256 timestamp + sign 并拼入请求 URL。"""
    if not secret:
        return target_url
    ts_ms = str(int(time.time() * 1000))
    string_to_sign = f"{ts_ms}\n{secret}"
    hmac_code = hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    sign = quote_plus(base64.b64encode(hmac_code))
    sep = "&" if "?" in target_url else "?"
    return f"{target_url}{sep}timestamp={ts_ms}&sign={sign}"


def detect_webhook_channel(webhook_url: str) -> str:
    """识别 Webhook URL 或短协议所属推送渠道；空值或非法协议返回 `unknown`。"""
    ctx = _resolve_webhook_context(webhook_url)
    if ctx is not None:
        return ctx[0]

    url = str(webhook_url or "").strip()
    if not url:
        return "unknown"
    scheme = _extract_scheme(url)
    if scheme in ("http", "https"):
        try:
            parsed = urlparse(url)
            host = (parsed.netloc.rsplit("@", 1)[-1].split(":", 1)[0]).lower()
            if host:
                return _detect_http_channel(host, parsed.path or "")
        except Exception:
            return "unknown"
    if scheme in _SHORT_SCHEME_TO_CHANNEL:
        return _SHORT_SCHEME_TO_CHANNEL[scheme]
    return "unknown"


def resolve_webhook_target(webhook_url: str) -> Optional[Tuple[str, str]]:
    """展开短协议或校验标准 URL，返回 `(channel, target_url)`；非法 URL 返回 `None`。"""
    ctx = _resolve_webhook_context(webhook_url)
    if ctx is None:
        return None
    return ctx[0], ctx[1]


def is_supported_webhook_url(webhook_url: str) -> bool:
    """判断给定 Webhook 字符串是否为合法且受支持的渠道 URL/短协议。"""
    return resolve_webhook_target(webhook_url) is not None


def build_webhook_payload(
    channel: str,
    title: str,
    detail: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """按目标推送渠道构造对应的 JSON 请求载荷。"""
    ch = str(channel or "json").strip().lower()
    title_str = str(title or "CS2 量化提醒").strip() or "CS2 量化提醒"
    detail_str = str(detail or "")
    extra_dict = dict(extra or {})
    combined_text = f"【{title_str}】\n{detail_str}" if detail_str else title_str

    if ch == "feishu":
        return {
            "msg_type": "text",
            "content": {"text": combined_text},
        }

    if ch == "wecom":
        md_content = f"**{title_str}**\n{detail_str}" if detail_str else f"**{title_str}**"
        return {
            "msgtype": "markdown",
            "markdown": {"content": md_content},
        }

    if ch == "dingtalk":
        md_text = f"### {title_str}\n{detail_str}" if detail_str else f"### {title_str}"
        return {
            "msgtype": "markdown",
            "markdown": {"title": title_str, "text": md_text},
        }

    if ch == "sctapi":
        return {
            "title": title_str,
            "desp": detail_str,
        }

    if ch == "pushplus":
        return {
            "token": str(extra_dict.get("token") or ""),
            "title": title_str,
            "content": detail_str or title_str,
            "template": str(extra_dict.get("template") or "markdown"),
        }

    if ch == "bark":
        return {
            "title": title_str,
            "body": detail_str or title_str,
            "group": str(extra_dict.get("group") or "CS2Alpha"),
        }

    if ch == "telegram":
        return {
            "chat_id": str(extra_dict.get("chat_id") or ""),
            "text": combined_text,
        }

    # 默认通用 JSON Webhook：保持 V1.0 兼容载荷结构
    return {
        "msg_type": "text",
        "content": {"text": combined_text},
        "alert_type": str(extra_dict.get("alert_type") or ""),
        "title": title_str,
        "detail": detail_str,
        "item_id": extra_dict.get("item_id"),
        "created_at": extra_dict.get("created_at"),
    }


def _should_bypass_proxy(channel: str, target_url: str) -> bool:
    """国内推送网关及本地地址默认绕过系统代理直连，避免代理 SSL EOF/挂起；海外渠道保留系统代理。"""
    ch = str(channel or "").strip().lower()
    host = ""
    try:
        host = (urlparse(str(target_url or "")).hostname or "").strip().lower()
    except Exception:
        host = ""

    if host:
        for domain in _DIRECT_NO_PROXY_DOMAINS:
            if _host_matches_domain(host, domain):
                return True

    return ch in ("sctapi", "wecom", "dingtalk", "pushplus")


def _check_webhook_business_error(channel: str, resp_text: str) -> Optional[str]:
    """解析 HTTP 200 响应体中的渠道业务错误码；非 JSON 或正常返回时返回 None。"""
    text = str(resp_text or "").strip()
    if not text or not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    ch = str(channel or "").strip().lower()
    try:
        if ch in ("wecom", "dingtalk"):
            if "errcode" in data and data["errcode"] is not None and int(data["errcode"]) != 0:
                errmsg = str(data.get("errmsg") or "").strip()
                return f"errcode={data['errcode']} {errmsg}".strip()
        elif ch == "sctapi":
            if "code" in data and data["code"] is not None and int(data["code"]) != 0:
                msg = str(data.get("message") or data.get("info") or "").strip()
                return f"code={data['code']} {msg}".strip()
        elif ch == "feishu":
            if "code" in data and data["code"] is not None and int(data["code"]) != 0:
                msg = str(data.get("msg") or "").strip()
                return f"code={data['code']} {msg}".strip()
            if "StatusCode" in data and data["StatusCode"] is not None and int(data["StatusCode"]) != 0:
                msg = str(data.get("StatusMessage") or "").strip()
                return f"StatusCode={data['StatusCode']} {msg}".strip()
        elif ch in ("pushplus", "bark"):
            if "code" in data and data["code"] is not None and int(data["code"]) not in (0, 200):
                msg = str(data.get("msg") or data.get("message") or "").strip()
                return f"code={data['code']} {msg}".strip()
        elif ch == "telegram":
            if "ok" in data and data["ok"] is False:
                return str(data.get("description") or "ok=false").strip()
    except Exception:
        return None
    return None


def send_webhook_detailed(
    webhook_url: str,
    title: str,
    detail: str,
    extra: Optional[Dict[str, Any]] = None,
    *,
    max_retries: int = 2,
    retry_delays: Tuple[float, ...] = (0.5, 1.5),
) -> Dict[str, Any]:
    """
    解析多渠道目标，执行 SSRF 防护与钉钉加签，并直接调用 `requests.post(...)` 发送通知：
    - 仅对网络/超时异常与 HTTP 5xx 执行最多 `max_retries` 次退避重试；
    - 返回值 `target_url` 仅返回脱敏掩码格式，不泄露明文凭证与 secret。
    """
    resolved = _resolve_webhook_context(webhook_url)
    if resolved is None:
        return {
            "ok": False,
            "channel": "unknown",
            "target_url": None,
            "status_code": None,
            "attempts": 0,
            "message": "Webhook URL 协议不受支持或格式不完整。",
        }

    channel, target_url, ctx_extra = resolved
    masked_target = mask_webhook_url(target_url)

    ssrf_err = _check_webhook_ssrf(target_url)
    if ssrf_err:
        return {
            "ok": False,
            "channel": channel,
            "target_url": masked_target,
            "status_code": None,
            "attempts": 0,
            "message": ssrf_err,
        }

    dingtalk_secret = str(ctx_extra.pop("dingtalk_secret", "") or "").strip()
    merged_extra: Dict[str, Any] = dict(ctx_extra)
    if extra:
        for k, v in extra.items():
            if v is not None and v != "":
                merged_extra[k] = v
            elif k not in merged_extra:
                merged_extra[k] = v

    payload = build_webhook_payload(channel, title, detail, extra=merged_extra)
    post_kwargs: Dict[str, Any] = {
        "json": payload,
        "timeout": WEBHOOK_TIMEOUT_SEC,
    }
    if _should_bypass_proxy(channel, target_url):
        post_kwargs["proxies"] = {"http": None, "https": None}

    retries = max(0, int(max_retries))
    delays = tuple(float(d) for d in (retry_delays or ()))
    attempts = 0
    last_status: Optional[int] = None
    last_message = "推送失败。"

    for attempt_idx in range(retries + 1):
        attempts = attempt_idx + 1
        req_url = _build_dingtalk_signed_url(target_url, dingtalk_secret) if (channel == "dingtalk" and dingtalk_secret) else target_url
        should_retry = False

        try:
            # 直调 requests.post，确保单测 mock.patch("requests.post") 100% 生效
            resp = requests.post(req_url, **post_kwargs)
            raw_status = getattr(resp, "status_code", 0)
            status_code = int(raw_status) if raw_status is not None else 0
            last_status = status_code

            if 200 <= status_code < 300:
                label = WEBHOOK_CHANNEL_LABELS.get(channel, channel)
                biz_err = _check_webhook_business_error(channel, str(getattr(resp, "text", "") or ""))
                if biz_err:
                    return {
                        "ok": False,
                        "channel": channel,
                        "target_url": masked_target,
                        "status_code": status_code,
                        "attempts": attempts,
                        "message": f"推送失败（{label}业务返回：{biz_err}）。",
                    }
                return {
                    "ok": True,
                    "channel": channel,
                    "target_url": masked_target,
                    "status_code": status_code,
                    "attempts": attempts,
                    "message": f"推送成功（{label}，HTTP {status_code}）。",
                }

            snippet = str(getattr(resp, "text", "") or "").strip()[:160]
            err_msg = f"HTTP {status_code}" + (f"：{snippet}" if snippet else "")
            last_message = f"推送失败（{err_msg}）。"
            if 500 <= status_code < 600:
                should_retry = True
        except Exception as exc:
            last_status = None
            last_message = f"请求异常：{exc}"
            should_retry = True

        if should_retry and attempt_idx < retries:
            delay = delays[min(attempt_idx, len(delays) - 1)] if delays else 0.5
            if delay > 0:
                time.sleep(delay)
            continue
        break

    return {
        "ok": False,
        "channel": channel,
        "target_url": masked_target,
        "status_code": last_status,
        "attempts": attempts,
        "message": last_message,
    }


class AlertManager:
    """扫描量化分析结果，落库去重提醒并发送多渠道 Webhook 通知。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def evaluate_alerts(
        self,
        analysis: Dict[str, Any],
        *,
        now_ts: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        扫描观察池与持仓池分析结果：
        - price_below_low: 现价 <= alert_low（6h 去重）
        - price_above_high: 现价 >= alert_high（6h 去重）
        - t7_unlocked: 持仓已解锁（按 purchased_at 永久单次去重）
        - t7_unlock_soon: 距解锁 <= 12 小时（6h 去重）
        - holding_stop_triggered: 持仓触发止损（2h 高优去重）
        - holding_trailing_ma5 / holding_t2 / holding_t1 / holding_overheat_trim（6h 去重）
        """
        now = int(now_ts if now_ts is not None else time.time())
        settings = self.db.get_settings() or analysis.get("settings") or {}
        webhook_url = str(settings.get("webhook_url") or "").strip()

        watchlist = analysis.get("watchlist") or []
        holdings = analysis.get("holdings") or []
        created: List[Dict[str, Any]] = []

        # 判断 send_webhook 是否被测试 monkeypatch
        send_hook_fn = getattr(self, "send_webhook")
        is_custom_send_hook = getattr(send_hook_fn, "__func__", None) is not AlertManager.send_webhook

        def _dispatch_to_ids(
            alert_ids: List[int],
            *,
            title: str,
            detail: str,
            alert_type: str,
            item_id: Optional[int],
            custom_alert_obj: Optional[Dict[str, Any]] = None,
        ) -> Tuple[bool, str, Dict[str, Any]]:
            if not webhook_url:
                for aid in alert_ids:
                    self.db.update_alert_webhook_status(aid, "skipped", attempts=0, error="")
                return False, "skipped", {}
            if is_custom_send_hook:
                payload_obj = custom_alert_obj or {
                    "id": alert_ids[0] if alert_ids else None,
                    "item_id": item_id,
                    "alert_type": alert_type,
                    "title": title,
                    "detail": detail,
                    "created_at": now,
                    "is_read": 0,
                }
                ok = bool(self.send_webhook(webhook_url, payload_obj))
                status_str = "sent" if ok else "failed"
                err_str = "" if ok else "自定义 send_webhook 返回失败"
                for aid in alert_ids:
                    self.db.update_alert_webhook_status(aid, status_str, attempts=1, error=err_str)
                return ok, status_str, {"ok": ok, "channel": "custom", "attempts": 1, "message": err_str}

            res = send_webhook_detailed(
                webhook_url,
                title,
                detail,
                extra={
                    "alert_type": alert_type,
                    "item_id": item_id,
                    "created_at": now,
                },
                max_retries=2,
                retry_delays=(0.5, 1.5),
            )
            ok = bool(res.get("ok"))
            status_str = "sent" if ok else "failed"
            attempts = int(res.get("attempts") or 1)
            err_str = "" if ok else str(res.get("message") or "")
            for aid in alert_ids:
                self.db.update_alert_webhook_status(aid, status_str, attempts=attempts, error=err_str)
            return ok, status_str, res

        def _emit(
            item_id: Optional[int],
            alert_type: str,
            title: str,
            detail: str,
            *,
            dedup_window_sec: Optional[int] = 6 * 3600,
            dedup_key: str = "",
            permanent: bool = False,
        ) -> None:
            alert_id = self.db.add_alert(
                item_id,
                alert_type,
                title,
                detail,
                dedup_window_sec=dedup_window_sec,
                dedup_key=dedup_key,
                permanent=permanent,
            )
            if alert_id is None:
                return
            alert_obj: Dict[str, Any] = {
                "id": alert_id,
                "item_id": item_id,
                "alert_type": alert_type,
                "title": title,
                "detail": detail,
                "dedup_key": dedup_key,
                "created_at": now,
                "is_read": 0,
            }
            ok, status_str, _ = _dispatch_to_ids(
                [alert_id],
                title=title,
                detail=detail,
                alert_type=alert_type,
                item_id=item_id,
                custom_alert_obj=alert_obj,
            )
            alert_obj["webhook_sent"] = ok
            alert_obj["webhook_status"] = status_str
            created.append(alert_obj)

        for item in list(watchlist) + list(holdings):
            item_id = item.get("id")
            label = str(item.get("label_cn") or item.get("market_hash_name") or f"#{item_id}")
            cp = item.get("current_price")
            if cp is not None:
                try:
                    cp_val = float(cp)
                except (TypeError, ValueError):
                    cp_val = 0.0
            else:
                cp_val = 0.0

            if cp_val > 0:
                alert_low = item.get("alert_low")
                if alert_low is not None:
                    try:
                        low_val = float(alert_low)
                    except (TypeError, ValueError):
                        low_val = 0.0
                    if low_val > 0 and cp_val <= low_val:
                        _emit(
                            item_id,
                            "price_below_low",
                            f"低吸提醒：{label}",
                            f"当前价格 ¥{cp_val:.2f} 已触及或低于设定低吸线 ¥{low_val:.2f}，可关注分批挂单。",
                        )

                alert_high = item.get("alert_high")
                if alert_high is not None:
                    try:
                        high_val = float(alert_high)
                    except (TypeError, ValueError):
                        high_val = 0.0
                    if high_val > 0 and cp_val >= high_val:
                        _emit(
                            item_id,
                            "price_above_high",
                            f"高抛提醒：{label}",
                            f"当前价格 ¥{cp_val:.2f} 已触及或突破设定高抛线 ¥{high_val:.2f}，注意止盈节奏。",
                        )

        for item in holdings:
            item_id = item.get("id")
            label = str(item.get("label_cn") or item.get("market_hash_name") or f"#{item_id}")
            h = item.get("holding") or item
            h_state = h.get("holding_state")
            if not h_state or h_state == "data_incomplete":
                continue

            purchased_at_raw = h.get("purchased_at") or item.get("purchased_at")
            purchased_key = f"purchased:{int(purchased_at_raw)}" if purchased_at_raw else ""

            unlock_ts = h.get("unlock_ts")
            if unlock_ts is not None:
                try:
                    rem_sec = int(unlock_ts) - now
                except (TypeError, ValueError):
                    rem_sec = None
                if rem_sec is not None:
                    if rem_sec <= 0:
                        pnl_pct = h.get("net_pnl_pct")
                        pnl_txt = f"，当前扣费净浮盈 {pnl_pct:+.2f}%" if pnl_pct is not None else ""
                        _emit(
                            item_id,
                            "t7_unlocked",
                            f"T+7 已解锁：{label}",
                            f"持仓饰品已完成 T+7 冷却解锁，可随时挂售出货{pnl_txt}。",
                            dedup_key=purchased_key,
                            permanent=True,
                        )
                    elif rem_sec <= 12 * 3600:
                        rem_hours = max(1, (rem_sec + 3599) // 3600)
                        _emit(
                            item_id,
                            "t7_unlock_soon",
                            f"T+7 即将解锁：{label}",
                            f"距离 T+7 冷却解锁仅剩约 {rem_hours} 小时，可提前规划出货挂单价。",
                            dedup_window_sec=6 * 3600,
                            dedup_key=purchased_key,
                        )

            if h_state in _HOLDING_STATE_ALERT_MAP:
                split_type, dedup_win = _HOLDING_STATE_ALERT_MAP[h_state]
                action_label = str(h.get("holding_action_label") or h_state)
                advice = str(h.get("holding_advice") or "")
                sell_plan = str(h.get("sell_plan_summary") or "").strip()
                sell_qty = int(h.get("suggested_sell_qty") or 0)
                keep_qty = int(h.get("suggested_keep_qty") or 0)
                qty_tag = f"（卖{sell_qty}/留{keep_qty}件）" if sell_qty > 0 else ""
                detail_msg = advice or f"持仓进入 {action_label} 状态，请及时处理。"
                if sell_plan and sell_plan not in detail_msg:
                    detail_msg = f"{sell_plan}。{detail_msg}"
                _emit(
                    item_id,
                    split_type,
                    f"持仓状态触发【{action_label}】{qty_tag}：{label}",
                    detail_msg,
                    dedup_window_sec=dedup_win,
                )

            cb_h = item.get("chip_behavior") or {}
            if (not bool(item.get("data_insufficient"))) and cb_h.get("behavior_code") == "suspected_distribution":
                _emit(
                    item_id,
                    "holding_maker_distribution",
                    f"持仓高位派发预警：{label}",
                    f"筹码博弈触发【疑似庄家派发/跑路】（出货可行性：{cb_h.get('maker_exit_label', '高')}，{cb_h.get('support_absorption_label', '承接偏弱')}）。{cb_h.get('one_line_verdict') or ''}",
                    dedup_window_sec=12 * 3600,
                )

        # 自动策略信号推送（观察池跌入低吸区 / 触发建议买入信号；按需开启，多条自动合并防轰炸）
        if bool(settings.get("auto_signal_alerts_enabled", False)):
            pending_auto: List[Dict[str, Any]] = []
            for item in watchlist:
                item_id = item.get("id")
                if bool(item.get("data_insufficient")):
                    continue
                if bool((item.get("risk_veto") or {}).get("triggered")):
                    continue
                cp_raw = item.get("current_price")
                try:
                    cp_val = float(cp_raw) if cp_raw is not None else 0.0
                except (TypeError, ValueError):
                    cp_val = 0.0
                if cp_val <= 0:
                    continue

                label = str(item.get("label_cn") or item.get("market_hash_name") or f"#{item_id}")
                levels = item.get("levels") or {}
                try:
                    buy_low = float(levels.get("buy_low") or 0.0)
                except (TypeError, ValueError):
                    buy_low = 0.0
                try:
                    buy_high = float(levels.get("buy_high") or 0.0)
                except (TypeError, ValueError):
                    buy_high = 0.0
                try:
                    t1_price = float(levels.get("t1_price") or 0.0)
                except (TypeError, ValueError):
                    t1_price = 0.0
                try:
                    stop_loss = float(levels.get("stop_loss") or 0.0)
                except (TypeError, ValueError):
                    stop_loss = 0.0
                t1_net = levels.get("t1_net_pct")
                t1_net_txt = f"（扣费净空间 {float(t1_net):+.2f}%）" if t1_net is not None else ""
                zone_txt = f"¥{buy_low:.2f} ~ ¥{buy_high:.2f}" if buy_low > 0 and buy_high > 0 else "待确认"
                t1_txt = f"¥{t1_price:.2f}" if t1_price > 0 else "--"
                sl_txt = f"，结构止损 ¥{stop_loss:.2f}" if stop_loss > 0 else ""

                sig_tier = str(item.get("signal_tier") or "")
                sig_label = str(item.get("signal_label") or sig_tier)
                score = float(item.get("total_score") or 0.0)

                cand_type: Optional[str] = None
                cand_win: int = 12 * 3600
                cand_title = ""
                cand_detail = ""
                cand_brief = ""

                if sig_tier in ("buy", "watch") and buy_high > 0 and cp_val <= buy_high and (stop_loss <= 0 or cp_val > stop_loss):
                    cb_w = item.get("chip_behavior") or {}
                    if (
                        cb_w.get("behavior_code") == "healthy_washout"
                        and cb_w.get("support_absorption") == "strong"
                    ):
                        cand_type = "watch_washout_confirmed"
                        cand_win = 12 * 3600
                        cand_title = f"洗盘承接确认信号：{label}"
                        cand_detail = (
                            f"良性洗盘已现自然承接确认，当前现价 ¥{cp_val:.2f} 位于低吸区（{zone_txt}），"
                            f"综合评分 {score:.1f}（{sig_label}），T1 止盈参考 {t1_txt}{t1_net_txt}{sl_txt}。"
                        )
                        cand_brief = f"洗盘承接确认·低吸区 {zone_txt}，T1 {t1_txt}"
                    else:
                        cand_type = "auto_buy_zone"
                        cand_win = 12 * 3600
                        cand_title = f"自动低吸信号：{label}"
                        cand_detail = (
                            f"当前现价 ¥{cp_val:.2f} 已进入稳健低吸区间（{zone_txt}），"
                            f"综合评分 {score:.1f}（{sig_label}），T1 止盈参考 {t1_txt}{t1_net_txt}{sl_txt}。"
                        )
                        cand_brief = f"已入低吸区 {zone_txt}，T1 {t1_txt}"
                elif sig_tier == "buy":
                    cand_type = "auto_signal_buy"
                    cand_win = 24 * 3600
                    cand_title = f"量化买入信号：{label}"
                    cand_detail = (
                        f"触发【{sig_label}】信号（综合评分 {score:.1f}），现价 ¥{cp_val:.2f}，"
                        f"稳健低吸区间 {zone_txt}，T1 止盈参考 {t1_txt}{t1_net_txt}，可关注回踩挂求购。"
                    )
                    cand_brief = f"{sig_label}，低吸参考 {zone_txt}，T1 {t1_txt}"

                if not cand_type:
                    continue

                alert_id = self.db.add_alert(
                    item_id,
                    cand_type,
                    cand_title,
                    cand_detail,
                    dedup_window_sec=cand_win,
                )
                if alert_id is None:
                    continue
                pending_auto.append(
                    {
                        "id": alert_id,
                        "item_id": item_id,
                        "alert_type": cand_type,
                        "title": cand_title,
                        "detail": cand_detail,
                        "dedup_key": "",
                        "created_at": now,
                        "is_read": 0,
                        "_label": label,
                        "_cp": cp_val,
                        "_score": score,
                        "_brief": cand_brief,
                    }
                )

            if pending_auto:
                if len(pending_auto) == 1:
                    single = pending_auto[0]
                    ok, status_str, _ = _dispatch_to_ids(
                        [int(single["id"])],
                        title=str(single["title"]),
                        detail=str(single["detail"]),
                        alert_type=str(single["alert_type"]),
                        item_id=single.get("item_id"),
                        custom_alert_obj=single,
                    )
                else:
                    batch_title = f"CS2 自动策略信号汇总（命中 {len(pending_auto)} 款标的）"
                    lines = [f"本轮观察池共命中 **{len(pending_auto)}** 款自动策略信号："]
                    for p in pending_auto:
                        lines.append(
                            f"- **{p['_label']}**：现价 ¥{p['_cp']:.2f} ｜ 评分 {p['_score']:.1f} ｜ {p['_brief']}"
                        )
                    batch_detail = "\n".join(lines)
                    ok, status_str, _ = _dispatch_to_ids(
                        [int(p["id"]) for p in pending_auto],
                        title=batch_title,
                        detail=batch_detail,
                        alert_type="auto_signal_batch",
                        item_id=None,
                    )
                for p in pending_auto:
                    p.pop("_label", None)
                    p.pop("_cp", None)
                    p.pop("_score", None)
                    p.pop("_brief", None)
                    p["webhook_sent"] = ok
                    p["webhook_status"] = status_str
                    created.append(p)

        return created

    def build_scheduler_digest(
        self,
        analysis: Dict[str, Any],
        *,
        refresh_res: Optional[Dict[str, Any]] = None,
        triggered_alerts: Optional[List[Dict[str, Any]]] = None,
        now_ts: Optional[int] = None,
    ) -> Tuple[str, str]:
        """构建定时巡检或手动快照的 Markdown 行情简报（大盘 + 持仓浮盈亏 + 观察池机会）。"""
        now = int(now_ts if now_ts is not None else time.time())
        ts_str = datetime.fromtimestamp(now, tz=TZ_CN).strftime("%Y-%m-%d %H:%M")

        broad = analysis.get("broad") or {}
        regime_cn = str(broad.get("regime_cn") or "未知")
        idx_now = broad.get("index_now")
        idx_txt = f"{float(idx_now):.2f}" if idx_now is not None else "--"
        diff_pct = broad.get("diff_yesterday_ratio_pct")
        diff_txt = f"{float(diff_pct):+.2f}%" if diff_pct is not None else "--"
        regime_hint = str(broad.get("regime_hint") or "").strip()

        holdings = analysis.get("holdings") or []
        watchlist = analysis.get("watchlist") or []
        alerts_list = triggered_alerts or []

        focus_candidates: List[Tuple[bool, float, Dict[str, Any]]] = []
        non_vetoed: List[Tuple[float, Dict[str, Any]]] = []
        buy_zone_hits = 0
        for item in watchlist:
            if bool(item.get("data_insufficient")) or bool((item.get("risk_veto") or {}).get("triggered")):
                continue
            score = float(item.get("total_score") or 0.0)
            non_vetoed.append((score, item))
            levels = item.get("levels") or {}
            try:
                cp_val = float(item.get("current_price") or 0.0)
            except (TypeError, ValueError):
                cp_val = 0.0
            try:
                buy_high = float(levels.get("buy_high") or 0.0)
            except (TypeError, ValueError):
                buy_high = 0.0
            in_buy_zone = cp_val > 0 and buy_high > 0 and cp_val <= buy_high
            if in_buy_zone:
                buy_zone_hits += 1
            if str(item.get("signal_tier") or "") == "buy" or in_buy_zone:
                focus_candidates.append((in_buy_zone, score, item))

        focus_candidates.sort(key=lambda x: (1 if x[0] else 0, x[1]), reverse=True)
        top_watch = [
            (in_zone, it)
            for in_zone, _sc, it in focus_candidates[:5]
        ]
        if not top_watch and non_vetoed:
            non_vetoed.sort(key=lambda x: x[0], reverse=True)
            top_watch = [(False, it) for _sc, it in non_vetoed[:3]]

        title = f"CS2 定时巡检简报（大盘{regime_cn}｜持仓{len(holdings)}｜低吸{len(focus_candidates)}）"

        lines: List[str] = []
        if isinstance(refresh_res, dict):
            refreshed = int(refresh_res.get("refreshed") or 0)
            total_targets = int(refresh_res.get("total_targets") or 0)
            lines.append(
                f"**巡检时间**：{ts_str} ｜ **刷新进度**：{refreshed}/{total_targets} 款 ｜ **新告警**：{len(alerts_list)} 条"
            )
        else:
            lines.append(f"**巡检时间**：{ts_str} ｜ **模式**：手动即时快照简报 ｜ **观察/持仓**：{len(watchlist)}/{len(holdings)} 款")

        lines.append("")
        lines.append(f"### 1. CS2 大盘：{regime_cn}（指数 {idx_txt}，较昨日 {diff_txt}）")
        if regime_hint:
            lines.append(f"> {regime_hint}")

        lines.append("")
        lines.append(f"### 2. 持仓池跟踪（共 {len(holdings)} 款）")
        if not holdings:
            lines.append("- 当前暂无持仓记录")
        else:
            for item in holdings:
                label = str(item.get("label_cn") or item.get("market_hash_name") or "--")
                hs = item.get("holding") or {}
                qty = int(hs.get("quantity") or item.get("quantity") or 1)
                cost = hs.get("cost_price") if hs.get("cost_price") is not None else item.get("cost_price")
                cp = item.get("current_price")
                pnl_pct = hs.get("net_pnl_pct")
                action_lbl = str(hs.get("holding_action_label") or hs.get("holding_state") or "跟踪中")
                cost_txt = f"¥{float(cost):.2f}" if cost is not None else "--"
                cp_txt = f"¥{float(cp):.2f}" if cp is not None else "--"
                pnl_txt = f"{float(pnl_pct):+.2f}%" if pnl_pct is not None else "--"

                tail_parts: List[str] = []
                sell_summary = str(hs.get("sell_plan_summary") or "").strip()
                if sell_summary and int(hs.get("suggested_sell_qty") or 0) > 0:
                    tail_parts.append(sell_summary)
                elif hs.get("unlock_ts"):
                    try:
                        u_dt = datetime.fromtimestamp(int(hs["unlock_ts"]), tz=TZ_CN).strftime("%m-%d %H:%M")
                        if hs.get("holding_state") == "locked_hold":
                            tail_parts.append(f"解锁 {u_dt}")
                    except Exception:
                        pass
                tail_str = f"（{'；'.join(tail_parts)}）" if tail_parts else ""
                lines.append(
                    f"- **{label}** ×{qty}：成本 {cost_txt} → 现价 {cp_txt} ｜ 扣费净盈 `{pnl_txt}` ｜ {action_lbl}{tail_str}"
                )

        lines.append("")
        section_tag = (
            f"低吸候选 {len(focus_candidates)} 款（已入区 {buy_zone_hits} 款）"
            if focus_candidates
            else "暂无明确低吸，展示评分最高 Top 3"
        )
        lines.append(f"### 3. 观察池重点关注（{section_tag}）")
        if not top_watch:
            lines.append("- 当前暂无可用观察池标的")
        else:
            for in_zone, item in top_watch:
                label = str(item.get("label_cn") or item.get("market_hash_name") or "--")
                cp = item.get("current_price")
                cp_txt = f"¥{float(cp):.2f}" if cp is not None else "--"
                score = float(item.get("total_score") or 0.0)
                sig_label = str(item.get("signal_label") or item.get("signal_tier") or "--")
                levels = item.get("levels") or {}
                buy_low = float(levels.get("buy_low") or 0.0)
                buy_high = float(levels.get("buy_high") or 0.0)
                zone_txt = f"¥{buy_low:.2f}~¥{buy_high:.2f}" if buy_low > 0 and buy_high > 0 else "--"
                star = " ★已入低吸区" if in_zone else ""
                lines.append(
                    f"- **{label}**{star}：现价 {cp_txt} ｜ 评分 {score:.1f} ｜ {sig_label} ｜ 低吸区 {zone_txt}"
                )

        return title, "\n".join(lines)

    def send_scheduler_digest(
        self,
        analysis: Dict[str, Any],
        *,
        refresh_res: Optional[Dict[str, Any]] = None,
        triggered_alerts: Optional[List[Dict[str, Any]]] = None,
        now_ts: Optional[int] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """生成并发送定时巡检行情简报（支持 120s 防重或 force=True 立即发送）。"""
        now = int(now_ts if now_ts is not None else time.time())
        settings = self.db.get_settings() or analysis.get("settings") or {}
        webhook_url = str(settings.get("webhook_url") or "").strip()
        if not webhook_url:
            return {
                "ok": False,
                "status": "no_webhook",
                "channel": "unknown",
                "target_url": None,
                "status_code": None,
                "attempts": 0,
                "message": "尚未配置多渠道 Webhook 地址，请先在设置中填写并保存。",
                "title": "",
                "alert_id": None,
            }

        title, detail = self.build_scheduler_digest(
            analysis,
            refresh_res=refresh_res,
            triggered_alerts=triggered_alerts,
            now_ts=now,
        )
        alert_id = self.db.add_alert(
            None,
            "scheduler_digest",
            title,
            detail,
            dedup_window_sec=0 if force else 120,
        )
        if alert_id is None:
            return {
                "ok": True,
                "status": "deduped",
                "channel": detect_webhook_channel(webhook_url),
                "target_url": mask_webhook_url(webhook_url),
                "status_code": None,
                "attempts": 0,
                "message": "2 分钟内已发送过巡检简报，跳过重复发送。",
                "title": title,
                "alert_id": None,
            }

        send_hook_fn = getattr(self, "send_webhook")
        is_custom_send_hook = getattr(send_hook_fn, "__func__", None) is not AlertManager.send_webhook
        if is_custom_send_hook:
            ok = bool(
                self.send_webhook(
                    webhook_url,
                    {
                        "id": alert_id,
                        "item_id": None,
                        "alert_type": "scheduler_digest",
                        "title": title,
                        "detail": detail,
                        "created_at": now,
                        "is_read": 0,
                    },
                )
            )
            res: Dict[str, Any] = {
                "ok": ok,
                "channel": "custom",
                "target_url": mask_webhook_url(webhook_url),
                "status_code": 200 if ok else None,
                "attempts": 1,
                "message": "推送成功（自定义 Webhook）" if ok else "自定义 send_webhook 返回失败",
            }
        else:
            res = send_webhook_detailed(
                webhook_url,
                title,
                detail,
                extra={
                    "alert_type": "scheduler_digest",
                    "item_id": None,
                    "created_at": now,
                },
                max_retries=2,
                retry_delays=(0.5, 1.5),
            )

        ok = bool(res.get("ok"))
        attempts = int(res.get("attempts") or 1)
        err_msg = "" if ok else str(res.get("message") or "")
        self.db.update_alert_webhook_status(
            alert_id,
            "sent" if ok else "failed",
            attempts=attempts,
            error=err_msg,
        )
        return {
            "ok": ok,
            "status": "sent" if ok else "failed",
            "channel": str(res.get("channel") or "unknown"),
            "target_url": res.get("target_url"),
            "status_code": res.get("status_code"),
            "attempts": attempts,
            "message": str(res.get("message") or ""),
            "title": title,
            "alert_id": alert_id,
        }

    def send_webhook(self, webhook_url: str, alert: Dict[str, Any]) -> bool:
        """校验多渠道 URL/短协议后发送通知（支持失败重试 2 次），异常一律吞掉并返回 False。"""
        title = str(alert.get("title") or "CS2 量化提醒")
        detail = str(alert.get("detail") or "")
        extra: Dict[str, Any] = {
            "alert_type": str(alert.get("alert_type") or ""),
            "item_id": alert.get("item_id"),
            "created_at": alert.get("created_at"),
        }
        res = send_webhook_detailed(
            webhook_url,
            title,
            detail,
            extra=extra,
            max_retries=2,
            retry_delays=(0.5, 1.5),
        )
        return bool(res.get("ok"))

    def get_alerts_summary(self, limit: int = 30) -> Dict[str, Any]:
        """返回未读提醒数量与最新提醒列表。"""
        items = self.db.list_alerts(limit=limit)
        try:
            with self.db.connect() as conn:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM alerts_log WHERE is_read = 0").fetchone()
                unread_count = int(row["cnt"]) if row else 0
        except Exception:
            unread_count = sum(1 for it in items if not it.get("is_read"))
        return {
            "unread_count": unread_count,
            "items": items,
        }
