import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import React, { Component, Suspense } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';
import {
  createDualLazyLoader,
  historyMatchesToday,
  resetAllDualLazyLoaders,
} from '../src/utils/readerTrimHelpers.js';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..');
const read = (rel) => readFileSync(path.join(root, 'src', rel), 'utf8');

test('Wave P1 (含 Codex 复检 P3-1): 正文 Markdown 首图 eager、后续图 lazy;AST 识别快捷引用并排除缩进/围栏代码块', async () => {
  const server = await createServer({
    root,
    configFile: path.join(root, 'vite.config.js'),
    server: { middlewareMode: true },
    appType: 'custom',
    logLevel: 'silent',
  });
  try {
    const { default: ReaderMarkdownView } = await server.ssrLoadModule('/src/components/ReaderMarkdownView.jsx');
    const md = '![hero](https://example.com/1.png)\n\n正文段落\n\n![fig2](https://example.com/2.png)\n\n![fig3](https://example.com/3.png)';
    const html = renderToStaticMarkup(
      React.createElement(ReaderMarkdownView, {
        sourceUrl: 'https://example.com/post',
        resolveImageSrc: (u) => u,
      }, md),
    );
    const loadings = [...html.matchAll(/<img\b[^>]*?\bloading="([^"]+)"/g)].map((m) => m[1]);
    assert.deepEqual(loadings, ['eager', 'lazy', 'lazy']);

    const nonFirstBlockHtml = renderToStaticMarkup(
      React.createElement(ReaderMarkdownView, {
        sourceUrl: 'https://example.com/post',
        resolveImageSrc: (u) => u,
        eagerFirstImage: false,
      }, '![later](https://example.com/later.png)'),
    );
    const nonFirstLoadings = [...nonFirstBlockHtml.matchAll(/<img\b[^>]*?\bloading="([^"]+)"/g)].map((m) => m[1]);
    assert.deepEqual(nonFirstLoadings, ['lazy']);

    // 真实 Markdown→HAST 检测器:围栏代码、行内代码、四空格缩进代码、未定义快捷引用均为 false;有效快捷引用与直链图片为 true
    const detect = ReaderMarkdownView.hasRenderedImage;
    assert.equal(typeof detect, 'function');
    assert.equal(detect('```md\n![demo](https://example.com/demo.jpg)\n```'), false);
    assert.equal(detect('    ![demo](https://example.com/demo.jpg)'), false);
    assert.equal(detect('行内 `![demo](https://example.com/demo.jpg)` 示例'), false);
    assert.equal(detect('未定义引用 ![cover] 纯文本'), false);
    assert.equal(detect('快捷引用 ![cover]\n\n[cover]: https://example.com/cover.png'), true);
    assert.equal(detect('普通配图 ![diagram](https://example.com/diagram.png)'), true);
  } finally {
    await server.close();
  }
});

test('Wave P1 (Codex 复检 P1-1 / P1-2): readError 跨 React 19 双遍重放保持幂等不偷跑第二次 load,仅显式重置后重试', async () => {
  let desktopCalls = 0;
  const neverResolves = new Promise(() => {});
  const loader = createDualLazyLoader({
    desktop: () => {
      desktopCalls += 1;
      if (desktopCalls === 1) return Promise.reject(new Error('chunk_404'));
      if (desktopCalls === 2) return neverResolves;
      return Promise.resolve({ default: function DesktopStub() { return 'ok'; } });
    },
    mobile: () => Promise.reject(new Error('mobile_offline')),
  });
  try {
    await assert.rejects(() => loader.load(false), /chunk_404/);
    // 模拟 React 19 并发渲染抛错 + 同步错误边界恢复重放两次读取:均返回同一个错误,绝不清空触发第二次 pending load
    assert.equal(loader.readError('desktop')?.message, 'chunk_404');
    assert.equal(loader.readError('desktop')?.message, 'chunk_404');
    assert.equal(desktopCalls, 1);

    // 仅当用户点 TabErrorBoundary 重试(resetAllDualLazyLoaders)或 Settings 关闭/重开(clearAllFailures)后才清除
    resetAllDualLazyLoaders();
    assert.equal(loader.readError('desktop'), null);

    // 模拟第 3 次恢复成功(先跳过第 2 次 pending 构造新的可恢复 loader 验证完整闭环)
    let retryCalls = 0;
    const retryLoader = createDualLazyLoader({
      desktop: () => {
        retryCalls += 1;
        if (retryCalls === 1) return Promise.reject(new Error('first_fail'));
        return Promise.resolve({ default: function Recovered() { return null; } });
      },
      mobile: () => Promise.resolve({ default: function Mob() { return null; } }),
    });
    try {
      await assert.rejects(() => retryLoader.load(false), /first_fail/);
      assert.equal(retryLoader.readError('desktop')?.message, 'first_fail');
      assert.equal(retryLoader.readError('desktop')?.message, 'first_fail');
      resetAllDualLazyLoaders();
      const Comp = await retryLoader.load(false);
      assert.equal(typeof Comp, 'function');
      assert.equal(retryCalls, 2);
    } finally {
      retryLoader.dispose();
    }
  } finally {
    loader.dispose();
  }
});

test('Wave P1 (Codex P2-2): historyMatchesToday 兼容同日多条 failed 修订与被新 ready 取代的旧版检测', () => {
  const day = '2026-12-09';
  const twoFailed = [
    { report_date: day, revision: 2, status: 'failed' },
    { report_date: day, revision: 1, status: 'failed' },
    { report_date: '2026-12-08', revision: 1, status: 'ready' },
  ];
  assert.equal(historyMatchesToday(twoFailed, { status: 'failed', edition: { report_date: day, revision: 2, status: 'failed' } }), true);
  assert.equal(historyMatchesToday(twoFailed, { status: 'ready', edition: { report_date: day, revision: 3, status: 'ready' } }), false);
  const staleReady = [
    { report_date: day, revision: 2, status: 'ready' },
    { report_date: day, revision: 1, status: 'ready' },
  ];
  assert.equal(historyMatchesToday(staleReady, { status: 'ready', edition: { report_date: day, revision: 2, status: 'ready' } }), false);
  const failedThenReady = [
    { report_date: day, revision: 2, status: 'ready' },
    { report_date: day, revision: 1, status: 'failed' },
  ];
  assert.equal(historyMatchesToday(failedThenReady, { status: 'ready', edition: { report_date: day, revision: 2, status: 'ready' } }), true);
});

test('Wave P1: 阅读器移除挂载 +5s 无条件预取,改为意图驱动预热、共享在途详情、恒定 briefPlace 引用与错误边界保护', () => {
  void Component;
  void Suspense;
  const ws = read('components/ReaderWorkspace.jsx');
  assert.doesNotMatch(ws, /prefetchReaderMarkdownWhenIdle/);
  assert.match(ws, /if \(initialArticleId\) loadReaderMarkdownView\(\)/);
  assert.match(ws, /defaultShellLoader\.readError\(targetKey\)/);
  assert.match(ws, /isSwapping: \(briefMobile\) => pageRef\.current === 'brief'/);
  // briefPlace 的依赖项 canRecordScroll 为空依赖 useCallback(..., []),不随 targetMobile 翻转重建引用(Codex 复检 P2-4)
  assert.match(ws, /const canRecordScroll = useCallback\(\(\) => \{[\s\S]*?\}, \[\]\);/);

  const boundary = read('components/TabErrorBoundary.jsx');
  assert.match(boundary, /resetAllDualLazyLoaders\(\);/);

  const state = read('hooks/useReaderState.js');
  assert.match(state, /if \(!discover \|\| collectionsLoadedKeyRef\.current === sessionKey\) return undefined;/);
  assert.match(state, /ctx\.selectArticle\(article, \{ freshDetail: true \}\)/);
  assert.match(state, /if \(freshDetail\) \{/);
  assert.match(state, /const fetchArticleShared = useCallback\(\(id\) => \{/);
  const selectFn = state.slice(state.indexOf('const selectArticle = useCallback'), state.indexOf('const handleSummarize = useCallback'));
  assert.match(selectFn, /cancelPrefetch\(\);/);
  assert.match(selectFn, /fetchArticleShared\(id\)/);

  const brief = read('components/PersonalBriefPage.jsx');
  assert.match(brief, /if \(historyInFlightRef\.current\)/);
  assert.match(brief, /!historyMatchesToday\(historyItemsRef\.current, data\)/);
  assert.match(brief, /if \(histOpen && \(historyFailedRef\.current \|\| historyItemsRef\.current === null\)\)/);
  assert.match(brief, /placeKeeper\.isSwapping\(mobile\)/);

  const aiPanel = read('components/ReaderAiPanel.jsx');
  assert.match(aiPanel, /Promise\.all\(\[\s*askReaderAi\([\s\S]*?loadReaderMarkdownView\(\)\.catch\(\(\) => null\)/);

  const app = read('App.jsx');
  assert.match(app, /desktop: \(\) => import\('\.\/components\/SettingsModal'\)/);
  assert.match(app, /settingsLoader\.readError\(key\)/);
  assert.match(app, /settingsLoader\.clearAllFailures\(\)/);
  assert.match(app, /<SettingsErrorBoundary/);
  assert.match(app, /\{\(settingsEverOpened \|\| settingsOpen\) && \(/);
  const loadFn = app.slice(app.indexOf('const loadRuntimeAndFetchers'), app.indexOf('}, [showToast]);'));
  assert.ok(loadFn.indexOf('setRuntimeLoaded(true)') < loadFn.indexOf('fetchFetchers()'));
});
