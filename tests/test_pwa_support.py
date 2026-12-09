"""PWA preview guards and emitted deployment configuration; no live deployment."""
import configparser
import os
from pathlib import Path
import re
import subprocess

import pytest

from scripts.check_mobile_reader_e2e import configure
from scripts.preview_pwa import run, validate_named_tunnel, write_guest_config

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("minutes", [-1, 0, 241])
def test_public_preview_rejects_unbounded_lifetime(minutes):
    with pytest.raises(ValueError, match="lifetime"):
        run(minutes)


@pytest.mark.parametrize("hostname", ["https://preview.example.com", "*.example.com", "example.com/path", "-bad.example.com"])
def test_named_preview_rejects_non_exact_hosts(tmp_path, hostname):
    credentials = tmp_path / "tunnel.json"
    credentials.touch()
    with pytest.raises(ValueError, match="exact DNS hostname"):
        validate_named_tunnel(hostname, "preview", credentials)


def test_named_preview_requires_complete_explicit_configuration(tmp_path):
    with pytest.raises(ValueError, match="supplied together"):
        validate_named_tunnel("preview.example.com", None, None)
    credentials = tmp_path / "missing.json"
    with pytest.raises(ValueError, match="does not exist"):
        validate_named_tunnel("preview.example.com", "preview", credentials)
    credentials.touch()
    validate_named_tunnel("preview.example.com", "preview", credentials)
    validate_named_tunnel(None, None, None)


def test_guest_proxy_configuration_is_private_and_preview_only(tmp_path):
    config = write_guest_config(tmp_path, 'session="test"')
    assert config.parent == tmp_path
    assert config.stat().st_mode & 0o777 == 0o600
    assert "preview:" in config.read_text()
    assert "'/api':" in config.read_text()
    assert 'session=\\"test\\"' in config.read_text()
    assert "cookie" not in (ROOT / "frontend/vite.config.js").read_text()


def test_sandbox_signing_keys_are_random_per_run(tmp_path):
    keys = []
    for name in ("first", "second"):
        directory = tmp_path / name
        directory.mkdir()
        configure(directory, 19001)
        parser = configparser.ConfigParser()
        parser.read(directory / "backend.ini")
        keys.append(parser["auth"]["secret"])
    assert keys[0] != keys[1]
    assert all(len(key) >= 40 for key in keys)


def assert_pwa_locations(config):
    for path in ("sw.js", "manifest.webmanifest"):
        match = re.search(r"location = /" + re.escape(path) + r" \{([\s\S]+?)\n    \}", config)
        assert match, path
        assert "expires -1;" in match[1]
        assert "try_files $uri =404;" in match[1]
        assert "add_header" not in match[1]  # keep inherited security headers
    assert "types { application/manifest+json webmanifest; }" in config


def assert_transport_and_cache_locations(config, *, expect_gzip_static: bool):
    # Hashed Vite assets: long-lived cache without location-level add_header (keeps security headers).
    for prefix in ("/assets/", "/fonts/"):
        match = re.search(r"location " + re.escape(prefix) + r" \{([\s\S]+?)\n    \}", config)
        assert match, prefix
        assert "expires 1y;" in match[1], prefix
        assert "try_files $uri =404;" in match[1], prefix
        assert "add_header" not in match[1], prefix

    # Server-level text & JSON compression
    assert "gzip on;" in config
    assert "gzip_vary on;" in config
    if expect_gzip_static:
        assert "gzip_static on;" in config
    else:
        assert "gzip_static on;" not in config
    for mime in (
        "text/css",
        "text/javascript",
        "application/javascript",
        "application/json",
        "application/manifest+json",
        "image/svg+xml",
    ):
        assert mime in config, mime

    # Streaming SSE & MCP must disable compression and proxy buffering on every hop.
    for loc_pat in (
        r"location = /api/reader/ai/translation-jobs/events",
        r"location /mcp",
    ):
        match = re.search(loc_pat + r" \{([\s\S]+?)\n    \}", config)
        assert match, loc_pat
        assert "gzip off;" in match[1], loc_pat
        assert "proxy_buffering off;" in match[1], loc_pat
        assert "proxy_pass " in match[1], loc_pat

    # Archive Sync binary/media endpoints verify raw Content-Length (including SVG) -> must keep identity.
    for sync_prefix in ("/api/archive/v2/media/", "/api/archive/v2/podcast-audio/"):
        match = re.search(r"location \^~ " + re.escape(sync_prefix) + r" \{([\s\S]+?)\n    \}", config)
        assert match, sync_prefix
        assert "gzip off;" in match[1], sync_prefix
        assert "proxy_pass " in match[1], sync_prefix


@pytest.mark.parametrize("ssl,redirect", [("false", "false"), ("true", "false"), ("true", "true")])
def test_deploy_renders_pwa_locations_in_all_modes(tmp_path, ssl, redirect):
    source = (ROOT / "deploy.sh").read_text()
    # Execute the real renderer only (issue #126: rendering and the online write are split — the writer lives in
    # scripts/deploy-baremetal.sh's change-set flow); never source the deployment entry.
    function = source[source.index("render_nginx_site_config() {"):source.index("check_nginx_ssl_inputs() {")]
    cert = tmp_path / "test.pem"
    cert.touch()
    fakebin = tmp_path / "emptybin"
    fakebin.mkdir()
    destination = tmp_path / "site.conf"
    script = f'''set -eu
truthy() {{ [ "$1" = true ]; }}
fail() {{ echo "$*" >&2; exit 1; }}
{function}
render_nginx_site_config 127.0.0.1 8088 > "$OUTPUT"
'''
    env = {**os.environ, "PATH": f"{fakebin}:/usr/bin:/bin", "OUTPUT": str(destination), "SUDO": "", "NGINX_ENABLE_SSL": ssl,
           "NGINX_SSL_REDIRECT": redirect, "NGINX_SERVER_NAME": "reader.example", "NGINX_ENABLE_HSTS": "true",
           "NGINX_SSL_CERT_FILE": str(cert), "NGINX_SSL_KEY_FILE": str(cert), "NGINX_LISTEN_PORT": "80",
           "NGINX_SSL_LISTEN_PORT": "443", "NGINX_HTML_DIR": "/tmp/site"}
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True, text=True)
    rendered = destination.read_text()
    assert_pwa_locations(rendered)
    assert_transport_and_cache_locations(rendered, expect_gzip_static=False)


@pytest.mark.parametrize(
    "nginx_version,expect_directive",
    [
        ("1.24.0", "listen 443 ssl http2;"),
        ("1.28.3", "http2 on;"),
    ],
)
def test_deploy_enables_gzip_static_and_http2_when_nginx_modules_exist(tmp_path, nginx_version, expect_directive):
    source = (ROOT / "deploy.sh").read_text()
    function = source[source.index("render_nginx_site_config() {"):source.index("check_nginx_ssl_inputs() {")]
    cert = tmp_path / "test.pem"
    cert.touch()
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_nginx = fakebin / "nginx"
    fake_nginx.write_text(
        f"#!/bin/sh\necho 'nginx version: nginx/{nginx_version}' >&2\n"
        "echo 'configure arguments: --with-http_gzip_static_module --with-http_v2_module' >&2\n"
    )
    fake_nginx.chmod(0o755)
    destination = tmp_path / "site.conf"
    script = f'''set -eu
truthy() {{ [ "$1" = true ]; }}
fail() {{ echo "$*" >&2; exit 1; }}
{function}
render_nginx_site_config 127.0.0.1 8088 > "$OUTPUT"
'''
    env = {**os.environ, "PATH": f"{fakebin}:/usr/bin:/bin", "OUTPUT": str(destination), "SUDO": "", "NGINX_ENABLE_SSL": "true",
           "NGINX_SSL_REDIRECT": "true", "NGINX_SERVER_NAME": "reader.example", "NGINX_ENABLE_HSTS": "true",
           "NGINX_SSL_CERT_FILE": str(cert), "NGINX_SSL_KEY_FILE": str(cert), "NGINX_LISTEN_PORT": "80",
           "NGINX_SSL_LISTEN_PORT": "443", "NGINX_HTML_DIR": "/tmp/site"}
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True, text=True)
    rendered = destination.read_text()
    assert_transport_and_cache_locations(rendered, expect_gzip_static=True)
    assert expect_directive in rendered
    assert "proxy_set_header Host 127.0.0.1:8088;" in rendered


def _strip_nginx_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def assert_edge_nginx_guards(raw_edge: str) -> None:
    edge = _strip_nginx_comments(raw_edge)
    # Extract the TLS 443 server block and strip nested location blocks to inspect direct server directives.
    tls_idx = edge.index("listen 443 ssl")
    server_start = edge.rindex("server {", 0, tls_idx)
    depth = 0
    server_end = len(edge)
    for pos, ch in enumerate(edge[server_start:], server_start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                server_end = pos + 1
                break
    tls_server = edge[server_start:server_end]
    direct_lines = re.sub(r"location\b[^{]*\{[^{}]*\}", "", tls_server)
    assert re.search(r"^\s*http2 on;\s*$", direct_lines, re.M), "TLS server 缺少直属 http2 on;"
    assert re.search(r"^\s*gzip off;\s*$", direct_lines, re.M), "TLS server 缺少直属 gzip off;"
    for loc_pat in (r"location = /api/reader/ai/translation-jobs/events", r"location /mcp"):
        match = re.search(loc_pat + r" \{([^{}]+)\}", tls_server)
        assert match, loc_pat
        assert re.search(r"^\s*gzip off;\s*$", match[1], re.M), loc_pat
        assert re.search(r"^\s*proxy_buffering off;\s*$", match[1], re.M), loc_pat


def test_deploy_omits_dynamic_gzip_when_compiled_without_gzip_module(tmp_path):
    source = (ROOT / "deploy.sh").read_text()
    function = source[source.index("render_nginx_site_config() {"):source.index("check_nginx_ssl_inputs() {")]
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_nginx = fakebin / "nginx"
    fake_nginx.write_text(
        "#!/bin/sh\necho 'nginx version: nginx/1.24.0' >&2\n"
        "echo 'configure arguments: --without-http_gzip_module' >&2\n"
    )
    fake_nginx.chmod(0o755)
    destination = tmp_path / "site.conf"
    script = f'''set -eu
truthy() {{ [ "$1" = true ]; }}
fail() {{ echo "$*" >&2; exit 1; }}
{function}
render_nginx_site_config 127.0.0.1 8088 > "$OUTPUT"
'''
    env = {**os.environ, "PATH": f"{fakebin}:/usr/bin:/bin", "OUTPUT": str(destination), "SUDO": "", "NGINX_ENABLE_SSL": "false",
           "NGINX_SSL_REDIRECT": "false", "NGINX_SERVER_NAME": "_", "NGINX_ENABLE_HSTS": "false",
           "NGINX_SSL_CERT_FILE": "", "NGINX_SSL_KEY_FILE": "", "NGINX_LISTEN_PORT": "80",
           "NGINX_SSL_LISTEN_PORT": "443", "NGINX_HTML_DIR": "/tmp/site"}
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True, text=True)
    rendered = _strip_nginx_comments(destination.read_text())
    assert "gzip " not in rendered and "gzip_types" not in rendered
    assert "add_header " not in rendered, "纯 HTTP 裸机 server 不新增 server 级 add_header 以免截断宿主 http{} 头继承"
    assert "proxy_buffering off;" in rendered


def test_docker_configuration_and_negative_guard():
    config = (ROOT / "docker/nginx.conf").read_text()
    assert_pwa_locations(config)
    assert_transport_and_cache_locations(config, expect_gzip_static=True)
    for broken in (config.replace("try_files $uri =404;", "try_files $uri /index.html;"),
                   config.replace("expires -1;", "expires 1y;")):
        with pytest.raises(AssertionError):
            assert_pwa_locations(broken)
    for broken_transport in (
        config.replace("location /assets/", "location /legacy-assets/"),
        config.replace("gzip off;", "gzip on;"),
        config.replace("proxy_buffering off;", "proxy_buffering on;"),
    ):
        with pytest.raises(AssertionError):
            assert_transport_and_cache_locations(broken_transport, expect_gzip_static=True)

    edge = (ROOT / "docker/edge-nginx.conf.example").read_text()
    assert_edge_nginx_guards(edge)
    sse_marker = "location = /api/reader/ai/translation-jobs/events {"
    mcp_marker = "location /mcp {"
    sse_at = edge.index(sse_marker)
    mcp_at = edge.index(mcp_marker)
    for broken_edge in (
        edge.replace("    http2 on;\n", ""),
        edge.replace("    gzip off;\n", "    gzip on;\n", 1),
        edge[:sse_at] + edge[sse_at:mcp_at].replace("        gzip off;\n", "", 1) + edge[mcp_at:],
        edge[:sse_at] + edge[sse_at:mcp_at].replace("        proxy_buffering off;\n", "", 1) + edge[mcp_at:],
        edge[:mcp_at] + edge[mcp_at:].replace("        gzip off;\n", "", 1),
        edge[:mcp_at] + edge[mcp_at:].replace("        proxy_buffering off;\n", "", 1),
    ):
        with pytest.raises(AssertionError):
            assert_edge_nginx_guards(broken_edge)
