"""Wave P2（issue #358）阅读衍生图 ``variant=reader-v1`` 与文章详情/列表 SQLite 查询瘦身测试。"""

from __future__ import annotations

from dataclasses import replace
import datetime as dt
import hashlib
import io
import os
import sys

from fastapi.testclient import TestClient
import httpx
from PIL import Image
import pytest
from sqlalchemy import event
from sqlmodel import Session

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from config import RuntimeConfig  # noqa: E402
from models.db import ArticleRecord, MediaAssetRecord  # noqa: E402
from services import guest_access as guest_access_service  # noqa: E402
from services import media_derivatives as md  # noqa: E402
from services import media_store as ms  # noqa: E402
from services.media_store import MediaStore, url_hash_of  # noqa: E402
from services.object_storage import ObjectStorage  # noqa: E402
from storage.impl.db_storage import DatabaseStorage  # noqa: E402
from tests.conftest import seed_default_accounts  # noqa: E402
from tests.test_object_storage import FakeBucket, oss_config  # noqa: E402


def _now_iso(offset_days: int = 0) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=offset_days)).isoformat()


async def _public_ok(_host: str) -> bool:
    return True


def _make_large_png(width: int = 1800, height: int = 1200) -> bytes:
    """构造体积 > 120 KiB 且可显著压缩为 WebP 的单帧光栅 PNG。"""
    raw = os.urandom(width * height * 3)
    # 混合平滑色块与局部纹理：PNG 无损体积 > 200 KiB，WebP Q80 缩至 1280 宽后远小于原图
    buf = bytearray(raw)
    stride = width * 3
    for y in range(height):
        row_off = y * stride
        r_base = (y * 255) // max(1, height)
        for x in range(width):
            px = row_off + x * 3
            buf[px] = (r_base + (buf[px] & 0x1F)) & 0xFF
            buf[px + 1] = (((x * 255) // max(1, width)) + (buf[px + 1] & 0x1F)) & 0xFF
            buf[px + 2] = (120 + (buf[px + 2] & 0x1F)) & 0xFF
    img = Image.frombytes("RGB", (width, height), bytes(buf))
    out = io.BytesIO()
    img.save(out, format="PNG", compress_level=1)
    data = out.getvalue()
    assert len(data) >= md.MIN_DERIVATIVE_SOURCE_BYTES
    return data


def _make_small_png() -> bytes:
    img = Image.new("RGB", (64, 64), (40, 90, 160))
    out = io.BytesIO()
    img.save(out, format="PNG")
    data = out.getvalue()
    assert len(data) < md.MIN_DERIVATIVE_SOURCE_BYTES
    return data


def _make_animated_gif() -> bytes:
    frame1 = Image.frombytes("RGB", (400, 320), os.urandom(400 * 320 * 3))
    frame2 = Image.frombytes("RGB", (400, 320), os.urandom(400 * 320 * 3))
    out = io.BytesIO()
    frame1.save(out, format="GIF", save_all=True, append_images=[frame2], duration=120, loop=0)
    data = out.getvalue()
    assert len(data) >= md.MIN_DERIVATIVE_SOURCE_BYTES
    return data


def _make_exif_rotated_jpeg() -> bytes:
    """原始像素 900x1600，但 EXIF Orientation=6（顺时针旋转 90° 后逻辑尺寸为 1600x900 > 1280 宽）。"""
    raw = bytearray(os.urandom(900 * 1600 * 3))
    for i in range(0, len(raw), 3):
        raw[i] = (100 + (raw[i] & 0x3F)) & 0xFF
    img = Image.frombytes("RGB", (900, 1600), bytes(raw))
    exif = Image.Exif()
    exif[0x0112] = 6  # Rotate 90 CW -> upright 1600x900
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=98, exif=exif.tobytes())
    data = out.getvalue()
    assert len(data) >= md.MIN_DERIVATIVE_SOURCE_BYTES
    return data


def _setup_app(monkeypatch, tmp_path, *, payload_map: dict[str, tuple[bytes, str]] | None = None, **store_kwargs):
    import api.app as app_module

    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'p2_media.db'}")
    monkeypatch.setattr(app_module, "db_sink", sink)
    monkeypatch.setattr(
        app_module,
        "settings",
        replace(app_module.settings, runtime=RuntimeConfig(role="all")),
    )
    seed_default_accounts(sink.engine)
    monkeypatch.setattr(ms, "_resolve_is_public", _public_ok)

    routes = payload_map or {}

    def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url)
        if key not in routes:
            return httpx.Response(404, content=b"not found")
        body, ctype = routes[key]
        return httpx.Response(200, content=body, headers={"content-type": ctype})

    store = MediaStore(
        sink.engine,
        tmp_path / "media",
        transport=httpx.MockTransport(handler),
        derived_min_free_bytes=0,
        **store_kwargs,
    )
    monkeypatch.setattr(app_module, "media_store", store)
    return app_module, sink, store


def _login(client: TestClient, username: str = "user", password: str = "user") -> None:
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text


def test_runtime_advertises_media_variants_by_store_state(monkeypatch, tmp_path):
    app_module, _, store = _setup_app(monkeypatch, tmp_path)
    with TestClient(app_module.app) as client:
        _login(client)
        rt = client.get("/api/runtime").json()
        assert rt["media_variants"] == ["reader-v1"]

        store.derivatives_enabled = False
        rt_disabled = client.get("/api/runtime").json()
        assert rt_disabled["media_variants"] == []

        store.derivatives_enabled = True
        store.derived_quota_bytes = 0
        assert client.get("/api/runtime").json()["media_variants"] == []

        monkeypatch.setattr(app_module, "media_store", None)
        assert client.get("/api/runtime").json()["media_variants"] == []


def test_proxy_reader_v1_cold_no_store_then_immutable_webp_without_touching_raw(monkeypatch, tmp_path):
    large_png = _make_large_png(1800, 1200)
    img_url = "https://cdn.example.com/chart-large.png"
    app_module, sink, store = _setup_app(
        monkeypatch,
        tmp_path,
        payload_map={img_url: (large_png, "image/png")},
    )
    expected_sha = hashlib.sha256(large_png).hexdigest()

    with TestClient(app_module.app) as client:
        _login(client)
        # 首访衍生图尚未生成：零转码阻塞立即回原图，但必须 private, no-store 防 1 年缓存污染
        cold = client.get("/api/media/proxy", params={"url": img_url, "variant": "reader-v1"})
        assert cold.status_code == 200
        assert cold.content == large_png
        assert cold.headers["content-type"].startswith("image/png")
        assert cold.headers["cache-control"] == "private, no-store"
        assert cold.headers["x-content-type-options"] == "nosniff"

        assert md.wait_for_derivative_worker(timeout=5.0)

        # 后台 worker 完成后二次请求：返回缩小后的 WebP + 1 年 immutable
        warm = client.get("/api/media/proxy", params={"url": img_url, "variant": "reader-v1"})
        assert warm.status_code == 200
        assert warm.headers["content-type"].startswith("image/webp")
        assert warm.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert len(warm.content) < len(large_png) // 2
        with Image.open(io.BytesIO(warm.content)) as decoded:
            assert decoded.format == "WEBP"
            assert decoded.size == (1280, 853)

        # Range 与 HEAD 仍正常可用
        partial = client.get(
            "/api/media/proxy",
            params={"url": img_url, "variant": "reader-v1"},
            headers={"Range": "bytes=0-15"},
        )
        assert partial.status_code == 206
        assert partial.content == warm.content[:16]

        # 不带 variant 的原始代理与数据库归档记录保持 100% 原始字节
        raw_resp = client.get("/api/media/proxy", params={"url": img_url})
        assert raw_resp.status_code == 200
        assert raw_resp.content == large_png
        assert raw_resp.headers["content-type"].startswith("image/png")
        assert "immutable" in raw_resp.headers["cache-control"]

    with Session(sink.engine) as session:
        rec = session.get(MediaAssetRecord, url_hash_of(img_url))
        assert rec is not None
        assert rec.content_hash == expected_sha
        assert rec.size_bytes == len(large_png)
        assert rec.mime == "image/png"


def test_guest_does_not_enqueue_cpu_but_consumes_prebuilt_webp_and_unknown_variant_no_store(
    monkeypatch, tmp_path
):
    large_png = _make_large_png(1600, 1000)
    img_url = "https://cdn.example.com/guest-view.png"
    app_module, sink, store = _setup_app(
        monkeypatch,
        tmp_path,
        payload_map={img_url: (large_png, "image/png")},
    )
    with Session(sink.engine) as session:
        guest_access_service.set_guest_access_enabled(session, True)

    # 先把原图缓存进媒体库（不触发 reader-v1 衍生）
    with TestClient(app_module.app) as authed:
        _login(authed)
        raw = authed.get("/api/media/proxy", params={"url": img_url})
        assert raw.status_code == 200
        # 未知 variant：回退原图且标 private, no-store
        unk = authed.get("/api/media/proxy", params={"url": img_url, "variant": "reader-v99"})
        assert unk.status_code == 200
        assert unk.content == large_png
        assert unk.headers["cache-control"] == "private, no-store"

    digest = hashlib.sha256(large_png).hexdigest()
    assert not md.webp_path_for(store, digest).exists()

    # 游客请求尚未生成的 reader-v1：返回原图 + private, no-store，且不触发后台 CPU 转码
    with TestClient(app_module.app) as guest:
        assert guest.post("/api/auth/guest", json={"entry": "login_page"}).status_code == 200
        g_cold = guest.get("/api/media/proxy", params={"url": img_url, "variant": "reader-v1"})
        assert g_cold.status_code == 200
        assert g_cold.content == large_png
        assert g_cold.headers["cache-control"] == "private, no-store"
        assert md.wait_for_derivative_worker(timeout=2.0)
        assert not md.webp_path_for(store, digest).exists()

    # 一旦正式读者或入库预取触发生成完毕，游客再次访问即可直接命中 WebP
    with Session(sink.engine) as session:
        rec = session.get(MediaAssetRecord, url_hash_of(img_url))
        assert md.build_reader_v1_sync(store, rec) == "created"

    with TestClient(app_module.app) as guest:
        assert guest.post("/api/auth/guest", json={"entry": "login_page"}).status_code == 200
        g_warm = guest.get("/api/media/proxy", params={"url": img_url, "variant": "reader-v1"})
        assert g_warm.status_code == 200
        assert g_warm.headers["content-type"].startswith("image/webp")
        assert "immutable" in g_warm.headers["cache-control"]


def test_passthrough_guards_small_svg_animated_pixel_bomb_and_exif_transpose(monkeypatch, tmp_path):
    small_png = _make_small_png()
    svg_bytes = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
                 + b'<rect width="100" height="100"/>' * 4500
                 + b"</svg>")
    assert len(svg_bytes) >= md.MIN_DERIVATIVE_SOURCE_BYTES
    anim_gif = _make_animated_gif()
    exif_jpg = _make_exif_rotated_jpeg()

    urls = {
        "https://cdn.example.com/small.png": (small_png, "image/png"),
        "https://cdn.example.com/diagram.svg": (svg_bytes, "image/svg+xml"),
        "https://cdn.example.com/demo.gif": (anim_gif, "image/gif"),
        "https://cdn.example.com/photo-exif.jpg": (exif_jpg, "image/jpeg"),
    }
    app_module, sink, store = _setup_app(monkeypatch, tmp_path, payload_map=urls)

    with TestClient(app_module.app) as client:
        _login(client)
        # < 120 KiB 小图与 SVG：首访直接判定永久直通（immutable 原图），无需入队
        r_small = client.get(
            "/api/media/proxy",
            params={"url": "https://cdn.example.com/small.png", "variant": "reader-v1"},
        )
        assert r_small.status_code == 200
        assert r_small.content == small_png
        assert "immutable" in r_small.headers["cache-control"]

        r_svg = client.get(
            "/api/media/proxy",
            params={"url": "https://cdn.example.com/diagram.svg", "variant": "reader-v1"},
        )
        assert r_svg.status_code == 200
        assert r_svg.content == svg_bytes
        assert r_svg.headers["content-type"].startswith("image/svg+xml")
        assert "immutable" in r_svg.headers["cache-control"]

        # GIF 统一免解码直通：首访直接返回原 GIF + immutable（既保留多帧动画，也彻底避开 GifImagePlugin 首帧画布扩展，Codex 复检 P1-1）
        r_gif = client.get(
            "/api/media/proxy",
            params={"url": "https://cdn.example.com/demo.gif", "variant": "reader-v1"},
        )
        assert r_gif.content == anim_gif
        assert r_gif.headers["content-type"].startswith("image/gif")
        assert "immutable" in r_gif.headers["cache-control"]

        # EXIF Orientation=6 照片：转正为横图并按 1280 宽等比缩放为 1280x720 WebP
        client.get(
            "/api/media/proxy",
            params={"url": "https://cdn.example.com/photo-exif.jpg", "variant": "reader-v1"},
        )
        assert md.wait_for_derivative_worker(timeout=5.0)
        r_exif = client.get(
            "/api/media/proxy",
            params={"url": "https://cdn.example.com/photo-exif.jpg", "variant": "reader-v1"},
        )
        assert r_exif.headers["content-type"].startswith("image/webp")
        with Image.open(io.BytesIO(r_exif.content)) as webp_img:
            assert webp_img.size == (1280, 720)

    # 超像素上限护栏：通过调低 MAX_SOURCE_PIXELS 验证解码前直接短路写 .passthrough
    monkeypatch.setattr(md, "MAX_SOURCE_PIXELS", 500 * 500)
    huge_bytes = _make_large_png(800, 800)
    huge_hash = hashlib.sha256(huge_bytes).hexdigest()
    huge_path = store.root / huge_hash[:2] / f"{huge_hash}.png"
    huge_path.parent.mkdir(parents=True, exist_ok=True)
    huge_path.write_bytes(huge_bytes)
    fake_rec = MediaAssetRecord(
        url_hash="a" * 64,
        url="https://cdn.example.com/bomb.png",
        content_hash=huge_hash,
        ext=".png",
        mime="image/png",
        size_bytes=len(huge_bytes),
        status="cached",
        created_at=_now_iso(),
        updated_at=_now_iso(),
    )
    assert md.build_reader_v1_sync(store, fake_rec) == "passthrough"
    assert md.passthrough_path_for(store, huge_hash).is_file()
    assert not md.webp_path_for(store, huge_hash).exists()


def test_quota_eviction_active_read_pin_oss_lease_and_synced_gc(monkeypatch, tmp_path):
    png1 = _make_large_png(1600, 1100)
    png2 = _make_large_png(1700, 1100)
    u1 = "https://cdn.example.com/one.png"
    u2 = "https://cdn.example.com/two.png"

    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'oss_derived.db'}")
    bucket = FakeBucket()
    remote = ObjectStorage(
        sink.engine,
        tmp_path / "media",
        "media",
        replace(oss_config(), media_cache_max_mb=0, cache_min_age_seconds=0),
        bucket_factory=lambda _: bucket,
    )
    monkeypatch.setattr(ms, "_resolve_is_public", _public_ok)

    def handler(req: httpx.Request) -> httpx.Response:
        body = png1 if str(req.url) == u1 else png2
        return httpx.Response(200, content=body, headers={"content-type": "image/png"})

    store = MediaStore(
        sink.engine,
        remote.root,
        transport=httpx.MockTransport(handler),
        object_storage=remote,
        derived_min_free_bytes=0,
    )

    import asyncio

    rec1 = asyncio.run(store.get_or_fetch(u1))
    rec2 = asyncio.run(store.get_or_fetch(u2))
    assert rec1 is not None and rec2 is not None

    # 原图本地缓存被 OSS 回收后，衍生构建仍可经 storage.pin 租约拉回原图完成转码，且 OSS 回收不会误删 derived/
    assert remote.evict_cache()["evicted_files"] == 2
    assert md.build_reader_v1_sync(store, rec1) == "created"
    w1 = md.webp_path_for(store, rec1.content_hash)
    assert w1.is_file()
    remote.evict_cache()
    assert w1.is_file()

    # 将配额压到仅够容纳单张 WebP：若 w1 正在流式读取（acquire），配额淘汰必须跳过 w1；释放后可正常淘汰最旧项
    os.utime(w1, (1_700_000_000, 1_700_000_000))
    store.derived_quota_bytes = w1.stat().st_size + 1
    md._read_registry.acquire(store.root, rec1.content_hash)
    try:
        assert md.build_reader_v1_sync(store, rec2) == "created"
        w2 = md.webp_path_for(store, rec2.content_hash)
        assert w1.is_file() and w2.is_file()
    finally:
        md._read_registry.release(store.root, rec1.content_hash)

    evicted = md.enforce_derived_quota(store)
    assert evicted["evicted_files"] == 1
    assert not w1.exists() and w2.is_file()

    # 同步媒体 GC 回收孤儿原图时一并清理衍生文件
    with Session(sink.engine) as session:
        db_rec2 = session.get(MediaAssetRecord, rec2.url_hash)
        db_rec2.sync_authority_id = "upstream-node"
        db_rec2.updated_at = _now_iso(-40)
        session.add(db_rec2)
        session.commit()
    gc_res = store.gc_remote_unreferenced(grace_days=7)
    assert gc_res["records_deleted"] >= 1
    assert not w2.exists()


def test_articles_detail_single_session_and_podcast_queries_gated(monkeypatch, tmp_path):
    app_module, sink, _ = _setup_app(monkeypatch, tmp_path)
    now = _now_iso()
    with Session(sink.engine) as session:
        for idx in range(4):
            session.add(
                ArticleRecord(
                    id=f"art-{idx}",
                    title=f"普通文章 {idx}",
                    content=f"正文 {idx}",
                    content_type="rss_article",
                    source_id="qbitai",
                    source_url=f"https://example.com/art-{idx}",
                    publish_date=now,
                    fetched_date=now,
                    has_content=True,
                )
            )
        for idx in range(3):
            session.add(
                ArticleRecord(
                    id=f"pod-{idx}",
                    title=f"播客单集 {idx}",
                    content=f"简介 {idx}",
                    content_type="podcast_episode",
                    source_id="latent_space_podcast",
                    source_url=f"https://example.com/pod-{idx}",
                    publish_date=now,
                    fetched_date=now,
                    has_content=True,
                )
            )
        session.commit()

    statements: list[str] = []
    connects = 0

    def _on_exec(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    def _on_connect(_dbapi_conn, _conn_record):
        nonlocal connects
        connects += 1

    event.listen(sink.engine, "before_cursor_execute", _on_exec)
    event.listen(sink.engine, "connect", _on_connect)
    try:
        with TestClient(app_module.app) as client:
            _login(client, "admin", "admin")

            # 1) 纯文章列表：0 次播客资产表查询，0 次 podcast_premium_score_threshold 查询
            statements.clear()
            res_list = client.get("/api/articles", params={"content_type": "rss_article", "limit": 10, "include_total": "true"})
            assert res_list.status_code == 200
            assert len(res_list.json()["items"]) == 4
            joined = "\n".join(statements).lower()
            assert "podcast_processings" not in joined
            assert "podcast_text_publications" not in joined
            assert "podcast_artifacts" not in joined

            # 2) 多条播客列表：podcast_premium_score_threshold 仅查 1 次（不再 N 次重复查）
            statements.clear()
            res_pod = client.get("/api/articles", params={"content_type": "podcast_episode", "limit": 10, "include_total": "true"})
            assert res_pod.status_code == 200
            assert len(res_pod.json()["items"]) == 3
            threshold_queries = [
                s for s in statements if "app_settings" in s.lower()
            ]
            assert len(threshold_queries) == 1

            # 3) 单篇普通文章详情（中间件已缓存会话后）：仅开 1 次 NullPool 连接，且零播客资产表查询
            # 先发一次轻量请求热身确保 cookie 无需迁移逻辑干扰，然后精确计量详情路由自身连接数
            statements.clear()
            connects = 0
            res_detail = client.get("/api/articles/art-0")
            assert res_detail.status_code == 200
            assert res_detail.json()["id"] == "art-0"
            detail_sql = "\n".join(statements).lower()
            assert "podcast_processings" not in detail_sql
            assert "podcast_text_publications" not in detail_sql
            assert "podcast_artifacts" not in detail_sql
            # 1 次中间件账号核验连接 + 1 次详情线程池单 Session 连接（此前详情路由自身要开 3 次 Session）
            assert connects <= 2
    finally:
        event.remove(sink.engine, "before_cursor_execute", _on_exec)
        event.remove(sink.engine, "connect", _on_connect)


def test_codex_p1_pre_decode_webp_vp8x_and_ico_never_enter_pillow_open(monkeypatch, tmp_path):
    """Codex P1-1：巨幅画布 WebP(VP8X / VP8L)与 ICO 必须在调用 Image.open(libwebp 缓冲分配)之前被纯二进制头预检拦截。"""
    _, _, store = _setup_app(monkeypatch, tmp_path)

    # 构造 6000x5000 = 30,000,000 (> 25M) 画布的 VP8X WebP 头（填充至 >= 120 KiB）
    w_minus_1 = (6000 - 1).to_bytes(3, "little")
    h_minus_1 = (5000 - 1).to_bytes(3, "little")
    vp8x_payload = bytes([0x00, 0x00, 0x00, 0x00]) + w_minus_1 + h_minus_1
    riff_body = b"WEBP" + b"VP8X" + (10).to_bytes(4, "little") + vp8x_payload + (b"\x00" * (130 * 1024))
    oversized_webp = b"RIFF" + len(riff_body).to_bytes(4, "little") + riff_body

    # 构造带动画标志 (0x02) 的常规尺寸 VP8X WebP（同样不应进入 libwebp WebPAnimDecoderNew）
    anim_vp8x = (
        b"RIFF"
        + (26 + 130 * 1024).to_bytes(4, "little")
        + b"WEBP"
        + b"VP8X"
        + (10).to_bytes(4, "little")
        + bytes([0x02, 0x00, 0x00, 0x00])
        + (799).to_bytes(3, "little")
        + (599).to_bytes(3, "little")
        + (b"\x00" * (130 * 1024))
    )

    # 构造 >= 120 KiB 的 ICO 头（ICOImagePlugin._open 会直接调 load()）
    ico_bytes = b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00" + (b"\x00" * (130 * 1024))

    # 构造伪装成 image/png MIME 的 GIF：逻辑画布 100x100，但首帧描述符 (0x2C) 偏移+宽高达 6000x5000（Codex 复检 P1-1）
    mislabeled_gif = (
        b"GIF89a"
        + (100).to_bytes(2, "little")
        + (100).to_bytes(2, "little")
        + b"\x00\x00\x00"
        + b"\x2c"
        + (1000).to_bytes(2, "little")
        + (1000).to_bytes(2, "little")
        + (5000).to_bytes(2, "little")
        + (5000).to_bytes(2, "little")
        + b"\x00"
        + (b"\x00" * (130 * 1024))
    )

    def _forbid_pillow_open(*_args, **_kwargs):
        raise AssertionError("Image.open should NOT be called on oversized/animated WebP, GIF, or ICO")

    monkeypatch.setattr(md.Image, "open", _forbid_pillow_open)

    for idx, (blob, ext, mime) in enumerate([
        (oversized_webp, ".webp", "image/webp"),
        (anim_vp8x, ".webp", "image/webp"),
        (ico_bytes, ".ico", "image/x-icon"),
        (mislabeled_gif, ".png", "image/png"),
    ]):
        digest = hashlib.sha256(blob).hexdigest()
        raw_path = store.root / digest[:2] / f"{digest}{ext}"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(blob)
        rec = MediaAssetRecord(
            url_hash=f"{idx:064x}",
            url=f"https://cdn.example.com/precheck-{idx}{ext}",
            content_hash=digest,
            ext=ext,
            mime=mime,
            size_bytes=len(blob),
            status="cached",
            created_at=_now_iso(),
            updated_at=_now_iso(),
        )
        assert md.build_reader_v1_sync(store, rec) == "passthrough"
        assert md.passthrough_path_for(store, digest).is_file()


def test_codex_p2_derived_route_local_oss_shortcircuit_trns_alpha_quota_and_io_retry(
    monkeypatch, tmp_path
):
    """覆盖 Codex P2-1/3/4/5/6/8/9 与 P3-1：
    - /api/media/derived/reader-v1 专用路径、回源 302 private, no-store；
    - 本地已有 WebP 时即便原图已从本地淘汰且 OSS 故障仍直接本地命中；
    - RGB tRNS 透明色 PNG 在缩放后保留 alpha=0；
    - 单文件超总配额不清空既有缓存、写后余盘不足不落盘；
    - 临时读盘 OSError 不固化 .passthrough，恢复后可正常转码；
    - 在途读取期间 GC 标记延迟补删、释放租约后自动删除，且单个衍生 unlink 异常不中断后续原图 GC。
    """
    # 1) 构造含 tRNS 透明背景色的 RGB PNG (1600x900, >= 120 KiB)
    width, height = 1600, 900
    buf = bytearray(os.urandom(width * height * 3))
    # 左上角 80x80 区域填纯品红 (255, 0, 255) 作为 tRNS 透明键，其余像素避开该色值
    for y in range(height):
        for x in range(width):
            off = (y * width + x) * 3
            if x < 80 and y < 80:
                buf[off : off + 3] = b"\xff\x00\xff"
            else:
                if buf[off] == 255 and buf[off + 1] == 0 and buf[off + 2] == 255:
                    buf[off + 1] = 1
    trns_img = Image.frombytes("RGB", (width, height), bytes(buf))
    trns_out = io.BytesIO()
    trns_img.save(trns_out, format="PNG", compress_level=1, transparency=(255, 0, 255))
    trns_png = trns_out.getvalue()
    assert len(trns_png) >= md.MIN_DERIVATIVE_SOURCE_BYTES

    url_trns = "https://cdn.example.com/trns.png"
    app_module, sink, _ = _setup_app(
        monkeypatch,
        tmp_path,
        payload_map={url_trns: (trns_png, "image/png")},
    )
    bucket = FakeBucket()
    remote = ObjectStorage(
        sink.engine,
        tmp_path / "media-oss",
        "media",
        replace(oss_config(), media_cache_max_mb=0, cache_min_age_seconds=0),
        bucket_factory=lambda _: bucket,
    )
    store = MediaStore(
        sink.engine,
        remote.root,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=trns_png, headers={"content-type": "image/png"})
            if str(req.url) == url_trns
            else httpx.Response(404)
        ),
        object_storage=remote,
        derived_min_free_bytes=0,
    )
    monkeypatch.setattr(app_module, "media_store", store)

    with TestClient(app_module.app) as client:
        _login(client)
        # P3-1: 衍生路径未命中源站 404 时，302 回退响应头精确为 private, no-store
        miss = client.get(
            "/api/media/derived/reader-v1",
            params={"url": "https://cdn.example.com/missing.png"},
            follow_redirects=False,
        )
        assert miss.status_code == 302
        assert miss.headers["cache-control"] == "private, no-store"

        # P2-1 + P2-6: 专用衍生路径冷请求回原图 private, no-store -> 后台转码保留 RGB tRNS alpha=0
        cold = client.get("/api/media/derived/reader-v1", params={"url": url_trns})
        assert cold.status_code == 200
        assert cold.headers["cache-control"] == "private, no-store"
        assert md.wait_for_derivative_worker(timeout=5.0)

        # P2-3: 淘汰本地原图并把 OSS 设为不可用——本地已有 WebP 仍直接 200 响应，零 OSS 依赖
        assert remote.evict_cache()["evicted_files"] == 1
        bucket.unavailable = True
        warm = client.get("/api/media/derived/reader-v1", params={"url": url_trns})
        assert warm.status_code == 200
        assert warm.headers["content-type"].startswith("image/webp")
        assert warm.headers["cache-control"] == "public, max-age=31536000, immutable"
        with Image.open(io.BytesIO(warm.content)) as webp_out:
            rgba = webp_out.convert("RGBA")
            assert rgba.size == (1280, 720)
            assert rgba.getpixel((10, 10))[3] == 0
            assert rgba.getpixel((400, 400))[3] == 255
        bucket.unavailable = False

    # P2-5: 单个新产物超出总配额时保留已有缓存，不清空 w_trns
    trns_hash = hashlib.sha256(trns_png).hexdigest()
    w_trns = md.webp_path_for(store, trns_hash)
    assert w_trns.is_file()
    store.derived_quota_bytes = 64  # 小于任何真实 WebP
    other_png = _make_large_png(1500, 1000)
    other_hash = hashlib.sha256(other_png).hexdigest()
    other_raw = store.root / other_hash[:2] / f"{other_hash}.png"
    other_raw.parent.mkdir(parents=True, exist_ok=True)
    other_raw.write_bytes(other_png)
    other_rec = MediaAssetRecord(
        url_hash="b" * 64,
        url="https://cdn.example.com/over-quota.png",
        content_hash=other_hash,
        ext=".png",
        mime="image/png",
        size_bytes=len(other_png),
        status="cached",
        created_at=_now_iso(),
        updated_at=_now_iso(),
    )
    assert md.build_reader_v1_sync(store, other_rec) == "skipped_over_quota"
    assert w_trns.is_file()
    assert not md.webp_path_for(store, other_hash).exists()
    store.derived_quota_bytes = md.DEFAULT_DERIVED_QUOTA_BYTES

    # P2-8: 临时读盘 OSError 不得写入 .passthrough，恢复后可成功构建
    orig_read_bytes = md.Path.read_bytes

    def _flaky_read_bytes(self):
        if self == other_raw:
            raise OSError("simulated transient disk EIO")
        return orig_read_bytes(self)

    monkeypatch.setattr(md.Path, "read_bytes", _flaky_read_bytes)
    assert md.build_reader_v1_sync(store, other_rec) == "skipped_io_error"
    assert not md.passthrough_path_for(store, other_hash).exists()
    monkeypatch.setattr(md.Path, "read_bytes", orig_read_bytes)

    # P2-5 (写后余盘不足 Codex 二次复检 P3): 固定 min_free <= free < min_free + len(encoded)，验证编码执行后发布前拦截且零落盘
    from collections import namedtuple
    FakeUsage = namedtuple("FakeUsage", ["total", "used", "free"])
    encoded_calls = 0
    orig_transcode = md._transcode_bytes_to_reader_webp

    def _counting_transcode(raw_bytes):
        nonlocal encoded_calls
        encoded_calls += 1
        return orig_transcode(raw_bytes)

    orig_disk_usage = md.shutil.disk_usage
    monkeypatch.setattr(md, "_transcode_bytes_to_reader_webp", _counting_transcode)
    store.derived_min_free_bytes = 100_000_000
    monkeypatch.setattr(md.shutil, "disk_usage", lambda _p: FakeUsage(200_000_000, 99_999_990, 100_000_010))
    assert md.build_reader_v1_sync(store, other_rec) == "skipped_low_disk"
    assert encoded_calls == 1
    assert not md.webp_path_for(store, other_hash).exists()
    assert not md.passthrough_path_for(store, other_hash).exists()
    monkeypatch.setattr(md, "_transcode_bytes_to_reader_webp", orig_transcode)
    monkeypatch.setattr(md.shutil, "disk_usage", orig_disk_usage)
    store.derived_min_free_bytes = 0

    assert md.build_reader_v1_sync(store, other_rec) == "created"
    w_other = md.webp_path_for(store, other_hash)
    assert w_other.is_file()

    # P2-4 + P2-9 (获取阶段与发送分块阶段取消响应均不得泄漏读取租约，且延迟补删照常完成)
    import asyncio
    import anyio

    async def _cancel_before_start():
        resp = md.DerivedFileResponse(
            w_other,
            store_root=store.root,
            content_hash=other_hash,
            missing_response=lambda: None,
            media_type="image/webp",
        )
        task = asyncio.create_task(
            resp(
                {"type": "http", "method": "GET", "path": "/api/media/derived/reader-v1", "headers": [], "extensions": {}},
                lambda: asyncio.sleep(10),
                lambda _msg: asyncio.sleep(10),
            )
        )
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def _cancel_on_first_await():
        resp = md.DerivedFileResponse(
            w_other,
            store_root=store.root,
            content_hash=other_hash,
            missing_response=lambda: None,
            media_type="image/webp",
        )
        saw_lease = False

        async def _send_cancel(message):
            nonlocal saw_lease
            if message["type"] == "http.response.start":
                saw_lease = md._read_registry.is_reading(store.root, other_hash)
                raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await resp(
                {"type": "http", "method": "GET", "path": "/api/media/derived/reader-v1", "headers": [], "extensions": {}},
                lambda: asyncio.sleep(10),
                _send_cancel,
            )
        assert saw_lease is True

    async def _cancel_at_increment():
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        orig_acquire = md._read_registry.acquire_if_exists

        def _cancelling_acquire(*args):
            ok = orig_acquire(*args)
            assert ok is True
            loop.call_soon_threadsafe(task.cancel)
            return ok

        monkeypatch.setattr(md._read_registry, "acquire_if_exists", _cancelling_acquire)
        try:
            resp = md.DerivedFileResponse(
                w_other,
                store_root=store.root,
                content_hash=other_hash,
                missing_response=lambda: None,
                media_type="image/webp",
            )
            with pytest.raises(asyncio.CancelledError):
                await resp(
                    {"type": "http", "method": "GET", "path": "/api/media/derived/reader-v1", "headers": [], "extensions": {}},
                    lambda: asyncio.sleep(10),
                    lambda _msg: asyncio.sleep(0),
                )
        finally:
            monkeypatch.setattr(md._read_registry, "acquire_if_exists", orig_acquire)

    asyncio.run(_cancel_before_start())
    assert md._read_registry.is_reading(store.root, other_hash) is False
    asyncio.run(_cancel_on_first_await())
    assert md._read_registry.is_reading(store.root, other_hash) is False
    asyncio.run(_cancel_at_increment())
    assert md._read_registry.is_reading(store.root, other_hash) is False
    assert w_other.is_file()

    async def _cancel_mid_stream():
        resp = md.DerivedFileResponse(
            w_other,
            store_root=store.root,
            content_hash=other_hash,
            missing_response=lambda: None,
            media_type="image/webp",
        )
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/media/derived/reader-v1",
            "headers": [],
            "extensions": {},
        }
        with anyio.CancelScope() as cscope:
            async def _receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(message):
                if message["type"] == "http.response.body":
                    # 发送首个分块时模拟在途 GC 并发到达，随即取消响应协程
                    assert md._read_registry.is_reading(store.root, other_hash) is True
                    md.cleanup_derived_for_hash(store, other_hash)
                    assert w_other.is_file()
                    cscope.cancel()
                    await anyio.sleep(0)

            await resp(scope, _receive, _send)

    anyio.run(_cancel_mid_stream)
    assert md._read_registry.is_reading(store.root, other_hash) is False
    assert not w_other.exists()

    # P2-6 (复检 16-bit 灰度 tRNS PNG): 保持直通原图不丢失 16-bit 精确透明键 (1024)
    arr16 = bytearray(os.urandom(400 * 400 * 2))
    for idx in range(0, len(arr16), 2):
        px = idx // 2
        x, y = px % 400, px // 400
        if x < 60 and y < 60:
            arr16[idx : idx + 2] = (1024).to_bytes(2, "little")
        elif int.from_bytes(arr16[idx : idx + 2], "little") == 1024:
            arr16[idx : idx + 2] = (1025).to_bytes(2, "little")
    img16 = Image.frombytes("I;16", (400, 400), bytes(arr16))
    out16 = io.BytesIO()
    img16.save(out16, format="PNG", compress_level=0, transparency=1024)
    png16 = out16.getvalue()
    assert len(png16) >= md.MIN_DERIVATIVE_SOURCE_BYTES
    hash16 = hashlib.sha256(png16).hexdigest()
    raw16_path = store.root / hash16[:2] / f"{hash16}.png"
    raw16_path.parent.mkdir(parents=True, exist_ok=True)
    raw16_path.write_bytes(png16)
    rec16 = MediaAssetRecord(
        url_hash="c" * 64,
        url="https://cdn.example.com/gray16-trns.png",
        content_hash=hash16,
        ext=".png",
        mime="image/png",
        size_bytes=len(png16),
        status="cached",
        created_at=_now_iso(),
        updated_at=_now_iso(),
    )
    assert md.build_reader_v1_sync(store, rec16) == "passthrough"
    assert md.passthrough_path_for(store, hash16).is_file()

    # P2-9 (GC unlink PermissionError 异常隔离): 单个衍生文件 unlink 报错不得中断后续孤儿原图回收
    gc_sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'gc_err.db'}")
    gc_store = MediaStore(gc_sink.engine, tmp_path / "gc-media", derived_min_free_bytes=0)
    raw_a = b"a" * 1024
    raw_b = b"b" * 1024
    ha = hashlib.sha256(raw_a).hexdigest()
    hb = hashlib.sha256(raw_b).hexdigest()
    pa = gc_store.root / ha[:2] / f"{ha}.png"
    pb = gc_store.root / hb[:2] / f"{hb}.png"
    pa.parent.mkdir(parents=True, exist_ok=True)
    pb.parent.mkdir(parents=True, exist_ok=True)
    pa.write_bytes(raw_a)
    pb.write_bytes(raw_b)
    wa = md.webp_path_for(gc_store, ha)
    wa.parent.mkdir(parents=True, exist_ok=True)
    wa.write_bytes(b"derived")
    with Session(gc_sink.engine) as session:
        for idx, (uh, ch, u) in enumerate([
            ("1" * 64, ha, "https://cdn.example.com/gc-a.png"),
            ("2" * 64, hb, "https://cdn.example.com/gc-b.png"),
        ]):
            session.add(
                MediaAssetRecord(
                    url_hash=uh,
                    url=u,
                    content_hash=ch,
                    ext=".png",
                    mime="image/png",
                    size_bytes=1024,
                    status="cached",
                    sync_authority_id="upstream-node",
                    created_at=_now_iso(-40),
                    updated_at=_now_iso(-40),
                )
            )
        session.commit()

    orig_unlink = md.Path.unlink

    def _perm_err_unlink(self, *args, **kwargs):
        if self == wa:
            raise PermissionError("simulated derived unlink EACCES")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(md.Path, "unlink", _perm_err_unlink)
    gc_out = gc_store.gc_remote_unreferenced(grace_days=7)
    monkeypatch.setattr(md.Path, "unlink", orig_unlink)
    assert gc_out["files_deleted"] == 2
    assert not pa.exists() and not pb.exists()


def test_codex_p2_in_memory_sqlite_sink_works_across_threadpool_routes(monkeypatch):
    """Codex P2-10：使用 DatabaseStorage('sqlite:///:memory:') monkeypatch deps.get_db_sink() 时，跨线程池详情与分析端点正常访问同一内存库。"""
    import api.app as app_module
    from api.routers import articles as articles_router

    mem_sink = DatabaseStorage(db_url="sqlite:///:memory:")
    monkeypatch.setattr(app_module, "db_sink", mem_sink)
    monkeypatch.setattr(articles_router.deps, "get_db_sink", lambda: mem_sink)
    monkeypatch.setattr(
        app_module,
        "settings",
        replace(app_module.settings, runtime=RuntimeConfig(role="all")),
    )
    seed_default_accounts(mem_sink.engine)
    now = _now_iso()
    with Session(mem_sink.engine) as session:
        session.add(
            ArticleRecord(
                id="mem-art-1",
                title="内存库跨线程测试",
                content="正文内容",
                content_type="rss_article",
                source_id="qbitai",
                source_url="https://example.com/mem-1",
                publish_date=now,
                fetched_date=now,
                has_content=True,
            )
        )
        session.commit()

    with TestClient(app_module.app) as client:
        _login(client, "admin", "admin")
        r_detail = client.get("/api/articles/mem-art-1")
        assert r_detail.status_code == 200
        assert r_detail.json()["title"] == "内存库跨线程测试"

        r_analysis = client.get("/api/articles/mem-art-1/analysis")
        assert r_analysis.status_code == 200
        assert r_analysis.json()["article_id"] == "mem-art-1"

        # 并发 Session 事务隔离（Codex 复检 P2-10）：写会话 flush() 未提交期间，跨线程池详情读取不得脏读，且读会话关闭不得回滚写方待提交数据
        write_session = Session(mem_sink.engine)
        try:
            write_session.add(
                ArticleRecord(
                    id="mem-art-uncommitted",
                    title="待提交文章",
                    content="正文",
                    content_type="rss_article",
                    source_id="qbitai",
                    source_url="https://example.com/mem-2",
                    publish_date=now,
                    fetched_date=now,
                    has_content=True,
                )
            )
            write_session.flush()
            assert client.get("/api/articles/mem-art-uncommitted").status_code == 404
            write_session.commit()
        finally:
            write_session.close()

        after_commit = client.get("/api/articles/mem-art-uncommitted")
        assert after_commit.status_code == 200
        assert after_commit.json()["title"] == "待提交文章"

    # Windows 句柄清理（Codex 二次复检 P2-2）：引擎析构调用 rmtree 前，池内空闲 sqlite3.Connection 必须已显式关闭
    import gc
    import sqlite3
    import storage.impl.db_storage as db_storage_mod

    tmp_sink = DatabaseStorage(db_url="sqlite:///:memory:")
    pooled_raw = tmp_sink.engine.raw_connection()
    driver_conn = pooled_raw.driver_connection
    pooled_raw.close()  # 归还至 QueuePool 空闲池（底层 sqlite3.Connection 仍处于打开状态）
    assert driver_conn.execute("SELECT 1").fetchone() == (1,)

    closed_before_rmtree = False
    orig_rmtree = db_storage_mod.shutil.rmtree

    def _checked_rmtree(target_dir, *args, **kwargs):
        nonlocal closed_before_rmtree
        if "dorami-memdb-" in str(target_dir):
            with pytest.raises(sqlite3.ProgrammingError):
                driver_conn.execute("SELECT 1")
            closed_before_rmtree = True
        return orig_rmtree(target_dir, *args, **kwargs)

    monkeypatch.setattr(db_storage_mod.shutil, "rmtree", _checked_rmtree)
    del pooled_raw
    del tmp_sink
    gc.collect()
    assert closed_before_rmtree is True


