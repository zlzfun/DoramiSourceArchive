"""代理头信任面的单点解析(issue #172)。

容器里 uvicorn 的直接客户端是 nginx 容器(源 IP 落在 compose 默认 bridge 网段,典型
172.x),不在 uvicorn 默认白名单 ``127.0.0.1`` 内 —— ``ProxyHeadersMiddleware`` 整段跳过,
边缘透传的 ``X-Forwarded-Proto`` 被丢弃,``request.base_url`` / ``scope["scheme"]`` 在
HTTPS 部署下恒为 ``http``。

信任面只在这里定义一次,由 ``docker/entrypoint.py`` 交给
``uvicorn.run(forwarded_allow_ips=...)``;``docker-compose.yml`` 的默认值与本模块的
默认值由 ``tests/test_forwarded_proto.py`` 断言逐字一致,免得两处各写一份而漂移。

为什么默认不含 ``*``:容器内 nginx 是唯一入口、backend 不发布宿主端口,所以精确网段足够;
而 ``*`` 会让任何能连到 backend 的来源自由声明协议与客户端 IP。``127.0.0.1`` 必须保留:
``deploy-docker.sh`` 用 ``DORAMI_HTTP_LISTEN=127.0.0.1:8080`` 把站点收进环回时,经宿主
直连 backend 的请求(健康探针/排障 curl)源 IP 就是它。
"""
import ipaddress
import os
import re
from typing import Iterable, Optional
from urllib.parse import urlsplit

# 环境变量名(compose 注入,可覆盖以适配自定义 bridge 网段)
FORWARDED_ALLOW_IPS_ENV = "DORAMI_FORWARDED_ALLOW_IPS"

# 默认:uvicorn 原白名单(环回)+ docker 默认 bridge 私网段
DEFAULT_FORWARDED_ALLOW_IPS = "127.0.0.1,172.16.0.0/12"

_DNS_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_SAFE_ORIGIN_RE = re.compile(r"^https?://(?:[a-z0-9.-]+|\[[0-9a-f:]+\])(?::[0-9]{1,5})?$")
_SAFE_ORIGIN_PATH_RE = re.compile(r"^(?:/[A-Za-z0-9._~-]+)*$")


def forwarded_allow_ips(environ=None) -> str:
    """返回交给 uvicorn 的 ``forwarded_allow_ips``:逗号分隔的 IP / CIDR 串。

    未设置或只留空白时回落 :data:`DEFAULT_FORWARDED_ALLOW_IPS`;
    设置时去空白(uvicorn 自身也接受带空格的串,这里归一以便断言可逐字比较)。
    """
    raw = (environ if environ is not None else os.environ).get(FORWARDED_ALLOW_IPS_ENV, "")
    entries = [item.strip() for item in raw.split(",") if item.strip()]
    if not entries:
        return DEFAULT_FORWARDED_ALLOW_IPS
    return ",".join(entries)


def peer_is_trusted_proxy(client_ip: Optional[str], environ=None) -> bool:
    """判断直连 peer IP 是否落在可信反向代理白名单 ``forwarded_allow_ips`` 内。"""
    ip_str = (client_ip or "").strip()
    if not ip_str:
        return False
    allowed_raw = forwarded_allow_ips(environ)
    entries = [e.strip() for e in allowed_raw.split(",") if e.strip()]
    if "*" in entries:
        return True
    try:
        peer = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for entry in entries:
        try:
            if "/" in entry:
                if peer in ipaddress.ip_network(entry, strict=False):
                    return True
            elif peer == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def parse_strict_authority(raw_authority: str) -> tuple[str, Optional[int]]:
    """严格按 RFC 3986 / RFC 9110 校验 ``host[:port]``，拒绝任何路径、凭证、IPv6 zone ID（``%``）、多值、控制字符或 Shell 元字符。"""
    val = (raw_authority or "").strip()
    if (
        not val
        or len(val) > 265
        or any(ord(c) <= 32 or ord(c) >= 127 for c in val)
        or any(
            ch in val
            for ch in ("/", "\\", "@", "?", "#", ",", ";", "'", '"', "%", "$", "`", "(", ")", "{", "}", "|", "&", "<", ">")
        )
    ):
        raise ValueError("Invalid Host header")
    try:
        parsed = urlsplit(f"http://{val}")
    except ValueError as exc:
        raise ValueError("Invalid Host header") from exc
    if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError("Invalid Host header")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid Host port") from exc
    host = parsed.hostname or ""
    if not host or "%" in host:
        raise ValueError("Invalid Host header")
    # 校验主机名：合法无 zone ID 的 IPv4 / IPv6，或合法 DNS 标签（拒绝前导点、双点、非法符号）
    is_ip = False
    try:
        ip_obj = ipaddress.ip_address(host)
        if getattr(ip_obj, "scope_id", None) is not None:
            raise ValueError("IPv6 zone ID is not allowed in public origin")
        is_ip = True
        if isinstance(ip_obj, ipaddress.IPv6Address) and not val.startswith("["):
            raise ValueError("IPv6 Host must be bracketed")
    except ValueError as exc:
        if "bracketed" in str(exc) or "zone ID" in str(exc) or ":" in host:
            raise ValueError("Invalid Host header") from exc
    if not is_ip:
        if len(host) > 253 or not _DNS_HOST_RE.fullmatch(host):
            raise ValueError("Invalid Host header")
    formatted_host = f"[{host.lower()}]" if (is_ip and ":" in host) else host.lower()
    return formatted_host, port


def format_origin(scheme: str, formatted_host: str, port: Optional[int]) -> str:
    norm_scheme = (scheme or "").strip().lower()
    if norm_scheme not in ("http", "https"):
        raise ValueError("Unsupported URL scheme")
    if port is not None and not ((norm_scheme == "http" and port == 80) or (norm_scheme == "https" and port == 443)):
        origin = f"{norm_scheme}://{formatted_host}:{port}"
    else:
        origin = f"{norm_scheme}://{formatted_host}"
    if not _SAFE_ORIGIN_RE.fullmatch(origin):
        raise ValueError("Unsafe formatted origin")
    return origin


def normalize_configured_origin(raw_url: str) -> str:
    """校验并规范化部署配置的 ``public_base_url``（支持附带安全子路径前缀，自动去除末尾斜杠）。"""
    val = (raw_url or "").strip()
    if not val or any(ord(c) <= 32 or ord(c) >= 127 for c in val):
        raise ValueError("Empty or invalid configured public_base_url")
    parsed = urlsplit(val)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("Configured public_base_url must be a valid http(s) origin")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Configured public_base_url must not contain credentials")
    host, port = parse_strict_authority(parsed.netloc)
    base = format_origin(scheme, host, port)
    clean_path = (parsed.path or "").rstrip("/")
    if clean_path and (
        not clean_path.startswith("/")
        or "//" in clean_path
        or ".." in clean_path.split("/")
        or "." in clean_path.split("/")
        or not _SAFE_ORIGIN_PATH_RE.fullmatch(clean_path)
    ):
        raise ValueError("Configured public_base_url has invalid path")
    return f"{base}{clean_path}"


def host_matches_allowlist(formatted_host: str, port: Optional[int], scheme: str, allowed_hosts: Iterable[str]) -> bool:
    entries = [str(item or "").strip().lower() for item in allowed_hosts if str(item or "").strip()]
    if not entries or "*" in entries:
        return True
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    with_port = f"{formatted_host}:{effective_port}"
    for entry in entries:
        if entry == formatted_host or entry == with_port:
            return True
        if entry.startswith("*.") and len(entry) > 2:
            suffix = entry[1:]  # ".example.com"
            if formatted_host.endswith(suffix) and formatted_host != entry[2:]:
                return True
    return False
