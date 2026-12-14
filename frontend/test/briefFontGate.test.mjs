import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  areBriefFontsReady,
  collectBriefFontRequests,
  collectStaticBriefFontRequests,
  editionFontKeyOf,
  LATIN_SERIF_FAMILY,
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

test('collectBriefFontRequests:按桌面/移动与中文偏好精确提取衬线字符集,跨族溢出汉字自动回补 Dorami Serif', () => {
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
          title: 'Control Room: A central system（内部代号）',
          title_zh: '控制室：集中追踪系统🚀',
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

  // 桌面 + 优先中文:两条都有译名,主标题走 Dorami Serif 600,英文原题走 Dorami Latin Serif 斜体 400(正体 600 西文衬线无需请求);
  // 原题里的全角括号与汉字「（内部代号）」不在西文衬线 unicode-range 内,必须自动回补进 Dorami Serif
  const desktopZh = collectBriefFontRequests(edition, { preferChinese: true, mobile: false });
  assert.equal(desktopZh.length, 2);
  const serifReq = desktopZh.find((r) => r.family === SERIF_FAMILY);
  const italicReq = desktopZh.find((r) => r.descriptor.startsWith('italic 400'));
  assert.ok(serifReq && italicReq);
  assert.ok(serifReq.text.includes('早') && serifReq.text.includes('控') && serifReq.text.includes('9') && serifReq.text.includes('2'));
  assert.ok(serifReq.text.includes('内') && serifReq.text.includes('（'), '原题溢出的汉字与全角标点回补进思源宋体');
  assert.ok(serifReq.text.includes('模') && !serifReq.text.includes('重'), '头条被抽出后空板块名不重复请求');
  assert.ok(italicReq.text.includes('C') && italicReq.text.includes('M') && !italicReq.text.includes('内'));

  // 移动档:只保留头条原题,板块卡片不渲染 .bp-item-orig(故第二条原题里的 'M' 不进入斜体请求)
  const mobileZh = collectBriefFontRequests(edition, { preferChinese: true, mobile: true });
  const mobileItalic = mobileZh.find((r) => r.descriptor.startsWith('italic 400'));
  assert.ok(mobileItalic);
  assert.ok(mobileItalic.text.includes('C') && !mobileItalic.text.includes('M'));

  // 关闭优先中文:英文原题升为主标题(lang="en" 走正体 600 西文衬线),不再有斜体副题
  const desktopOrig = collectBriefFontRequests(edition, { preferChinese: false, mobile: false });
  assert.ok(desktopOrig.some((r) => r.family === LATIN_SERIF_FAMILY && r.descriptor.startsWith('600 ')));
  assert.ok(!desktopOrig.some((r) => r.descriptor.startsWith('italic 400')));

  assert.notEqual(
    editionFontKeyOf(edition, { preferChinese: true, mobile: false }),
    editionFontKeyOf(edition, { preferChinese: false, mobile: false }),
  );
});

test('areBriefFontsReady:拦截 W3C 未注册字体族 check()===true 陷阱', () => {
  const reqs = collectStaticBriefFontRequests('早报编排中…');
  // 模拟字体样式表 404 或尚未注册进 document.fonts:即使底层 check() 返 true 也必须判为未就绪
  const missingSheetSet = createMockFontSet({ families: [], initialReady: true });
  assert.equal(areBriefFontsReady(reqs, missingSheetSet), false);

  const unloadedSet = createMockFontSet({ initialReady: false });
  assert.equal(areBriefFontsReady(reqs, unloadedSet), false);

  unloadedSet.setReady(true);
  assert.equal(areBriefFontsReady(reqs, unloadedSet), true);
});

test('settleBriefFonts:内存就绪零定时器直出;预算内完成清定时器返 ready;超时返 fallback 且后台继续暖缓存', async () => {
  const reqs = collectStaticBriefFontRequests('今日头条');

  // 1. 内存已就绪:不注册定时器、不发 load
  let timersCreated = 0;
  const readySet = createMockFontSet({ initialReady: true });
  const fast = await settleBriefFonts(reqs, {
    fontSet: readySet,
    setTimer: () => { timersCreated += 1; return 1; },
  });
  assert.equal(fast, 'ready');
  assert.equal(timersCreated, 0);
  assert.equal(readySet.loadCalls.length, 0);

  // 2. 磁盘缓存命中(预算内异步完成):返 ready 并清理预算定时器
  let clearedId = null;
  let resolveDisk;
  const diskSet = createMockFontSet({
    initialReady: false,
    loadImpl: (_desc, _text, setReady) => new Promise((res) => {
      resolveDisk = () => { setReady(true); res([]); };
    }),
  });
  const pendingDisk = settleBriefFonts(reqs, {
    fontSet: diskSet,
    budgetMs: 300,
    setTimer: () => 77,
    clearTimer: (id) => { clearedId = id; },
  });
  resolveDisk();
  assert.equal(await pendingDisk, 'ready');
  assert.equal(clearedId, 77);

  // 3. 慢网冷缓存超时:到点立即返 fallback 不阻塞阅读,后台 load 完成后字体集转为 ready(供下次进入直出)
  let fireTimeout;
  let finishNetwork;
  const slowSet = createMockFontSet({
    initialReady: false,
    loadImpl: (_desc, _text, setReady) => new Promise((res) => {
      finishNetwork = () => { setReady(true); res([]); };
    }),
  });
  const pendingSlow = settleBriefFonts(reqs, {
    fontSet: slowSet,
    budgetMs: 300,
    setTimer: (fn) => { fireTimeout = fn; return 88; },
    clearTimer: () => {},
  });
  fireTimeout();
  assert.equal(await pendingSlow, 'fallback');
  assert.equal(areBriefFontsReady(reqs, slowSet), false, '超时当下仍未下完');
  finishNetwork();
  await Promise.resolve();
  assert.equal(areBriefFontsReady(reqs, slowSet), true, '后台静默下载完成后缓存已暖好');

  // 4. 字体样式表缺失时 warmBriefFonts 立即返 false,不挂死整个 300ms 预算
  let missingCleared = false;
  const missingSet = createMockFontSet({ families: [], initialReady: false });
  const missingMode = await settleBriefFonts(reqs, {
    fontSet: missingSet,
    budgetMs: 300,
    setTimer: () => 99,
    clearTimer: (id) => { if (id === 99) missingCleared = true; },
  });
  assert.equal(missingMode, 'fallback');
  assert.equal(missingCleared, true);
  assert.equal(await warmBriefFonts(reqs, missingSet), false);
});

test('样式与组件接线护栏:is-font-fallback 切断自托管字体引用且跳过 useTitleFit 字体重测', () => {
  const css = read('../src/index.css');
  const match = /:is\(\.bp-sheet,\s*\.bp-peek\)\.is-font-fallback\s*\{([^}]+)\}/.exec(css);
  assert.ok(match, 'index.css 须为 .bp-sheet 与 .bp-peek 定义 .is-font-fallback 回退栈');
  assert.doesNotMatch(match[1], /Dorami Serif|Dorami Latin Serif/, '回退栈内不得再引用自托管 WebFont');
  assert.match(match[1], /--font-serif:/);
  assert.match(match[1], /--font-score:/);
  assert.match(match[1], /--font-serif-latin:/);

  const hook = read('../src/hooks/useTitleFit.js');
  assert.match(hook, /closest\?\.\('\.is-font-fallback'\)/, 'useTitleFit 在回退锁定容器内跳过 loadingdone 重测');
  assert.match(hook, /kwStyle\.fontFamily/, 'useTitleFit 把 fontFamily 纳入缓存键,离开回退态切回思源宋体时同标题也会按新字宽重排');

  const page = read('../src/components/PersonalBriefPage.jsx');
  assert.match(page, /is-font-fallback/);
  assert.match(page, /<BriefPeek[^>]*fontFallback=\{fontFallback\}/);
});
