import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_ROOT = path.resolve(__dirname, '..');

test('Wave P2: readerMediaProxyUrl 走回滚安全的独立 /media/derived/reader-v1 路径，bumpAuthGeneration 原子清空能力集，灯箱渐进升级原图', async () => {
  const server = await createServer({
    root: FRONTEND_ROOT,
    logLevel: 'error',
    server: { middlewareMode: true, hmr: false },
    appType: 'custom',
  });
  try {
    const api = await server.ssrLoadModule('/src/api.js');
    const { default: ReaderMarkdownView } = await server.ssrLoadModule('/src/components/ReaderMarkdownView.jsx');
    const sampleUrl = 'https://cdn.example.com/diagram.png';

    // 默认未协商前：走普通原图代理（防混版本污染 1 年 immutable 缓存）
    api.setSupportedMediaVariants([]);
    assert.equal(api.hasMediaVariant('reader-v1'), false);
    assert.equal(api.readerMediaProxyUrl(sampleUrl), '/api/media/proxy?url=https%3A%2F%2Fcdn.example.com%2Fdiagram.png');

    const htmlBefore = renderToStaticMarkup(
      React.createElement(ReaderMarkdownView, null, `![示意图](${sampleUrl})`),
    );
    assert.ok(htmlBefore.includes('src="/api/media/proxy?url=https%3A%2F%2Fcdn.example.com%2Fdiagram.png"'));
    assert.ok(!htmlBefore.includes('/media/derived/'));

    // runtime 宣告支持 reader-v1 后：走独立衍生路径 /api/media/derived/reader-v1（后端回滚时旧版回 404 触发回退原图代理）
    api.setSupportedMediaVariants(['reader-v1']);
    assert.equal(api.hasMediaVariant('reader-v1'), true);
    assert.equal(api.mediaProxyUrl(sampleUrl), '/api/media/proxy?url=https%3A%2F%2Fcdn.example.com%2Fdiagram.png');
    assert.equal(
      api.readerMediaProxyUrl(sampleUrl),
      '/api/media/derived/reader-v1?url=https%3A%2F%2Fcdn.example.com%2Fdiagram.png',
    );

    const htmlAfter = renderToStaticMarkup(
      React.createElement(ReaderMarkdownView, null, `![示意图](${sampleUrl})`),
    );
    assert.ok(
      htmlAfter.includes('src="/api/media/derived/reader-v1?url=https%3A%2F%2Fcdn.example.com%2Fdiagram.png"'),
    );

    // 显式注入自定义 resolveImageSrc（如公开分享页）时原样尊重调用方令牌代理
    const customHtml = renderToStaticMarkup(
      React.createElement(
        ReaderMarkdownView,
        { resolveImageSrc: (u) => `/api/public/share/tok/media?url=${encodeURIComponent(u)}` },
        `![分享图](${sampleUrl})`,
      ),
    );
    assert.ok(customHtml.includes('src="/api/public/share/tok/media?url=https%3A%2F%2Fcdn.example.com%2Fdiagram.png"'));

    // Codex P2-2：推进认证代次（如游客静默续期 / 登录切换 / 登出）必须原子清空旧会话媒体能力
    api.bumpAuthGeneration();
    assert.equal(api.hasMediaVariant('reader-v1'), false);
    assert.equal(api.readerMediaProxyUrl(sampleUrl), '/api/media/proxy?url=https%3A%2F%2Fcdn.example.com%2Fdiagram.png');
  } finally {
    await server.close();
  }
});

test('Wave P2 (Codex P2-2 / P2-7): App 续期代次自愈重试与 ReaderMarkdownView 灯箱原图升级守卫', () => {
  const appSrc = fs.readFileSync(path.join(FRONTEND_ROOT, 'src/App.jsx'), 'utf8');
  assert.match(appSrc, /runtimeGen === authGeneration\(\)/, '自愈重试须校验 runtimeGen 与当前 authGeneration 同步');
  assert.match(appSrc, /startGuestSession\('return'\);[\s\S]*?bumpAuthGeneration\(\);[\s\S]*?setRuntimeGen\(-1\);/);

  const mdSrc = fs.readFileSync(path.join(FRONTEND_ROOT, 'src/components/ReaderMarkdownView.jsx'), 'utf8');
  assert.match(
    mdSrc,
    /openLightbox\?\.\(src,\s*alt \|\| '',\s*e\.currentTarget,\s*src === props\.src \? props\.src : rawProxySrc\)/,
    '点击放大须将原图代理传入灯箱',
  );
  assert.match(mdSrc, /const displaySrc = loadedFullSrc && loadedFullSrc === fullSrc \? loadedFullSrc : src;/);
});
