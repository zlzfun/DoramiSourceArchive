import io
import os
import pathlib
import zipfile

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from llm.prompts import build_daily_brief_skill_style_guide
from services.proxy_headers import (
    format_origin,
    host_matches_allowlist,
    normalize_configured_origin,
    parse_strict_authority,
    peer_is_trusted_proxy,
)

router = APIRouter()
SKILL_DIR = pathlib.Path(__file__).parent.parent / "skill_templates" / "dorami-daily-brief"
SKILL_NAME = "dorami-daily-brief"


def _effective_server_origin_settings() -> tuple[str, tuple[str, ...]]:
    configured_env = (os.getenv("DORAMI_PUBLIC_BASE_URL") or "").strip()
    allowed_env_raw = (os.getenv("DORAMI_ALLOWED_HOSTS") or "").strip()
    configured_cfg = ""
    allowed_cfg: tuple[str, ...] = ()
    try:
        import api.app as app_module

        server_cfg = getattr(getattr(app_module, "settings", None), "server", None)
        if server_cfg is not None:
            configured_cfg = (getattr(server_cfg, "public_base_url", "") or "").strip()
            allowed_cfg = tuple(getattr(server_cfg, "allowed_hosts", ()) or ())
    except Exception:  # noqa: BLE001 - 独立挂载 router 的单元测试无 api.app 时回退环境变量
        pass
    configured = configured_env or configured_cfg
    allowed = tuple(x.strip() for x in allowed_env_raw.split(",") if x.strip()) if allowed_env_raw else allowed_cfg
    return configured, allowed


def derive_public_base_url(request: Request) -> str:
    """安全派生公开基址（供技能包等会随令牌外发的模板注入使用）：
    1. 若部署显式配置了 ``DORAMI_PUBLIC_BASE_URL`` / ``[server] public_base_url``，无条件采用该权威地址（彻底免疫 Host 伪造与反代丢端口）；
    2. 否则仅在直连对端落入可信反向代理网段（``DORAMI_FORWARDED_ALLOW_IPS``）时采信首跳 ``X-Forwarded-Host`` / ``X-Forwarded-Port``；
    3. 严格按 RFC 3986 校验 ``Host[:Port]`` 语法并对照 ``allowed_hosts``（若配置），拒绝畸形或未授权 Host（HTTP 400）。
    """
    configured_url, allowed_hosts = _effective_server_origin_settings()
    if configured_url:
        try:
            return normalize_configured_origin(configured_url)
        except ValueError as exc:
            raise HTTPException(status_code=500, detail="服务端 public_base_url 配置无效") from exc

    scheme = str(request.scope.get("scheme") or request.url.scheme or "http").strip().lower()
    if scheme not in ("http", "https"):
        scheme = "http"

    client_tuple = request.scope.get("client")
    peer_ip = client_tuple[0] if (isinstance(client_tuple, (tuple, list)) and len(client_tuple) >= 1) else None
    peer_port = client_tuple[1] if (isinstance(client_tuple, (tuple, list)) and len(client_tuple) >= 2) else None
    xf_proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    has_xff = "x-forwarded-for" in request.headers

    # 判定当前请求是否已经过可信反向代理鉴权：
    # - 无 ProxyHeadersMiddleware（如 TestClient）或未带 X-Forwarded-For 时，scope["client"][0] 即直连 peer IP；
    # - 经 Uvicorn ProxyHeadersMiddleware 处理且直连对端受信任时，若携带了 X-Forwarded-For，
    #   中间件会把 scope["client"] 改写为外部客户端 (xff_ip, 0)（真实 TCP 套接字源端口恒为 1..65535，绝不为 0），
    #   或在明文 HTTP 后端上按可信 X-Forwarded-Proto: https 将 scope["scheme"] 提升为 https。
    #   反之，若运行在真实 Uvicorn 下且对端不受中间件信任，则即便环境变量含该 IP，中间件也不会采信 https 协议升级。
    server_tuple = request.scope.get("server")
    is_starlette_testclient = (
        isinstance(server_tuple, (tuple, list))
        and len(server_tuple) >= 1
        and server_tuple[0] == "testserver"
    )
    proxy_middleware_rewrote_client = has_xff and (
        peer_port == 0
        or (
            scheme == "https"
            and xf_proto == "https"
            and not (request.scope.get("extensions") or {}).get("tls")
        )
    )
    proxy_middleware_rejected_proto = (
        not is_starlette_testclient
        and xf_proto == "https"
        and scheme == "http"
    )
    trusted_proxy = (not proxy_middleware_rejected_proto) and (
        peer_is_trusted_proxy(peer_ip) or proxy_middleware_rewrote_client
    )

    if trusted_proxy and xf_proto in ("http", "https"):
        scheme = xf_proto

    raw_host = ""
    if trusted_proxy:
        xf_host = (request.headers.get("x-forwarded-host") or "").split(",", 1)[0].strip()
        if xf_host:
            raw_host = xf_host
    if not raw_host:
        raw_host = (request.headers.get("host") or request.url.netloc or "").strip()

    try:
        formatted_host, port = parse_strict_authority(raw_host)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid Host header") from exc

    if trusted_proxy and port is None:
        xf_port = (request.headers.get("x-forwarded-port") or "").split(",", 1)[0].strip()
        if xf_port:
            if not xf_port.isdigit() or not (1 <= int(xf_port) <= 65535):
                raise HTTPException(status_code=400, detail="Invalid X-Forwarded-Port header")
            port = int(xf_port)

    if not host_matches_allowlist(formatted_host, port, scheme, allowed_hosts):
        raise HTTPException(status_code=400, detail="Untrusted Host header")

    return format_origin(scheme, formatted_host, port)


@router.get("/api/skill/daily-brief")
@router.get("/api/public/skill/daily-brief")
async def download_skill(request: Request):
    base_url = derive_public_base_url(request)
    skill_content = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    skill_content = skill_content.replace("{BASE_URL}", base_url)
    skill_content = skill_content.replace("{DAILY_BRIEF_STYLE_GUIDE}", build_daily_brief_skill_style_guide())

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for src_file in SKILL_DIR.rglob("*"):
            if src_file.is_dir():
                continue
            rel = src_file.relative_to(SKILL_DIR)
            if src_file.name == "SKILL.md":
                zf.writestr(f"{SKILL_NAME}/SKILL.md", skill_content)
            else:
                zf.write(src_file, f"{SKILL_NAME}/{rel}")
    buf.seek(0)

    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{SKILL_NAME}.zip"'},
    )
