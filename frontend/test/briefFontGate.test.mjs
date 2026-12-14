import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import React, { StrictMode, act } from 'react';
import { createRoot } from 'react-dom/client';
import { createServer } from 'vite';
import {
  areBriefFontsReady,
  collectBriefFontRequests,
  collectStaticBriefFontRequests,
  degradedHeadlineTitleOf,
  editionFontKeyOf,
  emptyEditionTitleOf,
  groupBriefEdition,
  isCoveredByLatinSerif,
  LATIN_SERIF_FAMILY,
  projectReadyBriefEdition,
  resolveBriefPosterState,
  resolveBriefStaticTitle,
  SERIF_FAMILY,
  settleBriefFonts,
  warmBriefFonts,
} from '../src/utils/briefFontGate.js';

const read = (rel) => readFileSync(new URL(rel, import.meta.url), 'utf8');

function createMockFontSet({ families = [SERIF_FAMILY, LATIN_SERIF_FAMILY], initialReady = false, loadImpl = null } = {}) {
  let ready = initialReady;
  const loadCalls = [];
  const faces = families.map((family) => ({ family: `"${family}"` }));
  return {
    loadCalls,
    setReady(next) { ready = next; },
    [Symbol.iterator]() { return faces[Symbol.iterator](); },
    check(descriptor, text) {
      // 模拟 W3C 规范:未注册字体族在真实浏览器里 check() 也返 true
      const registered = families.some((f) => descriptor.includes(`"${f}"`));
      if (!registered) return true;
      return typeof ready === 'function' ? ready(descriptor, text) : Boolean(ready);
    },
    load(descriptor, text) {
      loadCalls.push({ descriptor, text });
      if (loadImpl) return loadImpl(descriptor, text, (val) => { ready = val; });
      ready = true;
      return Promise.resolve(faces);
    },
  };
}

function parseCssSlices(cssText) {
  const slices = [];
  for (const match of cssText.matchAll(/@font-face\{([^}]*)\}/g)) {
    const body = match[1];
    const url = /url\("([^"]+)"\)/.exec(body)?.[1] || '';
    const rangeText = /unicode-range:([^;]+)/.exec(body)?.[1] || '';
    const intervals = [];
    for (const raw of rangeText.split(',')) {
      const part = raw.trim().toUpperCase().replace(/^U\+/, '');
      if (!part) continue;
      if (part.includes('-')) {
        const [s, e] = part.split('-', 2).map((h) => Number.parseInt(h, 16));
        intervals.push([s, e]);
      } else {
        const cp = Number.parseInt(part, 16);
        intervals.push([cp, cp]);
      }
    }
    slices.push({ url, intervals });
  }
  return slices;
}

function matchingSliceUrls(slices, text) {
  const hits = new Set();
  for (const ch of text) {
    const cp = ch.codePointAt(0);
    for (const slice of slices) {
      if (slice.intervals.some(([s, e]) => cp >= s && cp <= e)) {
        hits.add(slice.url);
      }
    }
  }
  return [...hits].sort();
}

test('collectBriefFontRequests:按桌面/移动与中文偏好精确提取衬线字符集,跨族溢出字符与全角空格零漏片(F4)', () => {
  const edition = {
    id: 42,
    report_date: '2026-12-14',
    revision: 2,
    status: 'ready',
    items: [
      {
        section: '重大事件',
        selection_lane: 'breaking',
        quality_score: 9.2,
        snapshot: {
          title: 'Việt Nam AI Research Hub（内）',
          title_zh: '控制室：本期\u3000早报\t🚀',
        },
      },
      {
        section: '模型发布',
        selection_lane: 'quality',
        quality_score: 8.1,
        snapshot: {
          title: 'LongCat-2.5 ships with 1M context',
          title_zh: '美团开源 LongCat-2.5',
        },
      },
    ],
  };

  // F4:越南语 ệ(U+1EC7)不在 Dorami Latin Serif 的实际 cmap 中,正体与斜体都必须溢出回补到 Dorami Serif(098 分片);
  // 全角空格 U+3000(093 分片)与 ASCII 空格 U+0020 保留,制表符 \t 等控制字符剔除
  assert.equal(isCoveredByLatinSerif('ệ'.codePointAt(0)), false);
  assert.equal(isCoveredByLatinSerif(' '.codePointAt(0)), true);
  assert.equal(isCoveredByLatinSerif('\u00A0'.codePointAt(0)), true);
  assert.equal(isCoveredByLatinSerif('\u3000'.codePointAt(0)), false);

  const desktopZh = collectBriefFontRequests(edition, { preferChinese: true, mobile: false });
  assert.equal(desktopZh.length, 2);
  const serifReq = desktopZh.find((r) => r.family === SERIF_FAMILY);
  const italicReq = desktopZh.find((r) => r.descriptor.startsWith('italic 400'));
  assert.ok(serifReq && italicReq);
  assert.ok(serifReq.text.includes('早') && serifReq.text.includes('控') && serifReq.text.includes('9') && serifReq.text.includes('2'));
  assert.ok(serifReq.text.includes('\u3000') && !serifReq.text.includes('\t'), '保留参与排版的全角空格 U+3000(093 分片),过滤控制字符');
  assert.ok(serifReq.text.includes('ệ') && serifReq.text.includes('内') && serifReq.text.includes('（'), '斜体原题中缺失的 ệ 与汉字全角标点回补进思源宋体');
  assert.ok(serifReq.text.includes('模') && !serifReq.text.includes('重'), '头条被抽出后空板块名不重复请求');
  assert.ok(italicReq.text.includes('V') && italicReq.text.includes(' ') && italicReq.text.includes('M') && !italicReq.text.includes('ệ') && !italicReq.text.includes('内'));

  // 移动档:只保留头条原题,板块卡片不渲染 .bp-item-orig
  const mobileZh = collectBriefFontRequests(edition, { preferChinese: true, mobile: true });
  const mobileItalic = mobileZh.find((r) => r.descriptor.startsWith('italic 400'));
  assert.ok(mobileItalic);
  assert.ok(mobileItalic.text.includes('V') && !mobileItalic.text.includes('M'));

  // 关闭优先中文:英文原题升为主标题(lang="en" 走正体 600 西文衬线),其中的 ệ 同样必须溢出回补进思源宋体
  const desktopOrig = collectBriefFontRequests(edition, { preferChinese: false, mobile: false });
  const origRoman = desktopOrig.find((r) => r.family === LATIN_SERIF_FAMILY && r.descriptor.startsWith('600 '));
  const origSerif = desktopOrig.find((r) => r.family === SERIF_FAMILY);
  assert.ok(origRoman && origSerif);
  assert.ok(origRoman.text.includes('V') && origRoman.text.includes(' ') && !origRoman.text.includes('ệ'));
  assert.ok(origSerif.text.includes('ệ'));
  assert.ok(!desktopOrig.some((r) => r.descriptor.startsWith('italic 400')));
});

test('F1:同版删项保持相同锁键不翻转;同版锁思源宋体期间补入未就绪 title_zh 时暂扣译题直至分片就绪', async () => {
  const baseEdition = {
    id: 108,
    report_date: '2026-12-14',
    revision: 1,
    status: 'ready',
    items: [
      {
        id: 1,
        article_id: 501,
        position: 1,
        section: '重大事件',
        selection_lane: 'breaking',
        quality_score: 9.1,
        snapshot: { title: 'Frontier model launch', title_zh: null },
      },
      {
        id: 2,
        article_id: 502,
        position: 2,
        section: '模型发布',
        selection_lane: 'quality',
        quality_score: 8.4,
        snapshot: { title: 'Inference kernel release', title_zh: null },
      },
    ],
  };

  // 同版因来源可见性变化少了一条:editionFontKeyOf 不变,已锁回退的页面不会解除回退锁
  const trimmedEdition = { ...baseEdition, items: [baseEdition.items[0]] };
  assert.equal(
    editionFontKeyOf(baseEdition, { preferChinese: true, mobile: false }),
    editionFontKeyOf(trimmedEdition, { preferChinese: true, mobile: false }),
  );

  // 同版已锁思源宋体(fallback=false),轮询同时补入两条 title_zh:
  // 第一条「前沿模型」分片已在内存就绪,第二条含生僻未载字符「推理内核」尚未就绪(或斜体原题首次出现尚未就绪)
  const loadedGlyphs = new Set([...'早报本期编排重大事件模型发布9.18.4Frontier model launchInference kernel release前沿模型']);
  let italicReady = true;
  const fontSet = createMockFontSet({
    initialReady: (descriptor, text) => {
      if (descriptor.startsWith('italic 400')) return italicReady;
      if (descriptor.includes(`"${SERIF_FAMILY}"`)) return [...text].every((ch) => loadedGlyphs.has(ch));
      return true;
    },
    loadImpl: (_descriptor, text) => {
      for (const ch of text) loadedGlyphs.add(ch);
      italicReady = true;
      return Promise.resolve([]);
    },
  });

  const backfilledEdition = {
    ...baseEdition,
    items: [
      { ...baseEdition.items[0], snapshot: { ...baseEdition.items[0].snapshot, title_zh: '前沿模型' } },
      { ...baseEdition.items[1], snapshot: { ...baseEdition.items[1].snapshot, title_zh: '推理内核' } },
    ],
  };
  assert.equal(
    editionFontKeyOf(baseEdition, { preferChinese: true, mobile: false }),
    editionFontKeyOf(backfilledEdition, { preferChinese: true, mobile: false }),
  );

  const held = projectReadyBriefEdition(baseEdition, backfilledEdition, {
    preferChinese: true,
    mobile: false,
    fontSet,
  });
  assert.equal(held.items[0].snapshot.title_zh, '前沿模型', '分片已就绪的译题立即放行');
  assert.equal(held.items[1].snapshot.title_zh, null, '分片未就绪的译题暂扣为原题,绝不裸触发 swap 换字');

  // 即使汉字已就绪但首次从英文主标题退为斜体副题时斜体字重尚未进内存,同样先暂扣
  italicReady = false;
  const heldForItalic = projectReadyBriefEdition(baseEdition, backfilledEdition, {
    preferChinese: true,
    mobile: false,
    fontSet,
  });
  assert.equal(heldForItalic.items[0].snapshot.title_zh, null);

  // 后台 warmBriefFonts 拉齐新分片后,projectReadyBriefEdition 原样放行完整译题版面
  const fullReqs = collectBriefFontRequests(backfilledEdition, { preferChinese: true, mobile: false });
  assert.equal(await warmBriefFonts(fullReqs, fontSet), true);
  const released = projectReadyBriefEdition(baseEdition, backfilledEdition, {
    preferChinese: true,
    mobile: false,
    fontSet,
  });
  assert.equal(released, backfilledEdition);
  assert.equal(released.items[1].snapshot.title_zh, '推理内核');

  // R2-F1b:手机端原头条被移除后,已有译题的板块条目升为新头条首次需要显示斜体原题(含西文扩展 Ā),
  // 若斜体分片尚未就绪,保留已就绪中文主标题并挂 hideOrig: true 暂隐斜体原题,待斜体分片就绪后放开
  const mobileBeforeDelete = {
    id: 201,
    report_date: '2026-12-14',
    revision: 1,
    status: 'ready',
    items: [
      {
        id: 10,
        section: '重大事件',
        selection_lane: 'breaking',
        quality_score: 9.5,
        snapshot: { title: 'Headline alpha', title_zh: '第一头条' },
      },
      {
        id: 20,
        section: '模型发布',
        selection_lane: 'quality',
        quality_score: 8.7,
        snapshot: { title: 'Āngström article', title_zh: '埃格斯特朗研究' },
      },
    ],
  };
  const mobileAfterDelete = {
    ...mobileBeforeDelete,
    items: [mobileBeforeDelete.items[1]],
  };
  let latinExtItalicReady = false;
  const mobileFontSet = createMockFontSet({
    initialReady: (descriptor, text) => {
      if (descriptor.startsWith('italic 400') && text.includes('Ā')) return latinExtItalicReady;
      return true;
    },
  });
  const mobileProjected = projectReadyBriefEdition(mobileBeforeDelete, mobileAfterDelete, {
    preferChinese: true,
    mobile: true,
    fontSet: mobileFontSet,
  });
  assert.equal(mobileProjected.items[0].snapshot.title_zh, '埃格斯特朗研究');
  assert.equal(mobileProjected.items[0].hideOrig, true, '斜体扩展分片未就绪前暂隐新头条斜体原题');

  latinExtItalicReady = true;
  const mobileReleased = projectReadyBriefEdition(mobileBeforeDelete, mobileAfterDelete, {
    preferChinese: true,
    mobile: true,
    fontSet: mobileFontSet,
  });
  assert.equal(Boolean(mobileReleased.items[0].hideOrig), false);
});

test('F5:错误态与空版/降级版与 JSX 共享精确单句文案,错误态不漏片、空版不多拉未显示分片', () => {
  const font600Slices = parseCssSlices(read('../public/fonts/dorami-serif-v1/dorami-serif-600.css'));

  // 1. 首次加载失败(edition 为 null 且 error 非空):优先级高于 !hasEdition,检查真实错误句而非「这一天没有早报」
  const errTitle = resolveBriefStaticTitle({
    loading: false,
    error: '加载今日早报失败，请重试',
    isToday: true,
    hasEdition: false,
  });
  assert.equal(errTitle, '加载今日早报失败，请重试');
  const errReqs = collectStaticBriefFontRequests(errTitle, { mobile: false, showCredits: false });
  const errUrls = matchingSliceUrls(font600Slices, errReqs[0].text);
  for (const needed of ['./dorami-serif-600-089.woff2', './dorami-serif-600-092.woff2', './dorami-serif-600-093.woff2']) {
    assert.ok(errUrls.includes(needed), `默认错误文案须覆盖分片 ${needed}`);
  }

  // 2. 登录用户今日零条目降级版:页面走 emptyEditionTitleOf 分支(不渲染降级头条与游客空态),不拉多余分片
  const emptyToday = {
    id: 7,
    report_date: '2026-12-14',
    revision: 1,
    status: 'degraded',
    degraded_reason: 'no_qualified_items',
    expected_source_ids: ['src_a'],
    items: [],
  };
  const emptyTitle = emptyEditionTitleOf({ interestOnly: false, isToday: true, guest: false });
  assert.equal(emptyTitle, '你的订阅源今天还没有可展示的更新');
  const emptyReqs = collectBriefFontRequests(emptyToday, { preferChinese: true, mobile: false, isToday: true, guest: false });
  assert.equal(emptyReqs.length, 1);
  const exactExpectedUrls = matchingSliceUrls(font600Slices, `早报本期编排${emptyTitle}`);
  const actualEmptyUrls = matchingSliceUrls(font600Slices, emptyReqs[0].text);
  assert.deepEqual(actualEmptyUrls, exactExpectedUrls, '登录用户今日空版不得多拉游客/往期/降级说明的未显示分片');

  // 3. 非空降级版只请求当屏那一句降级头条
  assert.equal(
    degradedHeadlineTitleOf({ interestOnly: false, ratioUnfillable: false, isToday: true }),
    '今天没有达到入选标准的内容',
  );

  // 4. R2-F5:从正文恢复到今天的旧版次(!usesToday && isToday)时,若今日请求已报错而旧版详情仍在途(detailLoading=true),
  // 必须按 JSX 真实优先级判为 static 错误态(不判成 skeleton),绝不遮住错误文本与「重试」按钮
  const restoreErrorState = resolveBriefPosterState({
    loading: false,
    detailLoading: true,
    error: '加载今日早报失败，请重试',
    isToday: true,
    usesToday: false,
    hasEdition: false,
  });
  assert.deepEqual(restoreErrorState, { kind: 'static', staticTitle: '加载今日早报失败，请重试' });
});

test('F6 & F8:英文头条 + 数字评分只命中 100 分片不拉 096;历史未排序重大事件与页面选出同一条头条', () => {
  const font600Slices = parseCssSlices(read('../public/fonts/dorami-serif-v1/dorami-serif-600.css'));

  // F6:英文头条(preferChinese=false) + 8.2 分(手机档无桌面「早报」眉标,且拆开单看评分字符)
  const englishEdition = {
    id: 55,
    report_date: '2026-12-14',
    revision: 1,
    status: 'ready',
    items: [
      {
        section: 'Tech',
        selection_lane: 'breaking',
        quality_score: 8.2,
        snapshot: { title: 'OpenAI unveils new reasoning stack' },
      },
    ],
  };
  const reqs = collectBriefFontRequests(englishEdition, { preferChinese: false, mobile: false });
  const serifReq = reqs.find((r) => r.family === SERIF_FAMILY);
  assert.ok(serifReq);
  const hitUrls = matchingSliceUrls(font600Slices, serifReq.text);
  assert.ok(hitUrls.includes('./dorami-serif-600-100.woff2'));
  assert.ok(!hitUrls.includes('./dorami-serif-600-096.woff2'), '8.2 分不得误拉 117KiB 的 096 分片');

  // F8:历史快照中同一板块两条重大事件依次为 7.5 分与 9.0 分,页面排序后以 9.0 分为头条;移动档只为真正上屏的 9.0 分头条预热斜体原题
  const unsortedHistory = {
    id: 12,
    report_date: '2026-10-01',
    revision: 1,
    status: 'ready',
    items: [
      {
        id: 1,
        section: '重大事件',
        selection_lane: 'breaking',
        quality_score: 7.5,
        snapshot: { title: 'Lower score breaking item', title_zh: '低分重大事件' },
      },
      {
        id: 2,
        section: '重大事件',
        selection_lane: 'breaking',
        quality_score: 9.0,
        snapshot: { title: 'Việt Nam flagship breakthrough', title_zh: '高分重大事件' },
      },
    ],
  };
  const { headline } = groupBriefEdition(unsortedHistory);
  assert.equal(headline?.id, 2);
  const mobileReqs = collectBriefFontRequests(unsortedHistory, { preferChinese: true, mobile: true, isToday: false });
  const mobileItalic = mobileReqs.find((r) => r.descriptor.startsWith('italic 400'));
  const mobileSerif = mobileReqs.find((r) => r.family === SERIF_FAMILY);
  assert.ok(mobileItalic && mobileSerif);
  assert.ok(mobileItalic.text.includes('V') && !mobileItalic.text.includes('L'), '移动头条斜体必须对应排序后的 9.0 分头条');
  assert.ok(mobileSerif.text.includes('ệ'), '排序后 9.0 分头条原题里的 ệ 溢出字符同步纳入思源宋体预热');
});

test('areBriefFontsReady / warmBriefFonts / settleBriefFonts:未注册陷阱、部分缺族继续预热(F9)与可取消预算定时器', async () => {
  const mixedEdition = {
    id: 9,
    report_date: '2026-12-14',
    revision: 1,
    status: 'ready',
    items: [
      {
        section: '模型发布',
        selection_lane: 'breaking',
        quality_score: 8.8,
        snapshot: { title: 'Claude 5 released', title_zh: '今日头条发布' },
      },
    ],
  };
  const mixedReqs = collectBriefFontRequests(mixedEdition, { preferChinese: true, mobile: false });
  assert.equal(mixedReqs.length, 2);

  // 1. 字体样式表全部缺失:拦截 W3C check()===true 陷阱,立即返 fallback
  const missingSheetSet = createMockFontSet({ families: [], initialReady: true });
  assert.equal(areBriefFontsReady(mixedReqs, missingSheetSet), false);

  // 2. F9:仅西文 CSS 缺失、思源宋体已注册时,settleBriefFonts 立即返 fallback 不空挂 300ms,且思源宋体照常启动后台 load 预热
  let timerStarted = false;
  const partialSet = createMockFontSet({ families: [SERIF_FAMILY], initialReady: false });
  const partialMode = await settleBriefFonts(mixedReqs, {
    fontSet: partialSet,
    budgetMs: 300,
    setTimer: () => { timerStarted = true; return 1; },
  });
  assert.equal(partialMode, 'fallback');
  assert.equal(timerStarted, false, '存在未注册必需字体族时不挂起 300ms 骨架屏');
  assert.equal(partialSet.loadCalls.length, 1, '已注册的 Dorami Serif 仍须启动后台预热');
  assert.match(partialSet.loadCalls[0].descriptor, /Dorami Serif/);
  assert.equal(await warmBriefFonts(mixedReqs, partialSet), false, '整页就绪结果仍因缺西文族返 false');

  // 3. 内存已就绪:零定时器、零 load
  let timersCreated = 0;
  const readySet = createMockFontSet({ initialReady: true });
  assert.equal(await settleBriefFonts(mixedReqs, {
    fontSet: readySet,
    setTimer: () => { timersCreated += 1; return 1; },
  }), 'ready');
  assert.equal(timersCreated, 0);
  assert.equal(readySet.loadCalls.length, 0);

  // 4. 磁盘缓存命中(20ms 内完成):返 ready 并清理定时器(覆盖 F3 切换语言偏好 / 缓存往期预算)
  let clearedId = null;
  const diskResolvers = [];
  const diskSet = createMockFontSet({
    initialReady: false,
    loadImpl: (_desc, _text, setReady) => new Promise((res) => {
      diskResolvers.push(() => { setReady(true); res([]); });
    }),
  });
  const pendingDisk = settleBriefFonts(mixedReqs, {
    fontSet: diskSet,
    budgetMs: 300,
    setTimer: () => 77,
    clearTimer: (id) => { clearedId = id; },
  });
  diskResolvers.forEach((fn) => fn());
  assert.equal(await pendingDisk, 'ready');
  assert.equal(clearedId, 77);

  // 5. AbortSignal 取消(F2 往期切换 / StrictMode 卸载重挂):立即清定时器并收敛
  let abortedTimer = null;
  const neverResolvers = [];
  const controller = new AbortController();
  const neverSet = createMockFontSet({
    initialReady: false,
    loadImpl: () => new Promise((res) => { neverResolvers.push(res); }),
  });
  const pendingAbort = settleBriefFonts(mixedReqs, {
    fontSet: neverSet,
    budgetMs: 300,
    signal: controller.signal,
    setTimer: () => 88,
    clearTimer: (id) => { abortedTimer = id; },
  });
  controller.abort();
  assert.equal(await pendingAbort, 'fallback');
  assert.equal(abortedTimer, 88);
  neverResolvers.forEach((res) => res([]));
});

test('样式与组件接线护栏(F2 / F3 / F7):is-font-fallback、显式字体模式依赖与统一门控链路在位', () => {
  const css = read('../src/index.css');
  const match = /:is\(\.bp-sheet,\s*\.bp-peek\)\.is-font-fallback\s*\{([^}]+)\}/.exec(css);
  assert.ok(match, 'index.css 须为 .bp-sheet 与 .bp-peek 定义 .is-font-fallback 回退栈');
  assert.doesNotMatch(match[1], /Dorami Serif|Dorami Latin Serif/, '回退栈内不得再引用自托管 WebFont');
  assert.match(match[1], /--font-serif:/);
  assert.match(match[1], /--font-score:/);
  assert.match(match[1], /--font-serif-latin:/);

  // F7:useTitleFit 必须带显式依赖数组 [refit, fontMode],不得退回无依赖 useLayoutEffect 导致每次无关重渲染强制同步布局
  const hook = read('../src/hooks/useTitleFit.js');
  assert.match(hook, /export const TitleFontModeContext = createContext\('ready'\)/);
  assert.match(hook, /useLayoutEffect\(\(\) => \{ refit\(\); \}, \[refit, fontMode\]\);/);
  assert.doesNotMatch(hook, /useLayoutEffect\(\(\) => \{ refit\(\); \}\);/);
  assert.match(hook, /fontModeRef\.current === 'fallback'/);
  assert.match(hook, /closest\?\.\('\.is-font-fallback'\)/);
  assert.match(hook, /kwStyle\.fontFamily/);

  // F2 / F3 / F7:PersonalBriefPage 后台请求只调 warmBriefFonts、统一经 fontSettling effect 走 settleBriefFonts、透传 shownPreferChinese 与 TitleFontModeContext
  const page = read('../src/components/PersonalBriefPage.jsx');
  assert.doesNotMatch(page, /stageEditionFonts/, '旧暂存表 staged 已退役,杜绝后台预热或取消请求残留 fallback');
  assert.match(page, /if \(!selShowsToday \|\| willHold \|\| sameAsCurrent\) \{\s*\n\s*[^\n]*\n\s*warmBriefFonts\(reqs\);/);
  assert.match(page, /candidate\.epoch === choiceEpochRef\.current/);
  assert.match(page, /activeTimedOut\.epoch === choiceEpoch/);
  assert.match(page, /if \(isRawSkeleton\) \{\s*\n\s*if \(gate\.key !== ''\)/, '离开版期进入详情骨架屏时立即结束旧阅读锁');
  assert.match(page, /gate\.fallback\s*\n\s*\? rawEdition\s*\n\s*: projectReadyBriefEdition\(gate\.edition, rawEdition/, '切语言等待期间以最新 rawEdition 条目集为底,不复活已删条目');
  assert.match(page, /const latestReady = areBriefFontsReady\(latest\.reqs\);/, '预算结束时必须核验最新请求集而非仅凭旧请求 mode===ready 短路');
  assert.match(page, /projectReadyBriefEdition\(gate\.edition, rawEdition/);
  assert.match(page, /<TitleFontModeContext\.Provider value=\{fontFallback \? 'fallback' : 'ready'\}>/);
  assert.match(page, /<BriefPeek[^>]*fontFallback=\{fontFallback\}[^>]*preferChinese=\{shownPreferChinese\}/);
  assert.match(page, /<Headline[\s\S]*?preferChinese=\{shownPreferChinese\}/);
  assert.match(page, /<MobileHeadline[\s\S]*?preferChinese=\{shownPreferChinese\}/);
  assert.match(page, /<BriefItem[\s\S]*?preferChinese=\{shownPreferChinese\}/);
});

// 轻量内存 DOM 桩:供 React 19 createRoot + StrictMode 在 Node 单测中挂载真实 PersonalBriefPage 验证异步时序(Codex R3 F2)
function createMiniDom() {
  class MiniEvent {
    constructor(type) { this.type = type; }
    preventDefault() {}
    stopPropagation() {}
  }
  class MiniNode {
    constructor(nodeType, tagName = '') {
      this.nodeType = nodeType;
      this.nodeName = tagName.toUpperCase();
      this.tagName = tagName.toUpperCase();
      this.namespaceURI = 'http://www.w3.org/1999/xhtml';
      this.childNodes = [];
      this.parentNode = null;
      this.ownerDocument = null;
      this.attributes = new Map();
      this.listeners = new Map();
      this.style = {
        setProperty(k, v) { this[k] = v; },
        removeProperty(k) { delete this[k]; },
        getPropertyValue(k) { return this[k] || ''; },
      };
      this.dataset = {};
      this.scrollTop = 0;
      this.scrollHeight = 800;
      this.clientHeight = 600;
      this.clientWidth = 960;
      this.offsetWidth = 960;
      this._text = '';
      const self = this;
      this.classList = {
        _set() {
          const cur = (self.attributes.get('class') || '').split(/\s+/).filter(Boolean);
          return new Set(cur);
        },
        _save(s) { self.attributes.set('class', [...s].join(' ')); },
        contains(c) { return this._set().has(c); },
        add(...cs) { const s = this._set(); cs.forEach((c) => s.add(c)); this._save(s); },
        remove(...cs) { const s = this._set(); cs.forEach((c) => s.delete(c)); this._save(s); },
        replace(oldC, newC) {
          const s = this._set();
          if (s.has(oldC)) { s.delete(oldC); s.add(newC); this._save(s); return true; }
          return false;
        },
      };
    }
    get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
    get firstChild() { return this.childNodes[0] || null; }
    get nextSibling() {
      if (!this.parentNode) return null;
      const i = this.parentNode.childNodes.indexOf(this);
      return i >= 0 ? (this.parentNode.childNodes[i + 1] || null) : null;
    }
    get className() { return this.attributes.get('class') || ''; }
    set className(v) { this.attributes.set('class', String(v || '')); }
    get textContent() {
      if (this.nodeType === 3) return this._text;
      return this.childNodes.map((c) => c.textContent).join('');
    }
    set textContent(v) {
      if (this.nodeType === 3) { this._text = String(v ?? ''); return; }
      this.childNodes.forEach((c) => { c.parentNode = null; });
      this.childNodes = [];
      if (v !== '' && v != null) this.appendChild(this.ownerDocument.createTextNode(String(v)));
    }
    get nodeValue() { return this.nodeType === 3 || this.nodeType === 8 ? this._text : null; }
    set nodeValue(v) { this._text = String(v ?? ''); }
    setAttribute(k, v) {
      const val = String(v);
      this.attributes.set(k, val);
      if (k.startsWith('data-')) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        this.dataset[camel] = val;
      }
    }
    getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
    removeAttribute(k) { this.attributes.delete(k); }
    hasAttribute(k) { return this.attributes.has(k); }
    appendChild(child) {
      if (child.nodeType === 11) {
        [...child.childNodes].forEach((c) => this.appendChild(c));
        return child;
      }
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    }
    insertBefore(child, ref) {
      if (!ref) return this.appendChild(child);
      if (child.nodeType === 11) {
        [...child.childNodes].forEach((c) => this.insertBefore(c, ref));
        return child;
      }
      if (child.parentNode) child.parentNode.removeChild(child);
      const idx = this.childNodes.indexOf(ref);
      child.parentNode = this;
      if (idx < 0) this.childNodes.push(child);
      else this.childNodes.splice(idx, 0, child);
      return child;
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) {
        this.childNodes.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    }
    remove() { if (this.parentNode) this.parentNode.removeChild(this); }
    cloneNode(deep = false) {
      const copy = new MiniNode(this.nodeType, this.tagName);
      copy.ownerDocument = this.ownerDocument;
      copy._text = this._text;
      for (const [k, v] of this.attributes) copy.attributes.set(k, v);
      if (deep) this.childNodes.forEach((c) => copy.appendChild(c.cloneNode(true)));
      return copy;
    }
    addEventListener(type, fn) {
      const list = this.listeners.get(type) || [];
      list.push(fn);
      this.listeners.set(type, list);
    }
    removeEventListener(type, fn) {
      const list = this.listeners.get(type) || [];
      this.listeners.set(type, list.filter((f) => f !== fn));
    }
    dispatchEvent(ev) {
      (this.listeners.get(ev.type) || []).slice().forEach((fn) => fn(ev));
      return true;
    }
    getBoundingClientRect() { return { top: 0, bottom: 100, left: 0, right: 960, width: 960, height: 100 }; }
    animate(_keyframes, options = {}) {
      const duration = typeof options === 'number' ? options : (options.duration || 0);
      return { duration, cancel() {}, finished: Promise.resolve() };
    }
    matches(sel) {
      if (sel.startsWith('.')) {
        const classes = sel.split('.').filter(Boolean);
        return classes.every((c) => this.classList.contains(c));
      }
      return this.tagName === sel.toUpperCase();
    }
    closest(sel) {
      let cur = this;
      while (cur && cur.nodeType === 1) {
        if (cur.matches(sel)) return cur;
        cur = cur.parentElement;
      }
      return null;
    }
    querySelectorAll(sel) {
      const clean = sel.replace(/^:scope\s*>\s*/, '');
      const directOnly = sel.startsWith(':scope >') || sel.startsWith(':scope>');
      const out = [];
      const visit = (node, depth) => {
        for (const child of node.childNodes) {
          if (child.nodeType !== 1) continue;
          if (child.matches(clean)) out.push(child);
          if (!directOnly || depth === 0) {
            if (!directOnly) visit(child, depth + 1);
          }
        }
      };
      visit(this, 0);
      return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  }

  const doc = new MiniNode(9, '#document');
  doc.ownerDocument = doc;
  doc.documentElement = new MiniNode(1, 'html');
  doc.documentElement.ownerDocument = doc;
  doc.body = new MiniNode(1, 'body');
  doc.body.ownerDocument = doc;
  doc.documentElement.appendChild(doc.body);
  doc.activeElement = doc.body;
  doc.visibilityState = 'visible';
  doc.createElement = (tag) => { const n = new MiniNode(1, tag); n.ownerDocument = doc; return n; };
  doc.createElementNS = (_ns, tag) => doc.createElement(tag);
  doc.createTextNode = (txt) => { const n = new MiniNode(3, '#text'); n.ownerDocument = doc; n._text = String(txt ?? ''); return n; };
  doc.createComment = (txt) => { const n = new MiniNode(8, '#comment'); n.ownerDocument = doc; n._text = String(txt ?? ''); return n; };
  doc.createDocumentFragment = () => { const n = new MiniNode(11, '#fragment'); n.ownerDocument = doc; return n; };

  class MiniIFrame extends MiniNode {}
  const win = {
    document: doc,
    Event: MiniEvent,
    HTMLElement: MiniNode,
    HTMLIFrameElement: MiniIFrame,
    Element: MiniNode,
    Node: MiniNode,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() { return true; },
    setTimeout: globalThis.setTimeout.bind(globalThis),
    clearTimeout: globalThis.clearTimeout.bind(globalThis),
    requestAnimationFrame: (fn) => setTimeout(() => fn(Date.now()), 0),
    cancelAnimationFrame: (id) => clearTimeout(id),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    getComputedStyle: () => ({
      display: 'block',
      paddingLeft: '0px',
      paddingRight: '0px',
      fontWeight: '600',
      fontSize: '24px',
      fontFamily: '"Dorami Serif", serif',
      textWrap: 'balance',
    }),
    localStorage: {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    },
  };
  doc.defaultView = win;
  return { doc, win };
}

test('Codex R3 F2(React 19 StrictMode 组件时序):自动换版淡出落地与恢复往期等今日结束时,已消耗的 300ms 预算首帧直出回退态不二次等 300ms', async () => {
  const here = path.dirname(fileURLToPath(import.meta.url));
  const rootDir = path.resolve(here, '..');
  const prevGlobals = {
    window: globalThis.window,
    document: globalThis.document,
    HTMLElement: globalThis.HTMLElement,
    HTMLIFrameElement: globalThis.HTMLIFrameElement,
    Element: globalThis.Element,
    Node: globalThis.Node,
    localStorage: globalThis.localStorage,
    getComputedStyle: globalThis.getComputedStyle,
    requestAnimationFrame: globalThis.requestAnimationFrame,
    cancelAnimationFrame: globalThis.cancelAnimationFrame,
    IS_REACT_ACT_ENVIRONMENT: globalThis.IS_REACT_ACT_ENVIRONMENT,
  };

  const { doc, win } = createMiniDom();
  globalThis.window = win;
  globalThis.document = doc;
  globalThis.HTMLElement = win.HTMLElement;
  globalThis.HTMLIFrameElement = win.HTMLIFrameElement;
  globalThis.Element = win.Element;
  globalThis.Node = win.Node;
  globalThis.localStorage = win.localStorage;
  globalThis.getComputedStyle = win.getComputedStyle;
  globalThis.requestAnimationFrame = win.requestAnimationFrame;
  globalThis.cancelAnimationFrame = win.cancelAnimationFrame;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;

  const pendingFontResolvers = [];
  let coldGlyphChar = '冷';
  const fontFaces = [{ family: `"${SERIF_FAMILY}"` }, { family: `"${LATIN_SERIF_FAMILY}"` }];
  doc.fonts = {
    status: 'loaded',
    ready: Promise.resolve(),
    addEventListener() {},
    removeEventListener() {},
    [Symbol.iterator]() { return fontFaces[Symbol.iterator](); },
    check(_desc, text) { return !String(text).includes(coldGlyphChar); },
    load(_desc, text) {
      if (String(text).includes(coldGlyphChar)) {
        return new Promise((res) => { pendingFontResolvers.push(res); });
      }
      return Promise.resolve(fontFaces);
    },
  };

  let fetchHandler = null;
  const origFetch = globalThis.fetch;
  globalThis.fetch = (url, opts) => fetchHandler(String(url), opts);

  const server = await createServer({
    root: rootDir,
    configFile: false,
    optimizeDeps: { noDiscovery: true },
    server: { middlewareMode: true, hmr: false, watch: null },
    appType: 'custom',
    logLevel: 'silent',
  });

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  try {
    const { fmtDayKey } = await server.ssrLoadModule('/src/utils/readerTime.js');
    const { TitlePreferenceContext } = await server.ssrLoadModule('/src/hooks/useTitlePreference.js');
    const { default: PersonalBriefPage } = await server.ssrLoadModule('/src/components/PersonalBriefPage.jsx');
    const now = new Date();
    const todayDate = fmtDayKey(now);
    const yest = new Date(now);
    yest.setDate(yest.getDate() - 1);
    const pastDate = fmtDayKey(yest);

    // ── 路径 1:今日自动换版(rev 1 → rev 2),rev 2 含冷分片超时 300ms,旧版淡出 150ms 落地当帧即以回退态显示 rev 2(零骨架、零二次 300ms) ──
    const rev1 = {
      status: 'ready',
      refresh_pending: null,
      edition: {
        id: 1,
        report_date: todayDate,
        revision: 1,
        status: 'ready',
        items: [{ id: 11, section: '重大事件', selection_lane: 'breaking', quality_score: 9.0, snapshot: { title: 'Warm rev1', title_zh: '热版头条一' } }],
      },
    };
    const rev2Cold = {
      status: 'ready',
      refresh_pending: null,
      edition: {
        id: 2,
        report_date: todayDate,
        revision: 2,
        status: 'ready',
        items: [{ id: 22, section: '重大事件', selection_lane: 'breaking', quality_score: 9.4, snapshot: { title: 'Cold rev2', title_zh: '冷缓存新版头条' } }],
      },
    };
    let currentTodayPayload = rev1;
    fetchHandler = async (url) => {
      if (url.includes('/briefs/today/ensure') || url.includes('/briefs/today')) {
        return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => currentTodayPayload };
      }
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({ items: [rev1.edition] }) };
    };

    const mount1 = doc.createElement('div');
    doc.body.appendChild(mount1);
    const root1 = createRoot(mount1);
    await act(async () => {
      root1.render(React.createElement(StrictMode, null, React.createElement(PersonalBriefPage, {})));
      await sleep(30);
    });
    assert.match(mount1.textContent, /热版头条一/);
    assert.equal(mount1.querySelector('.bp-sheet').classList.contains('is-font-fallback'), false);

    // 分两段断言(Codex R4 F2):
    // 1) 320ms 时字体预算刚超时、旧版仍在 150ms 淡出中(屏上仍是旧版);
    // 2) 再过 180ms 淡出结束落地,必须首帧直接以回退态显示 rev2Cold(若误丢超时预算则会落入骨架屏再等 300ms!)
    currentTodayPayload = rev2Cold;
    await act(async () => {
      doc.dispatchEvent(new win.Event('visibilitychange'));
      await sleep(320);
    });
    assert.match(mount1.textContent, /热版头条一/, '320ms 字体超时刚进淡出时旧版仍在场');
    await act(async () => {
      await sleep(180);
    });
    assert.equal(Boolean(mount1.querySelector('.bp-skel')), false, '淡出落地当帧即上屏,不得再落回骨架屏二次等待 300ms');
    assert.match(mount1.textContent, /冷缓存新版头条/);
    assert.equal(mount1.querySelector('.bp-sheet').classList.contains('is-font-fallback'), true);
    await act(async () => { root1.unmount(); });
    mount1.remove();

    // ── 路径 1b(Codex R4 F2 ABA 往返):等待期间切到英文原题,淡出 150ms 内再切回中文偏好时,旧超时预算因 choiceEpoch 递增作废,获全新 300ms 预算并以思源宋体上屏 ──
    currentTodayPayload = rev1;
    const mountAba = doc.createElement('div');
    doc.body.appendChild(mountAba);
    const rootAba = createRoot(mountAba);
    const renderWithPref = (pref) => React.createElement(
      StrictMode,
      null,
      React.createElement(
        TitlePreferenceContext.Provider,
        { value: { preferChinese: pref, setPreferChinese() {} } },
        React.createElement(PersonalBriefPage, {}),
      ),
    );
    await act(async () => {
      rootAba.render(renderWithPref(true));
      await sleep(30);
    });
    assert.match(mountAba.textContent, /热版头条一/);

    currentTodayPayload = rev2Cold;
    await act(async () => {
      doc.dispatchEvent(new win.Event('visibilitychange'));
      await sleep(80);
    });
    // 等待期间切到原题(choiceEpoch 0 → 1),独立 act 冲刷偏好更新后继续等到原 300ms 预算超时并进入 150ms 淡出
    await act(async () => {
      rootAba.render(renderWithPref(false));
    });
    await act(async () => {
      await sleep(250);
    });
    // 在 150ms 淡出窗口内切回中文(choiceEpoch 1 → 2),独立 act 冲刷后淡出落地、冷分片在新 300ms 预算内到齐!
    await act(async () => {
      rootAba.render(renderWithPref(true));
    });
    await act(async () => {
      await sleep(175);
    });
    await act(async () => {
      coldGlyphChar = '__warmed__';
      pendingFontResolvers.splice(0).forEach((res) => res(fontFaces));
      await sleep(50);
    });
    coldGlyphChar = '冷';
    assert.match(mountAba.textContent, /冷缓存新版头条/);
    assert.equal(
      mountAba.querySelector('.bp-sheet').classList.contains('is-font-fallback'),
      false,
      '偏好切走再切回后旧超时预算必须作废,新预算内到齐的分片应直出思源宋体而非锁死回退',
    );
    await act(async () => { rootAba.unmount(); });
    mountAba.remove();

    // ── 路径 2:从正文恢复往期(restore=pastDate),往期详情先取回并耗尽 300ms 字体预算,随后全局今日请求结束当帧直出往期回退态(零二次 300ms) ──
    // 注意:StrictMode 会双挂初始 effect 发起两次 today/ensure,须用数组收集并一并放行所有挂起请求
    const slowTodayResolvers = [];
    const pastColdEdition = {
      id: 39,
      report_date: pastDate,
      revision: 1,
      status: 'ready',
      items: [{ id: 391, section: '模型发布', selection_lane: 'breaking', quality_score: 8.9, snapshot: { title: 'Past cold', title_zh: '冷缓存往期头条' } }],
    };
    fetchHandler = (url) => {
      if (url.includes('/briefs/today/ensure')) {
        return new Promise((res) => {
          slowTodayResolvers.push(() => res({
            ok: true,
            status: 200,
            headers: { get: () => 'application/json' },
            json: async () => rev1,
          }));
        });
      }
      if (url.includes(`/briefs/${pastDate}`)) {
        return Promise.resolve({
          ok: true,
          status: 200,
          headers: { get: () => 'application/json' },
          json: async () => pastColdEdition,
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ items: [rev1.edition, pastColdEdition] }),
      });
    };

    const mount2 = doc.createElement('div');
    doc.body.appendChild(mount2);
    const root2 = createRoot(mount2);
    await act(async () => {
      root2.render(
        React.createElement(
          StrictMode,
          null,
          React.createElement(PersonalBriefPage, { restore: { date: pastDate, revision: 1, scrollTop: 0 } }),
        ),
      );
    });
    // 挂载提交后被动 effect 已发出往期详情与今日请求;等往期详情先耗尽它的 300ms 字体预算(此时今日 ensure 仍在途,loading===true)
    await act(async () => {
      await sleep(340);
    });
    assert.equal(Boolean(mount2.querySelector('.bp-skel')), true, '今日请求未完成前仍处于全局初始骨架态');

    // 今日请求返回:只给 30ms 微任务收敛窗口(远小于 300ms),往期必须首帧直接以回退字体上屏!
    await act(async () => {
      slowTodayResolvers.splice(0).forEach((fn) => fn());
      await sleep(30);
    });
    assert.equal(Boolean(mount2.querySelector('.bp-skel')), false, '今日请求结束当帧往期直接以回退态上屏,不再多停 300ms 骨架');
    assert.match(mount2.textContent, /冷缓存往期头条/);
    assert.equal(mount2.querySelector('.bp-sheet').classList.contains('is-font-fallback'), true);

    await act(async () => { root2.unmount(); });
    mount2.remove();
  } finally {
    pendingFontResolvers.splice(0).forEach((res) => res(fontFaces));
    coldGlyphChar = '__none__';
    globalThis.fetch = origFetch;
    await server.close();
    for (const [k, v] of Object.entries(prevGlobals)) {
      if (v === undefined) delete globalThis[k];
      else globalThis[k] = v;
    }
  }
});
